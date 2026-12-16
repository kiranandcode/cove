// Add typing-driven rhythmic accents to the local Spotify output in Match.
#import <Foundation/Foundation.h>
#import <CoreAudio/AudioHardwareTapping.h>
#import <CoreAudio/CATapDescription.h>
#import <AudioToolbox/AudioToolbox.h>
#include <stdatomic.h>
#include <math.h>
#include <poll.h>
#include <unistd.h>
#include <arpa/inet.h>
#include <sys/socket.h>

enum { Capacity = 16384, Frames = 256, Buffers = 3 };
enum { Fill = 1, Kick = 2 };
typedef struct {
    int64_t frame, anchor, lastOnset;
    unsigned matches, measuredBPM;
    double beat, bass[2], fast, slow, bassStep;
    bool rising;
} BeatGrid;

enum { History = 65536, Attacks = 8 };
typedef struct {
    int64_t start;
    double power, highs;
    unsigned samples;
} Attack;
typedef struct {
    unsigned delay, age;
    double gain, decay, low[2];
} Grain;

typedef struct {
    double songPower, treblePower, meterStep;
    float history[History][2];
    Attack attacks[Attacks];
    unsigned attackCount;
    Grain tap, kick;
    unsigned fillLeft, spacing, untilFill, cooldown;
    double pendingTick;
    unsigned pendingHit, wait;
    BeatGrid grid;
} Percussion;

typedef enum { SongBeat, TapHit, FillStart, FillHit, KickHit } VisualKind;
typedef struct {
    int64_t frame;
    VisualKind kind;
    double strength, beatSeconds;
} VisualEvent;

typedef struct {
    float ring[Capacity][2];
    atomic_uint written, consumed, trigger, shape;
    atomic_bool pumping, badFormat, hasSignal;
    atomic_uint bpm, hit, hitSerial, sourceEpoch;
    unsigned seen, seenHit, seenEpoch;
    VisualEvent visuals[64];
    atomic_uint visualWrite, visualRead;
    int64_t lastBeatFrame;
    Percussion drums;
    double rate, phase, depth, targetDepth, release, attack, step;
    unsigned hold, subdivisions;
    double low[2], lowStep;
    double keyEnvelope, keyDecay;
} Shake;

static void capture(Shake *s, const AudioBufferList *in) {
    unsigned w = atomic_load_explicit(&s->written, memory_order_relaxed);
    bool split = in->mNumberBuffers == 2 && in->mBuffers[0].mNumberChannels == 1 &&
                 in->mBuffers[1].mNumberChannels == 1;
    bool stereo = in->mNumberBuffers == 1 && in->mBuffers[0].mNumberChannels == 2;
    if (!split && !stereo) { atomic_store(&s->badFormat, true); return; }
    const AudioBuffer a = in->mBuffers[0], b = in->mBuffers[split ? 1 : 0];
    if (!a.mData || !b.mData) return;
    const float *left = a.mData, *right = split ? b.mData : left+1;
    unsigned stride = split ? 1 : 2;
    unsigned frames = MIN(a.mDataByteSize, b.mDataByteSize) / (sizeof(float)*stride);
    unsigned free = Capacity - (w - atomic_load_explicit(&s->consumed, memory_order_acquire));
    float peak = 0;
    for (unsigned i = 0; i < MIN(free, frames); i++, w++) {
        s->ring[w % Capacity][0] = left[i*stride];
        s->ring[w % Capacity][1] = right[i*stride];
        peak = fmaxf(peak, fmaxf(fabsf(left[i*stride]), fabsf(right[i*stride])));
    }
    if (peak > 1e-6f) atomic_store(&s->hasSignal, true);
    atomic_store_explicit(&s->written, w, memory_order_release);
}

// Single audio-thread producer. The control thread handles clock conversion
// and socket I/O so drawing cannot block playback.
static void visualEvent(Shake *s, VisualKind kind, int64_t frame, double strength) {
    unsigned w = atomic_load_explicit(&s->visualWrite, memory_order_relaxed);
    if (w - atomic_load_explicit(&s->visualRead, memory_order_acquire) >= 64) return;
    BeatGrid *g = &s->drums.grid;
    s->visuals[w % 64] = (VisualEvent){frame, kind, strength, g->matches >= 2 ? g->beat/s->rate : 0};
    atomic_store_explicit(&s->visualWrite, w+1, memory_order_release);
}

static void sendVisuals(Shake *s, AudioQueueRef queue, int fd, unsigned port, bool heartbeat) {
    unsigned r = atomic_load_explicit(&s->visualRead, memory_order_relaxed);
    unsigned w = atomic_load_explicit(&s->visualWrite, memory_order_acquire);
    if (fd >= 0 && port && (w != r || heartbeat)) {
        struct sockaddr_in dest = {.sin_family=AF_INET, .sin_port=htons(port),
                                   .sin_addr.s_addr=htonl(INADDR_LOOPBACK)};
        if (heartbeat) sendto(fd, "{}", 2, MSG_DONTWAIT, (struct sockaddr *)&dest, sizeof(dest));
        AudioTimeStamp clock = {0};
        if (w != r && !AudioQueueGetCurrentTime(queue, NULL, &clock, NULL) &&
            (clock.mFlags & kAudioTimeStampSampleTimeValid)) {
            double origin = NSDate.date.timeIntervalSince1970 - clock.mSampleTime/s->rate;
            static const char *names[] = {"beat","tap","fill_start","fill","kick"};
            for (; r != w; r++) {
                VisualEvent e = s->visuals[r % 64];
                char msg[144];
                int n = snprintf(msg,sizeof(msg),"{\"kind\":\"%s\",\"at\":%.6f,\"strength\":%.3f,\"beat\":%.6f}",
                                 names[e.kind],origin+e.frame/s->rate,e.strength,e.beatSeconds);
                sendto(fd,msg,n,MSG_DONTWAIT,(struct sockaddr *)&dest,sizeof(dest));
            }
        }
    }
    atomic_store_explicit(&s->visualRead,w,memory_order_release);
}

// Track attacks in the unprocessed song. Only trust phase after a second
// attack agrees with the beat; abandon the grid during unmetered passages.
static void followBeat(Shake *s, unsigned r, unsigned frames, unsigned knownBPM) {
    BeatGrid *g = &s->drums.grid;
    if (!frames) return;
    if (knownBPM != g->measuredBPM) {
        g->matches = 0;
        g->beat = 0;
        g->measuredBPM = knownBPM;
    }
    double energy = 0;
    for (unsigned i = 0; i < frames; i++) {
        for (unsigned c = 0; c < 2; c++) {
            double dry = s->ring[(r+i)%Capacity][c];
            g->bass[c] += g->bassStep * (dry - g->bass[c]);
            energy += g->bass[c]*g->bass[c] + 0.10*dry*dry;
        }
    }
    energy /= 2*frames;
    double dt = frames / s->rate;
    g->fast += (1-exp(-dt/0.009)) * (energy-g->fast);
    g->slow += (1-exp(-dt/0.15)) * (energy-g->slow);
    bool rising = g->fast > 1.65*g->slow && g->fast > 0.000001;
    if (g->matches && g->frame-g->anchor > 4*g->beat) g->matches = 0;
    if (rising && !g->rising && (!g->matches || g->frame-g->lastOnset > 0.10*s->rate)) {
        double interval = g->frame-g->lastOnset;
        g->lastOnset = g->frame;
        if (!g->matches) {
            g->beat = s->rate*60/(knownBPM ? knownBPM : 120);
            g->anchor = g->frame;
            g->matches = 1;
        } else {
            if (!knownBPM && g->matches == 1 && interval >= 0.32*s->rate && interval <= 0.9*s->rate)
                g->beat = interval;
            int beats = (int)llround((g->frame-g->anchor)/g->beat);
            double error = g->frame-g->anchor-beats*g->beat;
            if (beats >= 1 && fabs(error) < 0.105*g->beat) {
                g->anchor = g->frame - llround(0.35*error);
                if (!knownBPM) g->beat += 0.15*error/beats;
                g->matches++;
            }
        }
    }
    g->rising = rising;
}

static unsigned nextSixteenth(const BeatGrid *g, double rate) {
    if (g->matches < 2) return 0;
    double step = g->beat/4;
    double phase = fmod((double)(g->frame-g->anchor), step);
    return phase < rate*0.009 ? 0 : (unsigned)llround(step-phase);
}

// Keep only dry stereo PCM in a short circular buffer. Prefer a bright
// attack for a tap and a bass-rich one for a kick. Preserve its pitch.
static void startGrain(Shake *s, Grain *voice, int64_t frame, bool kick,
                       double strength, unsigned bpm) {
    Percussion *d = &s->drums;
    Attack *best = NULL;
    double bestScore = -1;
    for (unsigned k = 0; k < MIN(d->attackCount, Attacks); k++) {
        Attack *a = &d->attacks[(d->attackCount-1-k) % Attacks];
        int64_t age = frame-a->start;
        if (age < s->rate*0.022 || age >= MIN(History-1, s->rate*0.85) ||
            !a->samples || a->power/a->samples < 1e-6) continue;
        double bright = fmin(1, a->highs/a->power);
        double score = (0.20 + (kick ? 1-bright : bright)) / (1+age/s->rate);
        if (score > bestScore) { bestScore = score; best = a; }
    }
    double scale = best ? sqrt(d->songPower / (best->power/best->samples)) : 1;
    *voice = (Grain){
        .delay = best ? (unsigned)(frame-best->start) : 0,
        .gain = strength * fmin(1.8, fmax(0.55, scale)),
        .decay = exp(-1 / (s->rate * (60.0/bpm) * (kick ? 0.18 : 0.085)))
    };
    if (!kick) d->cooldown = (unsigned)(s->rate*60/(bpm*8));
}

static void mixGrain(Shake *s, Grain *v, int64_t frame, bool kick, double accent[2]) {
    if (v->gain < 0.001) return;
    unsigned idx = (frame - v->delay) % History;
    double gain = v->gain * fmin(1, ++v->age / (0.002*s->rate));
    for (unsigned c = 0; c < 2; c++) {
        double x = s->drums.history[idx][c];
        v->low[c] += s->lowStep*(x-v->low[c]);
        accent[c] += gain * (kick ? 0.55*x + 0.45*v->low[c] : 1.35*x - 0.65*v->low[c]);
    }
    v->gain *= v->decay;
}

static void render(Shake *s, float *out, unsigned frames) {
    unsigned r = atomic_load_explicit(&s->consumed, memory_order_relaxed);
    unsigned available = atomic_load_explicit(&s->written, memory_order_acquire) - r;
    Percussion *d = &s->drums;
    unsigned epoch = atomic_load(&s->sourceEpoch);
    if (epoch != s->seenEpoch) {
        s->seenEpoch = epoch;
        BeatGrid grid = {.frame=d->grid.frame, .bassStep=d->grid.bassStep};
        d->grid = grid;
        d->attackCount = d->fillLeft = d->pendingHit = d->cooldown = 0;
        d->tap.gain = d->kick.gain = d->pendingTick = 0;
        d->songPower = d->treblePower = 0;
        s->low[0] = s->low[1] = 0;
    }
    unsigned bpm = atomic_load(&s->bpm);
    if (bpm < 60 || bpm > 200) bpm = 0;
    followBeat(s, r, MIN(available, frames), bpm);
    BeatGrid *g = &d->grid;
    if (g->rising && g->lastOnset == g->frame && available)
        d->attacks[d->attackCount++ % Attacks] = (Attack){.start=g->frame};
    int64_t beatFrame = -1;
    if (g->matches >= 2) {
        int64_t nearest = g->anchor + llround(round((g->frame-g->anchor)/g->beat)*g->beat);
        if (nearest >= g->frame - s->rate*0.016 && nearest < g->frame+frames)
            beatFrame = MAX(g->frame, nearest);
    } else if (g->rising && g->lastOnset == g->frame) {
        beatFrame = g->frame;
    }
    if (beatFrame >= 0 && (!s->lastBeatFrame || beatFrame-s->lastBeatFrame > 0.20*s->rate)
        && g->slow > 0.000001) {
        visualEvent(s, SongBeat, beatFrame, fmin(1, 0.3+2.8*sqrt(g->slow)));
        s->lastBeatFrame = beatFrame;
    }
    if (!bpm) bpm = d->grid.matches >= 2 ? (unsigned)round(60*s->rate/d->grid.beat) : 120;
    unsigned key = atomic_load(&s->trigger);
    if (key != s->seen) {
        s->seen = key;
        unsigned shape = atomic_load(&s->shape);
        bool send = shape > 20;
        double amount = send ? 1 : MIN(shape, 16) / 16.0;
        if (!send && !d->fillLeft) {
            if (!d->pendingTick && !d->pendingHit) d->wait = nextSixteenth(&d->grid, s->rate);
            d->pendingTick = fmax(d->pendingTick, 0.84 + 0.36 * amount);
        }
        // Start an isolated key on the crest; keep the rhythm during a run.
        if (s->depth < 0.12) s->phase = 0.5;
        s->keyEnvelope = 1;
        s->targetDepth = 0.45 + 0.55 * amount;
        s->subdivisions = (send || amount >= 0.65) ? 4 : 2;
        s->step = (4 + 7 * amount) / s->rate;
        s->hold = (unsigned)(s->rate * (send ? 0.33 : 0.07 + 0.19 * amount));
    }
    unsigned hitSerial = atomic_load(&s->hitSerial);
    if (hitSerial != s->seenHit) {
        s->seenHit = hitSerial;
        if (!d->pendingHit && !d->pendingTick) d->wait = nextSixteenth(&d->grid, s->rate);
        d->pendingHit = atomic_load(&s->hit);
    }
    if (g->matches >= 2 && s->subdivisions) {
        s->step = s->subdivisions / g->beat;
        s->phase = fmod(0.5 + (g->frame-g->anchor)*s->step, 1.0);
    }
    Attack *latest = d->attackCount ? &d->attacks[(d->attackCount-1)%Attacks] : NULL;
    for (unsigned i = 0; i < frames; i++) {
        if (d->wait) {
            d->wait--;
        } else if (d->pendingHit || d->pendingTick) {
            if (d->pendingHit == Kick) {
                visualEvent(s, KickHit, g->frame+i, 1);
                startGrain(s, &d->kick, g->frame+i, true, 1.5, bpm);
            } else if (d->pendingHit == Fill) {
                d->fillLeft = 3;
                d->untilFill = 0;
                d->spacing = (unsigned)round(s->rate * 60 / (4 * bpm));
            } else if (!d->cooldown && !d->fillLeft) {
                startGrain(s, &d->tap, g->frame+i, false, d->pendingTick, bpm);
                visualEvent(s, TapHit, g->frame+i, d->pendingTick);
            }
            d->pendingHit = 0;
            d->pendingTick = 0;
        }
        s->depth += s->attack * (s->targetDepth - s->depth);
        double wave = 0.5 - 0.5 * cos(2 * M_PI * s->phase);
        double punch = s->depth * (0.08 + 0.38 * wave * wave);
        double brightness = s->depth * (0.22 + 0.95 * wave + 0.55 * s->keyEnvelope);
        if (s->hold) s->hold--;
        else s->targetDepth *= s->release;
        s->phase += s->step;
        if (s->phase >= 1) s->phase -= 1;
        s->keyEnvelope *= s->keyDecay;
        int64_t frame = g->frame+i;
        for (unsigned c = 0; c < 2; c++)
            d->history[frame%History][c] = i < available ? s->ring[(r+i)%Capacity][c] : 0;
        if (d->cooldown) d->cooldown--;
        if (d->fillLeft && !d->untilFill) {
            double strength = 0.9 + (3-d->fillLeft)*0.18;
            startGrain(s, &d->tap, frame, false, strength, bpm);
            visualEvent(s, d->fillLeft == 3 ? FillStart : FillHit, frame, strength);
            d->fillLeft--;
            d->untilFill = d->spacing;
        }
        if (d->untilFill) d->untilFill--;
        double drum[2] = {0};
        mixGrain(s, &d->tap, frame, false, drum);
        mixGrain(s, &d->kick, frame, true, drum);
        double power = 0, highs = 0;
        double accent[2], pressure = 0;
        for (unsigned c = 0; c < 2; c++) {
            float dry = i < available ? s->ring[(r+i) % Capacity][c] : 0;
            out[2*i+c] = dry;
            s->low[c] += s->lowStep * (dry - s->low[c]);
            double high = dry - s->low[c];
            power += dry * dry;
            highs += high * high;
            double tonalMix = 1 - 0.65 * fmin(1, fmax(d->tap.gain, d->kick.gain));
            accent[c] = tonalMix * (punch * dry + brightness * high) + 2.0 * drum[c];  // +6 dB for percussion; the stereo peak limiter follows
            // Share headroom between channels; only compress the added accent.
            double room = accent[c] >= 0 ? 1.0 - dry : 1.0 + dry;
            pressure = fmax(pressure, fabs(accent[c]) / fmax(1e-12, room));
        }
        if (latest && frame-latest->start < 0.024*s->rate) {
            latest->power += 0.5*power;
            latest->highs += 0.5*highs;
            latest->samples++;
        }
        d->songPower += d->meterStep * (0.5 * power - d->songPower);
        d->treblePower += d->meterStep * (0.5 * highs - d->treblePower);
        for (unsigned c = 0; c < 2; c++)
            out[2*i+c] += accent[c] / (1.0 + pressure);
    }
    d->grid.frame += frames;
    atomic_store_explicit(&s->consumed, r + MIN(available, frames), memory_order_release);
}

static void output(void *ctx, AudioQueueRef queue, AudioQueueBufferRef buf) {
    Shake *s = ctx;
    if (!atomic_load(&s->pumping)) return;
    render(s, buf->mAudioData, Frames);
    buf->mAudioDataByteSize = Frames * 2 * sizeof(float);
    if (AudioQueueEnqueueBuffer(queue, buf, 0, NULL)) atomic_store(&s->badFormat, true);
}

static NSDictionary *control(NSString *path) {
    NSData *data = [NSData dataWithContentsOfFile:path];
    if (!data) return nil;
    id ctl = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    if (![ctl isKindOfClass:NSDictionary.class] || ![ctl[@"mode"] isEqual:@"match"])
        return nil;
    double age = NSDate.date.timeIntervalSince1970 - [ctl[@"at"] doubleValue];
    return age >= 0 && age < 5 ? ctl : nil;
}

int spotifyEffects(NSArray *processes, NSString *path) API_AVAILABLE(macos(14.2)) {
    if (!processes.count || !control(path)) return 1;
    CATapDescription *desc = [[CATapDescription alloc] initStereoMixdownOfProcesses:processes];
    desc.privateTap = YES;
    desc.name = @"Hyperdrive Spotify accents";
    desc.muteBehavior = CATapMutedWhenTapped;
    NSDictionary *config = @{
        @kAudioAggregateDeviceNameKey: desc.name,
        @kAudioAggregateDeviceUIDKey: NSUUID.UUID.UUIDString,
        @kAudioAggregateDeviceIsPrivateKey: @YES,
        @kAudioAggregateDeviceTapListKey: @[@{@kAudioSubTapUIDKey: desc.UUID.UUIDString}]
    };
    AudioObjectID tap = 0, device = 0;
    AudioDeviceIOProcID callback = NULL;
    AudioQueueRef queue = NULL;
    AudioQueueBufferRef buffers[Buffers] = {0};
    AudioStreamBasicDescription format = {0};
    AudioObjectPropertyAddress prop = {kAudioTapPropertyFormat,kAudioObjectPropertyScopeGlobal,
                                       kAudioObjectPropertyElementMain};
    UInt32 bytes = sizeof(format);
    Shake *s = calloc(1, sizeof(*s));
    if (!s) return 1;
    int result = 1;
    int visualSocket = socket(AF_INET, SOCK_DGRAM, 0);
    bool started = false;
    NSDictionary *initial = control(path);
    double last = [initial[@"pulse"] doubleValue], lastHit = [initial[@"hit_at"] doubleValue];
    struct pollfd owner = {STDIN_FILENO, POLLIN, 0};
    if (AudioHardwareCreateProcessTap(desc, &tap) ||
        AudioObjectGetPropertyData(tap, &prop, 0, NULL, &bytes, &format)) goto done;
    if (format.mFormatID != kAudioFormatLinearPCM || format.mBitsPerChannel != 32 ||
        !(format.mFormatFlags & kAudioFormatFlagIsFloat) || format.mChannelsPerFrame != 2 ||
        format.mSampleRate < 8000) goto done;
    s->rate = format.mSampleRate;
    s->drums.grid.bassStep = 1 - exp(-2 * M_PI * 180 / s->rate);
    s->drums.meterStep = 1 - exp(-1 / (s->rate * 0.12));
    s->lowStep = 1 - exp(-2 * M_PI * 1500 / s->rate);
    s->keyDecay = exp(-1 / (s->rate * 0.12));
    s->attack = 1 - exp(-1 / (s->rate * 0.003));
    s->release = exp(-1 / (s->rate * 0.095));
    AudioStreamBasicDescription stereo = {s->rate, kAudioFormatLinearPCM,
        kAudioFormatFlagsNativeFloatPacked, 8, 1, 8, 2, 32, 0};
    if (AudioQueueNewOutput(&stereo, output, s, NULL, NULL, 0, &queue)) goto done;
    for (unsigned i = 0; i < Buffers; i++)
        if (AudioQueueAllocateBuffer(queue, Frames*8, &buffers[i])) goto done;
    if (AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)config, &device) ||
        AudioDeviceCreateIOProcIDWithBlock(&callback, device, NULL,
            ^(const AudioTimeStamp *t, const AudioBufferList *in, const AudioTimeStamp *ti,
              AudioBufferList *out, const AudioTimeStamp *to) { capture(s, in); }) ||
        AudioDeviceStart(device, callback)) goto done;
    started = true;
    for (int i = 0; i < 100 && atomic_load(&s->written) < Frames*Buffers; i++) usleep(3000);
    if (atomic_load(&s->written) < Frames*Buffers) goto done;
    atomic_store(&s->pumping, true);
    for (unsigned i = 0; i < Buffers; i++) output(s, queue, buffers[i]);
    if (atomic_load(&s->badFormat) || AudioQueueStart(queue, NULL)) goto done;

    unsigned lastRead = 0, lastWrite = 0, ticks = 0;
    while (!atomic_load(&s->badFormat)) {
        @autoreleasepool {
            NSDictionary *ctl = control(path);
            if (!ctl) { result = 0; break; }
            sendVisuals(s, queue, visualSocket, [ctl[@"visual_port"] unsignedIntValue], ticks%40 == 0);
            if (poll(&owner, 1, 0) > 0) {
                unsigned char tempos[32];
                ssize_t count = read(owner.fd, tempos, sizeof(tempos));
                if (count <= 0) { result = 0; break; }
                for (ssize_t i=0; i<count; i++) {
                    if (tempos[i] == 255) atomic_fetch_add(&s->sourceEpoch, 1);
                    else atomic_store(&s->bpm, tempos[i]);
                }
            }
            double hitAt = [ctl[@"hit_at"] doubleValue];
            if (hitAt != lastHit && NSDate.date.timeIntervalSince1970 - hitAt < 0.20) {
                atomic_store(&s->hit, [ctl[@"hit"] isEqual:@"kick"] ? Kick : Fill);
                atomic_fetch_add(&s->hitSerial, 1);
            }
            lastHit = hitAt;
            double stamp = [ctl[@"pulse"] doubleValue];
            if (stamp != last && NSDate.date.timeIntervalSince1970 - stamp < 0.20) {
                atomic_store(&s->shape, [ctl[@"shape"] unsignedIntValue]);
                atomic_fetch_add(&s->trigger, 1);
            }
            last = stamp;
            if (++ticks == 320 && !atomic_load(&s->hasSignal)) break;
            if (ticks % 80 == 0) {
                unsigned r = atomic_load(&s->consumed), w = atomic_load(&s->written);
                if (r == lastRead || w == lastWrite) break;
                lastRead = r; lastWrite = w;
            }
        }
        usleep(6000);
    }
done:
    atomic_store(&s->pumping, false);
    if (started) AudioDeviceStop(device, callback);
    if (queue) AudioQueueDispose(queue, true);
    if (callback) AudioDeviceDestroyIOProcID(device, callback);
    if (device) AudioHardwareDestroyAggregateDevice(device);
    if (tap) AudioHardwareDestroyProcessTap(tap);
    if (visualSocket >= 0) close(visualSocket);
    free(s);
    return result;
}
