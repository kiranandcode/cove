// Measure one window of local Spotify output. Keep only 5 ms energy envelopes.
#import <CoreAudio/CoreAudio.h>
#import <Foundation/Foundation.h>
#import <CoreAudio/CATapDescription.h>
#import <CoreAudio/AudioHardwareTapping.h>
#import <Accelerate/Accelerate.h>
#include <math.h>
#include <unistd.h>

enum { Hz = 200, Count = 16 * Hz, FFTSize = 1024 };
typedef struct {
    double onset[Count], previousBass, previousEnergy, low, bass, energy, alpha;
    float ring[FFTSize], window[FFTSize], work[FFTSize];
    float real[FFTSize/2], imag[FFTSize/2], spectrum[FFTSize/2];
    FFTSetup fft;
    unsigned cursor, width, frames, bins;
} Envelope;

static double spectralFlux(Envelope *e) {
    unsigned tail = FFTSize - e->cursor;
    memcpy(e->work, e->ring + e->cursor, tail * sizeof(float));
    memcpy(e->work + tail, e->ring, e->cursor * sizeof(float));
    vDSP_vmul(e->work, 1, e->window, 1, e->work, 1, FFTSize);
    DSPSplitComplex split = {e->real, e->imag};
    vDSP_ctoz((DSPComplex *)e->work, 2, &split, 1, FFTSize / 2);
    vDSP_fft_zrip(e->fft, &split, 1, 10, FFT_FORWARD);
    double flux = 0;
    for (int k = 1; k < FFTSize/2; k++) {
        float magnitude = log1pf(hypotf(e->real[k], e->imag[k]));
        flux += fmaxf(0, magnitude - e->spectrum[k]);
        e->spectrum[k] = magnitude;
    }
    return flux / 24;
}

static void consume(Envelope *e, const float *samples, unsigned frames) {
    for (unsigned i = 0; i < frames && e->bins < Count; i++) {
        double x = samples[i];
        e->ring[e->cursor] = x;
        e->cursor = (e->cursor + 1) % FFTSize;
        e->low += e->alpha * (x - e->low);
        e->bass += e->low * e->low;
        e->energy += x * x;
        if (++e->frames < e->width) continue;
        double bass = log1p(100 * sqrt(e->bass / e->width));
        double energy = log1p(100 * sqrt(e->energy / e->width));
        e->onset[e->bins++] = spectralFlux(e) + fmax(0, bass - e->previousBass)
                             + 0.5 * fmax(0, energy - e->previousEnergy);
        e->previousBass = bass;
        e->previousEnergy = energy;
        e->frames = 0;
        e->energy = e->bass = 0;
    }
}

static double correlation(const double *x, int n, int lag) {
    double xy = 0, xx = 0, yy = 0;
    for (int i = lag; i < n; i++) {
        xy += x[i] * x[i-lag];
        xx += x[i] * x[i];
        yy += x[i-lag] * x[i-lag];
    }
    return xy / (sqrt(xx * yy) + 1e-12);
}

static int tempo(Envelope *e, double sampleRate) {
    if (e->bins < 12 * Hz) return 0;
    // Real drums and human timing spread a transient across adjacent bins.
    for (int i = e->bins - 1; i >= 2; i--)
        e->onset[i] = (e->onset[i] + 2 * e->onset[i-1] + e->onset[i-2]) / 4;
    double mean = 0, scores[256] = {0};
    for (unsigned i = 0; i < e->bins; i++) mean += e->onset[i] / e->bins;
    if (mean < 0.0001) return 0;
    for (unsigned i = 0; i < e->bins; i++) e->onset[i] -= mean;
    double minute = 60 * sampleRate / e->width;
    int first = round(minute / 190), last = round(minute / 65), best = first;
    for (int lag = first-1; lag <= last+1; lag++) {
        scores[lag] = correlation(e->onset, e->bins, lag)
                    + 0.35 * correlation(e->onset, e->bins, 2 * lag);
        // Slight preference for the pulse around a typical walking/dance tempo.
        scores[lag] *= exp(-0.12 * fabs(log2(minute / lag / 120)));
        if (lag >= first && lag <= last && scores[lag] > scores[best]) best = lag;
    }
    if (scores[best] < 0.23) return 0;
    double left = scores[best-1], right = scores[best+1];
    double curvature = 2 * scores[best] - left - right;
    double offset = curvature > 0 ? fmax(-0.5, fmin(0.5, (right-left)/(2*curvature))) : 0;
    return (int)round(minute / (best + offset));
}

static AudioObjectPropertyAddress address(AudioObjectPropertySelector selector) {
    return (AudioObjectPropertyAddress){selector, kAudioObjectPropertyScopeGlobal,
                                        kAudioObjectPropertyElementMain};
}

static NSArray<NSNumber *> *spotifyProcesses(void) {
    AudioObjectPropertyAddress prop = address(kAudioHardwarePropertyProcessObjectList);
    UInt32 size = 0;
    if (AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &prop, 0, NULL, &size) || !size)
        return @[];
    NSMutableData *storage = [NSMutableData dataWithLength:size];
    AudioObjectID *ids = storage.mutableBytes;
    if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &prop, 0, NULL, &size, ids))
        return @[];
    NSMutableArray *result = [NSMutableArray array];
    prop = address(kAudioProcessPropertyBundleID);
    for (unsigned i = 0; i < size / sizeof(*ids); i++) {
        CFStringRef bundle = NULL;
        UInt32 bytes = sizeof(bundle);
        if (AudioObjectGetPropertyData(ids[i], &prop, 0, NULL, &bytes, &bundle)) continue;
        NSString *name = CFBridgingRelease(bundle);
        if ([name isEqual:@"com.spotify.client"] || [name hasPrefix:@"com.spotify.client."])
            [result addObject:@(ids[i])];
    }
    return result;
}

static int measure(void) API_AVAILABLE(macos(14.2)) {
    NSArray *processes = spotifyProcesses();
    if (!processes.count) { fprintf(stderr, "Waiting for local Spotify audio\n"); return 1; }
    CATapDescription *desc = [[CATapDescription alloc] initMonoMixdownOfProcesses:processes];
    desc.privateTap = YES;
    desc.name = @"Hyperdrive Spotify BPM";
    AudioObjectID tap = 0, device = 0;
    AudioDeviceIOProcID callback = NULL;
    AudioStreamBasicDescription format = {0};
    AudioObjectPropertyAddress prop = address(kAudioTapPropertyFormat);
    UInt32 size = sizeof(format);
    Envelope envelope = {0};
    Envelope *e = &envelope;
    NSDictionary *config = @{
        @kAudioAggregateDeviceNameKey: desc.name,
        @kAudioAggregateDeviceUIDKey: NSUUID.UUID.UUIDString,
        @kAudioAggregateDeviceIsPrivateKey: @YES,
        @kAudioAggregateDeviceTapListKey: @[@{@kAudioSubTapUIDKey: desc.UUID.UUIDString}]
    };
    OSStatus status = AudioHardwareCreateProcessTap(desc, &tap);
    if (status) goto done;
    status = AudioObjectGetPropertyData(tap, &prop, 0, NULL, &size, &format);
    if (status || format.mFormatID != kAudioFormatLinearPCM ||
        !(format.mFormatFlags & kAudioFormatFlagIsFloat) || format.mBitsPerChannel != 32 ||
        format.mChannelsPerFrame != 1 || format.mSampleRate < 8000) goto done;
    e->width = (unsigned)round(format.mSampleRate / Hz);
    e->alpha = 1 - exp(-2 * M_PI * 180 / format.mSampleRate);
    status = AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)config, &device);
    if (status) goto done;
    e->fft = vDSP_create_fftsetup(10, kFFTRadix2);
    if (!e->fft) goto done;
    vDSP_hann_window(e->window, FFTSize, vDSP_HANN_NORM);
    status = AudioDeviceCreateIOProcIDWithBlock(&callback, device, NULL,
        ^(const AudioTimeStamp *now, const AudioBufferList *input, const AudioTimeStamp *inTime,
          AudioBufferList *output, const AudioTimeStamp *outTime) {
            if (!input->mNumberBuffers) return;
            AudioBuffer b = input->mBuffers[0];
            if (b.mData) consume(e, b.mData, b.mDataByteSize / sizeof(float));
        });
    if (status) goto done;
    status = AudioDeviceStart(device, callback);
    if (!status) {
        sleep(17);
        AudioDeviceStop(device, callback);
    }
done:
    if (callback) AudioDeviceDestroyIOProcID(device, callback);
    if (e->fft) vDSP_destroy_fftsetup(e->fft);
    if (device) AudioHardwareDestroyAggregateDevice(device);
    if (tap) AudioHardwareDestroyProcessTap(tap);
    if (status || !e->bins) {
        fprintf(stderr, "Check System Audio Recording access (%d)\n", (int)status);
        return 1;
    }
    int bpm = tempo(e, format.mSampleRate);
    if (!bpm && e->previousEnergy == 0) {
        fprintf(stderr, "No local signal · check audio access or Spotify device\n");
        return 1;
    }
    printf("%d\n", bpm);
    return 0;
}

int spotifyEffects(NSArray *, NSString *) API_AVAILABLE(macos(14.2));

int main(int argc, const char **argv) {
    @autoreleasepool {
        if (@available(macOS 14.2, *)) {
            if (argc == 3 && !strcmp(argv[1], "--shake"))
                return spotifyEffects(spotifyProcesses(), [NSString stringWithUTF8String:argv[2]]);
            return measure();
        }
        fprintf(stderr, "BPM detection requires macOS 14.2\n");
        return 1;
    }
}
