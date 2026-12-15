#!/usr/bin/env python3
"""Render Hyperdrive's music: 4-bar loop stems for vertical layering, plus pluck
and stinger one-shots. Godot is too slow to synthesise per sample, so this runs
once (numpy) and Hyperdrive layers the WAVs by typing energy.

126 BPM, A minor, Am-F-C-G (one chord a bar). No vocals (lyrics hurt typing).
Sidechain pumping is baked into bass/arp/lead so it is sample-accurate.

    python3 music.py OUTDIR
"""
import os
import sys
import wave

import numpy as np

SR = 44100
BPM = 126
BEAT = 60.0 / BPM
BAR = 4 * BEAT
BARS = 4
N = int(round(BARS * BAR * SR))
VERSION = "4"
CHORDS = [[57, 60, 64], [53, 57, 60], [48, 52, 55], [55, 59, 62]]  # Am F C G (midi)
ROOTS = [45, 41, 48, 43]
PENTA = [69, 72, 74, 76, 79, 81, 84, 86, 88, 91]  # A minor pentatonic, A4..G6
rng = np.random.default_rng(7)


def hz(m):
    return 440.0 * 2 ** ((m - 69) / 12.0)


def lowpass(x, cutoff, slope=12.0):
    """Circular FFT low-pass: the loop's end runs into its start with no seam."""
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / SR)
    X *= 1.0 / np.sqrt(1.0 + (f / cutoff) ** (slope / 3.0))
    return np.fft.irfft(X, len(x))


def highpass(x, cutoff):
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / SR)
    X *= 1.0 - 1.0 / np.sqrt(1.0 + (f / cutoff) ** 4)
    return np.fft.irfft(X, len(x))


def saw(freq, n, detune=0.0):
    t = np.arange(n) / SR
    ph = (t * freq * (1 + detune) + rng.random()) % 1.0
    return 2.0 * ph - 1.0


def env(n, a, d, s, r_at, r):
    """ADSR over n samples; release starts at r_at seconds. Fades stay >= 3 ms."""
    t = np.arange(n) / SR
    a, r = max(a, 0.003), max(r, 0.003)
    e = np.where(t < a, t / a, s + (1 - s) * np.exp(-(t - a) / max(d, 1e-3)))
    rel = np.clip(1 - (t - r_at) / r, 0, 1)
    return e * np.where(t > r_at, rel, 1.0)


def place(buf, sig, at):
    """Add sig into the loop at sample `at`, wrapping round the end."""
    i = int(at) % len(buf)
    k = min(len(sig), len(buf) - i)
    buf[i:i + k] += sig[:k]
    if k < len(sig):
        buf[:len(sig) - k] += sig[k:]


def pump(depth=0.7, rel=0.13):
    """Sidechain-style duck on every beat."""
    t = (np.arange(N) / SR) % BEAT
    return 1.0 - depth * np.exp(-t / rel)


def norm(x, peak):
    m = np.max(np.abs(x)) or 1.0
    return x / m * peak


def write(path, x):
    x = np.clip(x, -1, 1)
    data = (x * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(data.tobytes())


def stem_pad():
    out = np.zeros(N)
    bn = int(BAR * SR)
    for b in range(BARS):
        sig = np.zeros(bn)
        for m in CHORDS[b]:
            for dt in (-0.006, 0.0, 0.007):
                sig += saw(hz(m), bn, dt)
        sig *= env(bn, 0.35, 0.8, 0.8, BAR - 0.35, 0.35)
        sub = np.sin(2 * np.pi * hz(ROOTS[b] - 12) * np.arange(bn) / SR) * env(bn, 0.05, 1, 1, BAR - 0.08, 0.08) * 2.2
        place(out, sig + sub, b * bn)
    return norm(lowpass(out, 800), 0.55)


def stem_hats():
    out = np.zeros(N)
    s16 = BEAT / 4
    for i in range(BARS * 16):
        n = int(0.06 * SR)
        noise = rng.standard_normal(n)
        accent = 1.0 if i % 4 == 2 else 0.35  # open on the off-beat 8th, ghosts between
        decay = 0.045 if i % 4 == 2 else 0.018
        place(out, noise * np.exp(-np.arange(n) / SR / decay) * accent, i * s16 * SR)
    return norm(lowpass(highpass(out, 6000), 10000), 0.35)


def stem_kick():
    out = np.zeros(N)
    n = int(0.4 * SR)
    t = np.arange(n) / SR
    f = 45 + 110 * np.exp(-t / 0.035)
    body = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t / 0.22)
    click = rng.standard_normal(n) * np.exp(-t / 0.002) * 0.3
    k = body + click
    k[: int(0.002 * SR)] *= np.linspace(0, 1, int(0.002 * SR))
    for i in range(BARS * 4):
        place(out, k, i * BEAT * SR)
    return norm(out, 0.9)


def stem_bass():
    out = np.zeros(N)
    e8 = BEAT / 2
    n = int(e8 * SR)
    for i in range(BARS * 8):
        b = (i // 8) % BARS  # integer: float floor put bar 4's downbeat in bar 3
        m = ROOTS[b] + (12 if i % 2 else 0)
        sig = saw(hz(m), n) + 0.6 * saw(hz(m), n, 0.004)
        sig *= env(n, 0.004, 0.09, 0.35, e8 - 0.02, 0.02)
        place(out, sig, i * e8 * SR)
    return norm(lowpass(out, 900) * pump(0.85), 0.6)


def stem_arp():
    out = np.zeros(N)
    s16 = BEAT / 4
    n = int(s16 * 1.6 * SR)
    for i in range(BARS * 16):
        b = (i // 16) % BARS
        tones = CHORDS[b] + [CHORDS[b][0] + 12]
        m = tones[i % 4] + 12
        sig = saw(hz(m), n) * env(n, 0.002, 0.07, 0.0, s16 * 1.5, 0.02)
        place(out, sig, i * s16 * SR)
    return norm(lowpass(out, 3500) * pump(0.5), 0.32)


def stem_lead():
    out = np.zeros(N)
    pattern = [0, 0.75, 1.5, 2.5, 3.0]  # beats: a 3-3-2 push, then a pickup
    for b in range(BARS):
        tones = CHORDS[b]
        for k, at in enumerate(pattern):
            m = tones[(k + b) % 3] + 24
            n = int(0.5 * SR)
            sig = sum(saw(hz(m), n, d) for d in (-0.012, -0.004, 0.0, 0.005, 0.013))
            sig *= env(n, 0.003, 0.16, 0.25, 0.32, 0.12)
            place(out, sig, (b * BAR + at * BEAT) * SR)
    return norm(lowpass(out, 5000) * pump(0.6), 0.3)


def pluck(m):
    n = int(0.45 * SR)
    sig = saw(hz(m), n) * 0.6 + np.sin(2 * np.pi * hz(m) * np.arange(n) / SR)
    sig *= env(n, 0.002, 0.12, 0.0, 0.4, 0.04)
    return norm(lowpass(sig, 4000), 0.5)


def impact():
    n = int(2.2 * SR)
    t = np.arange(n) / SR
    boom = np.sin(2 * np.pi * np.cumsum(30 + 90 * np.exp(-t / 0.08)) / SR) * np.exp(-t / 0.7)
    noise = lowpass(rng.standard_normal(n), 6000) * np.exp(-t / 0.25) * 0.5
    sig = boom + noise
    sig[: int(0.003 * SR)] *= np.linspace(0, 1, int(0.003 * SR))
    sig[-int(0.05 * SR):] *= np.linspace(1, 0, int(0.05 * SR))
    return norm(sig, 0.9)


def main(outdir):
    os.makedirs(outdir, exist_ok=True)
    stems = {"0-pad": stem_pad, "1-hats": stem_hats, "2-kick": stem_kick, "3-bass": stem_bass,
             "4-arp": stem_arp, "5-lead": stem_lead}
    for name, fn in stems.items():
        write(os.path.join(outdir, name + ".wav"), fn())
    for m in PENTA:
        write(os.path.join(outdir, "pluck-%d.wav" % m), pluck(m))
    write(os.path.join(outdir, "impact.wav"), impact())
    with open(os.path.join(outdir, "version"), "w") as f:
        f.write(VERSION)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/tmp/cove/hyperdrive/music")
