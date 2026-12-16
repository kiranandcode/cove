// Where Spotify's beats fall, live, for Hyperdrive's beat lane.
//
// Taps Spotify's audio output (a private process tap, nothing saved), keeps an
// onset envelope at 200 Hz over the last 8 s, and given the tempo (from the
// "NNN BPM" the Spotify follower writes into state.json) finds the phase that
// lines a beat grid up with the onsets. Every 0.5 s it writes
//   {"bpm": 118, "beat": <unix time of a beat as heard>, "conf": 0.4, "at": <unix>}
// to beats.json, or {"status": "..."} when it can't (paused, no sound), so the
// lane can say why it's missing. It exits after 20 s paused, 30 s of silent
// capture (Spotify relaunched, no permission yet) or when its binary is
// rebuilt; beats.sh starts a fresh one, bound to the current Spotify.
#import <CoreAudio/CoreAudio.h>
#import <Foundation/Foundation.h>
#import <CoreAudio/CATapDescription.h>
#import <CoreAudio/AudioHardwareTapping.h>
#import <Accelerate/Accelerate.h>
#include <mach/mach_time.h>
#include <math.h>
#include <stdatomic.h>
#include <unistd.h>
#include <sys/stat.h>

enum { Hz = 200, Keep = 8 * Hz, FFTSize = 1024 };

typedef struct {
    double onset[Keep];          // ring of onset strengths
    double stamp[Keep];          // unix time of each bin (as captured)
    _Atomic unsigned long bins;  // total bins written
    double previousBass, previousEnergy, low, bass, energy, alpha;
    float ring[FFTSize], window[FFTSize], work[FFTSize];
    float real[FFTSize/2], imag[FFTSize/2], spectrum[FFTSize/2];
    FFTSetup fft;
    unsigned cursor, width, frames;
    double rate;
    double binHz;                // rate / width: not exactly 200 at 44.1 kHz
} Envelope;

static double host_to_unix(UInt64 host) {
    static mach_timebase_info_data_t tb;
    if (!tb.denom) mach_timebase_info(&tb);
    double now_host = mach_absolute_time() * (double)tb.numer / tb.denom / 1e9;
    double then = host * (double)tb.numer / tb.denom / 1e9;
    return [NSDate date].timeIntervalSince1970 - (now_host - then);
}

static double flux(Envelope *e) {
    unsigned tail = FFTSize - e->cursor;
    memcpy(e->work, e->ring + e->cursor, tail * sizeof(float));
    memcpy(e->work + tail, e->ring, e->cursor * sizeof(float));
    vDSP_vmul(e->work, 1, e->window, 1, e->work, 1, FFTSize);
    DSPSplitComplex split = {e->real, e->imag};
    vDSP_ctoz((DSPComplex *)e->work, 2, &split, 1, FFTSize / 2);
    vDSP_fft_zrip(e->fft, &split, 1, 10, FFT_FORWARD);
    double f = 0;
    for (int k = 1; k < FFTSize/2; k++) {
        float m = log1pf(hypotf(e->real[k], e->imag[k]));
        f += fmaxf(0, m - e->spectrum[k]);
        e->spectrum[k] = m;
    }
    return f / 24;
}

static void consume(Envelope *e, const float *x, unsigned n, double t0) {
    for (unsigned i = 0; i < n; i++) {
        e->ring[e->cursor] = x[i];
        e->cursor = (e->cursor + 1) % FFTSize;
        e->low += e->alpha * (x[i] - e->low);
        e->bass += e->low * e->low;
        e->energy += x[i] * x[i];
        if (++e->frames < e->width) continue;
        double bass = log1p(100 * sqrt(e->bass / e->width));
        double energy = log1p(100 * sqrt(e->energy / e->width));
        unsigned long b = atomic_load(&e->bins);
        e->onset[b % Keep] = flux(e) + fmax(0, bass - e->previousBass) + 0.5 * fmax(0, energy - e->previousEnergy);
        e->stamp[b % Keep] = t0 + i / e->rate - (FFTSize / 2.0) / e->rate;  // the window's centre
        atomic_store(&e->bins, b + 1);
        e->previousBass = bass;
        e->previousEnergy = energy;
        e->frames = 0;
        e->energy = e->bass = 0;
    }
}

static AudioObjectPropertyAddress address(AudioObjectPropertySelector s, AudioObjectPropertyScope scope) {
    return (AudioObjectPropertyAddress){s, scope, kAudioObjectPropertyElementMain};
}

static NSArray<NSNumber *> *spotifyProcesses(void) {
    AudioObjectPropertyAddress prop = address(kAudioHardwarePropertyProcessObjectList, kAudioObjectPropertyScopeGlobal);
    UInt32 size = 0;
    if (AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &prop, 0, NULL, &size) || !size) return @[];
    NSMutableData *storage = [NSMutableData dataWithLength:size];
    AudioObjectID *ids = storage.mutableBytes;
    if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &prop, 0, NULL, &size, ids)) return @[];
    NSMutableArray *out = [NSMutableArray array];
    prop = address(kAudioProcessPropertyBundleID, kAudioObjectPropertyScopeGlobal);
    for (unsigned i = 0; i < size / sizeof(*ids); i++) {
        CFStringRef bundle = NULL;
        UInt32 bytes = sizeof(bundle);
        if (AudioObjectGetPropertyData(ids[i], &prop, 0, NULL, &bytes, &bundle)) continue;
        NSString *name = CFBridgingRelease(bundle);
        if ([name isEqual:@"com.spotify.client"] || [name hasPrefix:@"com.spotify.client."]) [out addObject:@(ids[i])];
    }
    return out;
}

// How long after capture the sound reaches the ears: the default output
// device's latency, safety offset and buffer.
static double outputDelay(void) {
    AudioObjectID dev = 0;
    UInt32 size = sizeof(dev);
    AudioObjectPropertyAddress p = address(kAudioHardwarePropertyDefaultOutputDevice, kAudioObjectPropertyScopeGlobal);
    if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &p, 0, NULL, &size, &dev) || !dev) return 0.02;
    Float64 rate = 48000;
    size = sizeof(rate);
    p = address(kAudioDevicePropertyNominalSampleRate, kAudioObjectPropertyScopeGlobal);
    AudioObjectGetPropertyData(dev, &p, 0, NULL, &size, &rate);
    UInt32 frames = 0, v = 0;
    AudioObjectPropertySelector sel[] = {kAudioDevicePropertyLatency, kAudioDevicePropertySafetyOffset,
                                         kAudioDevicePropertyBufferFrameSize};
    for (int i = 0; i < 3; i++) {
        size = sizeof(v);
        v = 0;
        p = address(sel[i], i == 2 ? kAudioObjectPropertyScopeGlobal : kAudioObjectPropertyScopeOutput);
        if (!AudioObjectGetPropertyData(dev, &p, 0, NULL, &size, &v)) frames += v;
    }
    // the output stream's own latency: most of it on Bluetooth
    p = address(kAudioDevicePropertyStreams, kAudioObjectPropertyScopeOutput);
    if (!AudioObjectGetPropertyDataSize(dev, &p, 0, NULL, &size) && size >= sizeof(AudioStreamID)) {
        AudioStreamID stream[8];
        size = size > sizeof(stream) ? sizeof(stream) : size;
        if (!AudioObjectGetPropertyData(dev, &p, 0, NULL, &size, stream)) {
            p = address(kAudioStreamPropertyLatency, kAudioObjectPropertyScopeGlobal);
            size = sizeof(v);
            v = 0;
            if (!AudioObjectGetPropertyData(stream[0], &p, 0, NULL, &size, &v)) frames += v;
        }
    }
    return frames / rate;
}

// What the Spotify follower says (state.json's "spotify" label, written by
// spotify.py for display: "118 BPM · title", "measuring BPM · title",
// "paused", ...). bpm > 0 known, -1 measuring, 0 nothing; *playing is false
// when paused/stopped/closed or when state.json has gone stale.
static int follower(NSString *state, NSString **title, BOOL *playing) {
    *title = @"";
    *playing = NO;
    NSData *d = [NSData dataWithContentsOfFile:state];
    NSDictionary *j = d ? [NSJSONSerialization JSONObjectWithData:d options:0 error:nil] : nil;
    if (![j isKindOfClass:NSDictionary.class]) return 0;
    NSNumber *t = j[@"t"];
    if ([t isKindOfClass:NSNumber.class] && NSDate.date.timeIntervalSince1970 - t.doubleValue > 10) return 0;
    NSString *s = j[@"spotify"];
    if (![s isKindOfClass:NSString.class]) return 0;
    for (NSString *off in @[@"paused", @"stopped", @"open Spotify", @"off"])
        if ([s hasPrefix:off]) return 0;
    *playing = YES;  // playing, or an error label: the audio decides
    NSRange dot = [s rangeOfString:@" · "];
    if (dot.location != NSNotFound) *title = [s substringFromIndex:NSMaxRange(dot)];
    NSRegularExpression *re = [NSRegularExpression regularExpressionWithPattern:@"^(\\d+) BPM" options:0 error:nil];
    NSTextCheckingResult *m = [re firstMatchInString:s options:0 range:NSMakeRange(0, s.length)];
    if (m) return [[s substringWithRange:[m rangeAtIndex:1]] intValue];
    return [s hasPrefix:@"measuring"] ? -1 : 0;
}

// Its own tempo estimate, when the follower has none: autocorrelation of the
// onset envelope over the last 8 s, 70-180 BPM, a slight pull toward 120.
static int ownTempo(Envelope *e) {
    unsigned long n = atomic_load(&e->bins);
    if (n < 6 * Hz) return 0;
    unsigned long span = n < Keep - 64 ? n : Keep - 64, from = n - span;
    static double o[Keep];
    double mean = 0;
    for (unsigned long i = 0; i < span; i++) { o[i] = e->onset[(from + i) % Keep]; mean += o[i] / span; }
    if (mean < 1e-4) return 0;
    for (unsigned long i = 0; i < span; i++) o[i] -= mean;
    double minute = 60.0 * e->binHz, best = -1;
    int first = (int)(minute / 180), last = (int)(minute / 70), bl = 0;
    double sc[512] = {0};
    for (int lag = first - 1; lag <= last + 1 && lag < 511; lag++) {
        double xy = 0, xx = 0, yy = 0;
        for (unsigned long i = lag; i < span; i++) { xy += o[i] * o[i-lag]; xx += o[i] * o[i]; yy += o[i-lag] * o[i-lag]; }
        sc[lag] = xy / (sqrt(xx * yy) + 1e-12) * exp(-0.12 * fabs(log2(minute / lag / 120)));
        if (lag >= first && lag <= last && sc[lag] > best) { best = sc[lag]; bl = lag; }
    }
    if (best < 0.2 || !bl) return 0;
    double l = sc[bl-1], r = sc[bl+1], c = 2 * sc[bl] - l - r;
    double off = c > 0 ? fmax(-0.5, fmin(0.5, (r - l) / (2 * c))) : 0;
    return (int)round(minute / (bl + off));
}

// The beat grid that best fits the last few seconds of onsets.
static BOOL phase(Envelope *e, double bpm, double *beat, double *conf) {
    unsigned long n = atomic_load(&e->bins);
    if (n < 4 * Hz) return NO;
    unsigned long span = n < Keep - 64 ? n : Keep - 64;  // clear of the slot being written
    unsigned long from = n - span;
    static double raw[Keep], o[Keep], ts[Keep];
    double mean = 0;
    for (unsigned long i = 0; i < span; i++) {
        unsigned long k = (from + i) % Keep;
        raw[i] = e->onset[k];
        ts[i] = e->stamp[k];
    }
    for (unsigned long i = 0; i < span; i++) {  // spread a transient across its neighbours, no lag
        double a = i ? raw[i-1] : raw[i], c = i + 1 < span ? raw[i+1] : raw[i];
        o[i] = 0.25 * a + 0.5 * raw[i] + 0.25 * c;
        mean += o[i] / span;
    }
    if (mean < 1e-3) return NO;  // silence, or near it: no grid from a decaying tail
    double P = 60.0 * e->binHz / bpm;  // period in bins
    int steps = (int)floor(P);
    double best = -1, sum = 0;
    int bestp = 0;
    for (int p = 0; p < steps; p++) {
        double s = 0;
        int c = 0;
        for (double x = p; x < span; x += P) {
            unsigned long i = (unsigned long)llround(x);
            if (i >= span) break;
            double w = 0.5 + 0.5 * (double)i / span;  // recent beats count more
            s += w * o[i];
            c++;
        }
        s /= c ? c : 1;
        sum += s;
        if (s > best) { best = s; bestp = p; }
    }
    // the last beat of that grid, as a unix time
    double last = bestp;
    while (last + P < span) last += P;
    *beat = ts[(unsigned long)llround(last) < span ? (unsigned long)llround(last) : span - 1];
    *conf = best / (sum / steps) - 1;
    return YES;
}

static void put(NSString *path, NSString *json) {
    NSString *tmp = [path stringByAppendingString:@".part"];
    [json writeToFile:tmp atomically:NO encoding:NSUTF8StringEncoding error:nil];
    rename(tmp.UTF8String, path.UTF8String);
}

static void say(NSString *path, NSString *status) {
    put(path, [NSString stringWithFormat:@"{\"status\": \"%@\", \"at\": %.3f}", status,
                 NSDate.date.timeIntervalSince1970]);
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        if (argc < 3) { fprintf(stderr, "usage: spotify-beats STATE.json OUT.json\n"); return 2; }
        if (@available(macOS 14.2, *)) {} else { fprintf(stderr, "needs macOS 14.2\n"); return 1; }
        NSString *state = [NSString stringWithUTF8String:argv[1]];
        NSString *outPath = [NSString stringWithUTF8String:argv[2]];
        NSArray *procs = spotifyProcesses();
        if (!procs.count) { fprintf(stderr, "no Spotify audio\n"); return 1; }
        CATapDescription *desc = [[CATapDescription alloc] initMonoMixdownOfProcesses:procs];
        desc.privateTap = YES;
        desc.name = @"Hyperdrive Spotify beats";
        AudioObjectID tap = 0, device = 0;
        AudioDeviceIOProcID cb = NULL;
        AudioStreamBasicDescription fmt = {0};
        UInt32 size = sizeof(fmt);
        static Envelope env;
        Envelope *e = &env;
        AudioObjectPropertyAddress fp = address(kAudioTapPropertyFormat, kAudioObjectPropertyScopeGlobal);
        NSDictionary *cfg = @{
            @kAudioAggregateDeviceNameKey: desc.name,
            @kAudioAggregateDeviceUIDKey: NSUUID.UUID.UUIDString,
            @kAudioAggregateDeviceIsPrivateKey: @YES,
            @kAudioAggregateDeviceTapListKey: @[@{@kAudioSubTapUIDKey: desc.UUID.UUIDString}]
        };
        OSStatus st = AudioHardwareCreateProcessTap(desc, &tap);
        if (!st) st = AudioObjectGetPropertyData(tap, &fp, 0, NULL, &size, &fmt);
        if (st || fmt.mFormatID != kAudioFormatLinearPCM || fmt.mBitsPerChannel != 32 || fmt.mChannelsPerFrame != 1) {
            fprintf(stderr, "tap failed (%d)\n", (int)st);
            if (tap) AudioHardwareDestroyProcessTap(tap);
            return 1;
        }
        e->rate = fmt.mSampleRate;
        e->width = (unsigned)round(fmt.mSampleRate / Hz);
        e->binHz = fmt.mSampleRate / e->width;
        e->alpha = 1 - exp(-2 * M_PI * 180 / fmt.mSampleRate);
        e->fft = vDSP_create_fftsetup(10, kFFTRadix2);
        vDSP_hann_window(e->window, FFTSize, vDSP_HANN_NORM);
        st = AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)cfg, &device);
        if (!st) st = AudioDeviceCreateIOProcIDWithBlock(&cb, device, NULL,
            ^(const AudioTimeStamp *now, const AudioBufferList *in, const AudioTimeStamp *inTime,
              AudioBufferList *out, const AudioTimeStamp *outTime) {
                if (!in->mNumberBuffers || !in->mBuffers[0].mData) return;
                double t0 = (inTime->mFlags & kAudioTimeStampHostTimeValid)
                    ? host_to_unix(inTime->mHostTime) : [NSDate date].timeIntervalSince1970;
                consume(e, in->mBuffers[0].mData, in->mBuffers[0].mDataByteSize / sizeof(float), t0);
            });
        if (!st) st = AudioDeviceStart(device, cb);
        int code = 0;
        if (st) {
            fprintf(stderr, "check System Audio Recording access (%d)\n", (int)st);
            code = 1;
        } else {
            double paused = 0, silent = 0, delay = outputDelay(), prevBeat = 0, delayAt = 0;
            int lastBpm = 0, own = 0, tick = 0;
            NSString *lastTitle = @"";
            struct stat me0, me1;
            BOOL haveMe = stat(argv[0], &me0) == 0;
            while (paused < 20 && silent < 30) {
                usleep(500000);
                double now = NSDate.date.timeIntervalSince1970;
                if (haveMe && stat(argv[0], &me1) == 0 && me1.st_mtime != me0.st_mtime) break;  // rebuilt: let the new one run
                if (now - delayAt > 10) { delay = outputDelay(); delayAt = now; }  // headphones may change mid-song
                NSString *title;
                BOOL playing;
                int bpm = follower(state, &title, &playing);
                if (!playing) {
                    paused += 0.5;
                    own = 0;
                    say(outPath, @"paused");
                    continue;
                }
                paused = 0;
                BOOL newSong = ![title isEqualToString:lastTitle];
                if (newSong) { lastTitle = title; own = 0; }
                if (bpm < 0 && !newSong && lastBpm > 0 && own == 0) bpm = lastBpm;  // a new section of the same song
                if (bpm <= 0) {  // no tempo from the follower (a new song being measured, or it failed): hear it ourselves
                    if (!own || ++tick % 8 == 0) own = ownTempo(e);
                    bpm = own;
                }
                double beat, conf;
                if (!bpm || !phase(e, bpm, &beat, &conf)) {
                    unsigned long n = atomic_load(&e->bins);
                    double level = 0;
                    for (unsigned long i = 0; i < 400 && i < n; i++) level += e->onset[(n - 1 - i) % Keep];
                    if (level < 0.4) {  // nothing heard while Spotify says it's playing
                        silent += 0.5;
                        say(outPath, @"no sound from Spotify yet: allow System Audio Recording for Hyperdrive if macOS asks");
                    } else {
                        silent = 0;
                        say(outPath, @"finding the beat");
                    }
                    continue;
                }
                silent = 0;
                if (bpm != lastBpm) { lastBpm = bpm; prevBeat = 0; }
                beat += delay;
                if (prevBeat > 0) {  // steady: move the grid only a little each time
                    double P = 60.0 / bpm, d = remainder(beat - prevBeat, P);
                    beat = prevBeat + (fabs(d) < 0.25 * P ? 0.3 * d : d);
                }
                prevBeat = beat;
                put(outPath, [NSString stringWithFormat:@"{\"bpm\": %d, \"beat\": %.4f, \"conf\": %.3f, \"at\": %.3f}",
                                bpm, beat, conf, now]);
            }
            AudioDeviceStop(device, cb);
        }
        if (cb) AudioDeviceDestroyIOProcID(device, cb);
        if (device) AudioHardwareDestroyAggregateDevice(device);
        if (tap) AudioHardwareDestroyProcessTap(tap);
        if (e->fft) vDSP_destroy_fftsetup(e->fft);
        return code;
    }
}
