"""Surround on headphones: binaural rendering with measured HRTFs.

Not a widener and not crossfeed. Every channel is played through a virtual
loudspeaker at its real position (ITU-R BS.775: fronts at +-30 degrees,
centre at 0, surrounds at +-110 for 5.1, sides +-100 and backs +-145 for 7.1),
and each loudspeaker reaches each ear through the head-related impulse
response measured for that direction on a KEMAR dummy head (MIT Media Lab,
Gardner & Martin 1994, 710 directions; see hrir/README.md). That is the
physics of hearing a speaker: the time difference between the ears (up to
0.7 ms), the level difference, and the direction-dependent notches the pinna
cuts into the treble - the cue that tells front from back and up from down.

On top, the speakers stand in a room. Without one, even a perfect HRTF tends
to sound close to the head; real rooms are what put sound "out there". The
room is a shoebox (6.2 x 4.8 x 2.8 m) simulated with image sources up to the
third reflection, each reflection arriving from its own direction through its
own HRIR and losing a little treble per bounce, followed by a diffuse tail
(RT60 0.40 s in the bass, 0.22 s in the treble) whose interaural coherence
falls with frequency the way a diffuse field's does. `room` 0 is anechoic.

The measured set is diffuse-field equalised first: KEMAR's ear canal and
concha resonances are already in your headphones' tuning (that is what a
diffuse-field / Harman target means), so leaving them in would count them
twice and sound harsh. What stays is what differs between directions.

How the channels get here:

  * 5.1 / 7.1 output (a headset whose driver exposes 7.1, Realtek speaker
    setup set to 7.1, a virtual 7.1 cable): games and films send discrete
    channels and every one is rendered at its own position. Real surround.
  * Stereo output: the two channels become a speaker pair at +-30 degrees in
    the room - how the mix was made to be heard - plus, with `ambience`, a
    passive matrix decode of the difference signal (L-R) to the surrounds,
    delayed 12 / 14.5 ms and low-passed at 7 kHz like a Dolby Surround
    decoder. Film and TV soundtracks downmixed to stereo (Lt/Rt) carry their
    surround channel exactly there, so this recovers it rather than making
    something up; a centred voice has no L-R and stays in front.

Everything is linear and time-invariant, so it is a pure convolution job for
Equalizer APO: for each output layout and sample rate this file writes one
multichannel WAV (one channel per speaker-to-ear path) and apo.py routes the
channels through it. No extra latency beyond the HRIR onset (~1 ms).
"""

import hashlib
import json
import os
import struct
import sys
import threading
from fractions import Fraction

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(getattr(sys, "_MEIPASS", HERE), "hrir", "mit_kemar.npz")
VERSION = 1                       # bump when the maths changes: new file names
RATES = (44100, 48000, 88200, 96000, 176400, 192000)
SUBDIR = "eq-surround"
SOUND = 343.0

# APO's channel order per channel count, with each channel's azimuth
# (degrees, + = left) or None for the LFE.
LAYOUTS = {
    2: [("L", 30), ("R", -30)],
    6: [("L", 30), ("R", -30), ("C", 0), ("LFE", None), ("SL", 110), ("SR", -110)],
    8: [("L", 30), ("R", -30), ("C", 0), ("LFE", None),
        ("RL", 145), ("RR", -145), ("SL", 100), ("SR", -100)],
}

# the room: listener at the origin, x forward, y left, z up (metres)
ROOM = {"x": (-3.4, 2.8), "y": (-2.4, 2.4), "z": (-1.2, 1.6)}
RADIUS = 1.8                      # speakers on a circle at ear height
REFLECT = {"x": 0.82, "y": 0.82, "z": 0.72}   # amplitude per bounce (floor/ceiling deader)
BOUNCE_LP = 9000.0                # each bounce loses some treble (one-pole, Hz)
ROOM_HP = 120.0                   # reflections and tail start above this: a treated
                                  # room, so the virtual one adds no bass boom or holes
MAX_ORDER = 3
RT60 = ((ROOM_HP, 500, 0.40), (500, 4000, 0.32), (4000, 1e9, 0.22))   # band edges, seconds
COHERENCE = (0.85, 0.35, 0.05)    # interaural coherence of the tail per band
TAIL_START = 0.018                # s after the direct sound
LENGTH = 0.30                     # s of IR when the room is on


def default_params():
    return {"room": 0.5, "ambience": 0.5, "distance": RADIUS}


def _params(p):
    p = dict(default_params(), **(p or {}))
    return {"room": round(min(max(float(p["room"]), 0.0), 1.0), 2),
            "ambience": round(min(max(float(p["ambience"]), 0.0), 1.0), 2),
            # speakers must stay inside the room: 2.2 m is as far as the walls allow
            "distance": round(min(max(float(p["distance"]), 1.0), 2.2), 1)}


def key(params):
    p = _params(params)
    return hashlib.sha1(json.dumps([VERSION, p], sort_keys=True).encode()).hexdigest()[:10]


# ---- the measured set --------------------------------------------------------

def _unit(az, el):
    az, el = np.radians(az), np.radians(el)
    return np.stack([np.cos(el) * np.cos(az), np.cos(el) * np.sin(az), np.sin(el)], -1)


def _smooth_oct(f, p, frac):
    """Fractional-octave smoothing of a power spectrum on a linear grid."""
    out = np.empty_like(p)
    lo, hi = f * 2 ** (-0.5 * frac), f * 2 ** (0.5 * frac)
    c = np.concatenate([[0], np.cumsum(p)])
    df = f[1] - f[0]
    i0 = np.clip((lo / df).astype(int), 0, len(p) - 1)
    i1 = np.clip((hi / df).astype(int) + 1, 1, len(p))
    i1 = np.maximum(i1, i0 + 1)
    out[:] = (c[i1] - c[i0]) / (i1 - i0)
    return out


def _minphase(mag, n):
    """Minimum-phase FIR of length n with magnitude `mag` (rfft grid)."""
    nfft = 2 * (len(mag) - 1)
    cep = np.fft.irfft(np.log(np.maximum(mag, 1e-6)), nfft)
    w = np.zeros(nfft)
    w[0] = 1
    w[1:nfft // 2] = 2
    w[nfft // 2] = 1
    h = np.fft.irfft(np.exp(np.fft.rfft(cep * w)), nfft)[:n]
    fade = n // 8
    h[-fade:] *= 0.5 * (1 + np.cos(np.linspace(0, np.pi, fade)))
    return h


def _resample(x, r1, r2, axis=-1):
    """Band-limited resampling by FFT (fine for short, zero-padded IRs)."""
    if r1 == r2:
        return x
    fr = Fraction(r2, r1)
    n = x.shape[axis]
    k = -(-2 * n // fr.denominator)                    # ceil, with room against wrap
    n1, n2 = k * fr.denominator, k * fr.numerator
    X = np.fft.rfft(x, n1, axis=axis)
    m2 = n2 // 2 + 1
    if m2 > X.shape[axis]:
        pad = [(0, 0)] * X.ndim
        pad[axis] = (0, m2 - X.shape[axis])
        X = np.pad(X, pad)
    else:
        X = np.take(X, range(m2), axis=axis)
    y = np.fft.irfft(X, n2, axis=axis) * (n2 / n1)
    return np.take(y, range(int(np.ceil(n * r2 / r1))), axis=axis)


class Hrtf:
    """The MIT KEMAR set, diffuse-field equalised, at any sample rate.

    Each measured HRIR is rebuilt as a minimum-phase filter plus a pure delay
    (its arrival time at that ear, which carries the interaural time
    difference). Listeners can't tell that model from the measured responses
    (Kulkarni, Isabelle & Colburn 1999), and it lets the magnitude be
    corrected freely:

      * below 300 Hz the measurement loudspeaker ran out of bass, so the data
        falls 20 dB by 30 Hz. A head is acoustically transparent down there -
        both ears get the same level - so the response is held at the 200-300
        Hz level of both ears all the way down. Without this the surround would eat the bass.
      * diffuse-field equalisation, see the module docstring.
    """

    NFFT = 8192
    TAPS = 1024                       # at 44.1 kHz, before the delay

    def __init__(self, path=DATA):
        d = np.load(path)
        self.rate0 = int(d["rate"])
        ir = d["ir"].astype(np.float64) * float(d["scale"])        # (n, taps, 2): left, right ear
        self.az, self.el = d["az"].astype(float), d["el"].astype(float)
        self.dirs = _unit(self.az, self.el)
        self.ir0 = self._rebuild(ir)
        self._cache = {}
        self._lock = threading.Lock()

    def _onsets(self, ir, up=8):
        """Arrival time (s) per IR and ear: first point within 20 dB of the peak,
        on an 8x band-limited upsampled copy."""
        n = ir.shape[1]
        X = np.fft.rfft(ir, n, axis=1)
        X = np.pad(X, ((0, 0), (0, n * up // 2 + 1 - X.shape[1]), (0, 0)))
        x = np.abs(np.fft.irfft(X, n * up, axis=1))
        first = np.argmax(x >= 0.1 * x.max(axis=1, keepdims=True), axis=1)
        return first / (self.rate0 * up)

    def _rebuild(self, ir):
        nfft = self.NFFT
        f = np.fft.rfftfreq(nfft, 1 / self.rate0)
        mag = np.abs(np.fft.rfft(ir, nfft, axis=1))                  # (n, bins, 2)
        # bass: hold the 200-300 Hz level (per IR and ear) below 200 Hz,
        # with a log-frequency crossfade from 300 down to 150 Hz
        ref = np.exp(np.log(mag[:, (f >= 200) & (f <= 300)]).mean(axis=(1, 2), keepdims=True))
        w = np.clip(np.log(f / 150 + 1e-12) / np.log(300 / 150), 0, 1)[None, :, None]
        mag = np.exp(w * np.log(np.maximum(mag, 1e-9)) + (1 - w) * np.log(ref))
        # diffuse field: the solid-angle-weighted mean power of every direction
        # (rings at high elevation are small and sampled sparsely)
        wt = np.zeros(len(self.el))
        for e in np.unique(self.el):
            ring = self.el == e
            wt[ring] = max(np.cos(np.radians(e)), 0.03) / ring.sum()
        df = ((mag ** 2).mean(axis=2) * wt[:, None]).sum(0) / wt.sum()
        df = _smooth_oct(f, df, 1 / 3)
        g = 1 / np.sqrt(df)
        g /= np.exp(np.mean(np.log(g[(f > 300) & (f < 3000)])))      # 0 dB in the mids
        # above 18 kHz the data is noise: hold, and never more than +-15 dB
        g = np.where(f > 18000, g[np.searchsorted(f, 18000)], g)
        g = np.clip(g, 10 ** (-15 / 20), 10 ** (15 / 20))
        mag = mag * g[None, :, None]
        # minimum phase + the measured arrival time
        on = self._onsets(ir)
        on = on - on.min() + 0.0005                                   # 0.5 ms head start, causal
        cep = np.fft.irfft(np.log(np.maximum(mag, 1e-9)), nfft, axis=1)
        fold = np.zeros(nfft)
        fold[0] = fold[nfft // 2] = 1
        fold[1:nfft // 2] = 2
        Hm = np.exp(np.fft.rfft(cep * fold[None, :, None], nfft, axis=1))
        Hm *= np.exp(-2j * np.pi * f[None, :, None] * on[:, None, :])
        taps = self.TAPS + int(np.ceil(on.max() * self.rate0)) + 8
        out = np.fft.irfft(Hm, nfft, axis=1)[:, :taps]
        fade = 128
        out[:, -fade:] *= (0.5 * (1 + np.cos(np.linspace(0, np.pi, fade))))[None, :, None]
        return out

    def at(self, rate):
        with self._lock:
            if rate not in self._cache:
                self._cache[rate] = _resample(self.ir0, self.rate0, rate, axis=1)
            return self._cache[rate]

    def nearest(self, vec):
        v = np.asarray(vec, float)
        return int(np.argmax(self.dirs @ (v / np.linalg.norm(v))))


_HRTF = None
_HRTF_LOCK = threading.Lock()


def hrtf():
    global _HRTF
    with _HRTF_LOCK:
        if _HRTF is None:
            _HRTF = Hrtf()
        return _HRTF


# ---- the room ------------------------------------------------------------------

def _images(src):
    """Image sources of `src` in the shoebox: (relative position, bounces per axis)."""
    per_axis = []
    for ax, s in zip("xyz", src):
        a, b = ROOM[ax]
        w, u = b - a, s - a            # box [0, w], source at u, listener at -a
        opts = []
        for n in range(-2, 3):
            opts.append((2 * n * w + u + a, abs(2 * n)))             # even: 2|n| bounces
            opts.append((2 * n * w - u + a, abs(2 * n - 1)))         # odd
        per_axis.append([(p, k) for p, k in opts if k <= MAX_ORDER])
    out = []
    for px, kx in per_axis[0]:
        for py, ky in per_axis[1]:
            for pz, kz in per_axis[2]:
                if kx + ky + kz <= MAX_ORDER:
                    out.append((np.array([px, py, pz]), (kx, ky, kz)))
    return out


def _band_masks(f):
    return [((f >= lo) & (f < hi)).astype(float) for lo, hi, _ in RT60]


def _speaker(h, az, rate, room, rng, n, radius=RADIUS):
    """Binaural IR (n, 2) of one loudspeaker at azimuth `az` in the room."""
    hr = h.at(rate)
    taps = hr.shape[1]
    out = np.zeros((n + taps, 2))
    src = radius * _unit(az, 0.0)
    base = radius / SOUND                                    # direct sound at t = 0
    by_order = [np.zeros((n + taps, 2)) for _ in range(MAX_ORDER + 1)]
    imgs = _images(src) if room > 0 else [(src, (0, 0, 0))]
    for pos, (kx, ky, kz) in imgs:
        r = np.linalg.norm(pos)
        d = int(round((r / SOUND - base) * rate))
        if d >= n:
            continue
        g = (radius / r) * REFLECT["x"] ** kx * REFLECT["y"] ** ky * REFLECT["z"] ** kz
        order = kx + ky + kz
        if order:
            g *= room
        by_order[order][d:d + taps] += g * hr[h.nearest(pos)]
    nfft = 1 << int(np.ceil(np.log2(2 * (n + taps))))
    f = np.fft.rfftfreq(nfft, 1 / rate)
    z = np.exp(-2j * np.pi * f / rate)
    a = np.exp(-2 * np.pi * BOUNCE_LP / rate)
    lp = (1 - a) / (1 - a * z)                               # one-pole, per bounce
    s = 1j * f / ROOM_HP
    hp = s * s / (s * s + np.sqrt(2) * s + 1)                # 2nd-order Butterworth
    for k, part in enumerate(by_order):
        if not part.any():
            continue
        if k == 0:
            out += part
        else:
            P = np.fft.rfft(part, nfft, axis=0) * (hp * lp ** k)[:, None]
            out += np.fft.irfft(P, nfft, axis=0)[:n + taps]
    out = out[:n]
    if room > 0:
        out += _tail(out, rate, rng, n)
    return out


def _tail(early, rate, rng, n):
    """Diffuse late reverb, level-matched to the early reflections it follows."""
    t = np.arange(n) / rate
    t0 = TAIL_START
    nfft = 1 << int(np.ceil(np.log2(2 * n)))
    f = np.fft.rfftfreq(nfft, 1 / rate)
    masks = _band_masks(f)
    tail = np.zeros((n, 2))
    # where the image sources thin out, the tail takes over at the same energy
    win = (t > t0 - 0.004) & (t < t0 + 0.012)
    early_e = (early[win] ** 2).mean() if win.any() else 0.0
    for (lo, hi, rt), coh, m in zip(RT60, COHERENCE, masks):
        n1, n2 = rng.standard_normal((2, n))
        ear_l = n1
        ear_r = coh * n1 + np.sqrt(1 - coh ** 2) * n2
        for e, sig in ((0, ear_l), (1, ear_r)):
            s = np.fft.irfft(np.fft.rfft(sig, nfft) * m, nfft)[:n]
            tail[:, e] += s * np.exp(-6.91 * np.maximum(t - t0, 0) / rt)
    ramp = np.clip((t - (t0 - 0.006)) / 0.012, 0, 1)
    tail *= ramp[:, None]
    tail_e = (tail[win] ** 2).mean()
    if tail_e > 0:
        tail *= np.sqrt(early_e / tail_e)
    fade = int(0.04 * rate)
    tail[-fade:] *= np.linspace(1, 0, fade)[:, None]
    return tail


def _lfe(rate, n, delay):
    """LFE to both ears: 120 Hz low-pass, no direction (it has none)."""
    x = np.zeros(n)
    x[delay] = 1.0
    nfft = 1 << int(np.ceil(np.log2(2 * n)))
    f = np.fft.rfftfreq(nfft, 1 / rate)
    s = 1j * f / 120.0
    H = 1 / (s * s + np.sqrt(2) * s + 1)                     # 2nd-order Butterworth
    y = np.fft.irfft(np.fft.rfft(x, nfft) * H, nfft)[:n]
    return np.stack([y, y], -1)


def _ambience_filter(rate, n, delay_s):
    """Surround decode path: delay plus 7 kHz low-pass (impulse response)."""
    x = np.zeros(n)
    x[int(round(delay_s * rate))] = 1.0
    nfft = 1 << int(np.ceil(np.log2(2 * n)))
    f = np.fft.rfftfreq(nfft, 1 / rate)
    s = 1j * f / 7000.0
    H = 1 / (s * s + np.sqrt(2) * s + 1)
    return np.fft.irfft(np.fft.rfft(x, nfft) * H, nfft)[:n]


def _conv(a, b, n):
    nfft = 1 << int(np.ceil(np.log2(len(a) + len(b))))
    return np.fft.irfft(np.fft.rfft(a, nfft) * np.fft.rfft(b, nfft), nfft)[:n]


def system(channels, rate, params):
    """The whole renderer as IRs: array (channels, 2 ears, taps).

    Normalised so a centred mono source (L = R) through the front pair keeps
    its loudness (mean power over 100 Hz - 8 kHz on a log scale = 0 dB).
    """
    p = _params(params)
    h = hrtf()
    room = p["room"]
    taps = h.at(rate).shape[1]
    n = int(LENGTH * rate) if room > 0 else taps + 8
    rng = np.random.default_rng(1234 + channels)
    spk = {}
    for name, az in LAYOUTS[channels if channels in LAYOUTS else 2]:
        spk[name] = _lfe(rate, n, int(0.0008 * rate)) * 0.7 if az is None else \
            _speaker(h, az, rate, room, rng, n, p["distance"])
    if channels == 2:
        amb = 0.6 * p["ambience"]
        L, R = spk["L"], spk["R"]
        if amb > 0:
            sl = _speaker(h, 110, rate, room, rng, n, p["distance"])
            sr = _speaker(h, -110, rate, room, rng, n, p["distance"])
            d1, d2 = _ambience_filter(rate, n, 0.012), _ambience_filter(rate, n, 0.0145)
            rear_l = np.stack([_conv(d1, sl[:, e], n) for e in (0, 1)], -1)
            rear_r = np.stack([_conv(d2, sr[:, e], n) for e in (0, 1)], -1)
            L = L + amb * (rear_l - rear_r)                      # SL = +(L-R), SR = -(L-R)
            R = R - amb * (rear_l - rear_r)
        sysm = np.stack([L.T, R.T])
    else:
        sysm = np.stack([spk[name].T for name, _ in LAYOUTS[channels]])
    # loudness match
    nfft = 1 << int(np.ceil(np.log2(2 * sysm.shape[-1])))
    f = np.fft.rfftfreq(nfft, 1 / rate)
    mono = np.fft.rfft(sysm[0] + sysm[1], nfft, axis=-1)          # (2 ears, bins)
    fl = np.geomspace(100, 8000, 200)
    idx = np.searchsorted(f, fl)
    pw = _smooth_oct(f, (np.abs(mono) ** 2).mean(0), 1 / 3)[idx]
    return sysm / np.sqrt(pw.mean())


CURVE_F = 20 * 1000 ** (np.arange(240) / 239)       # the grid apo.auto_preamp uses


def peak_curve(sysm, rate):
    """peak_db's worst case per frequency (dB on CURVE_F), so the auto preamp
    can add it to the EQ curve point by point instead of adding two peaks
    that sit at different frequencies - that double count made surround
    needlessly quiet whenever the EQ had a boost."""
    nfft = 1 << int(np.ceil(np.log2(2 * sysm.shape[-1])))
    f = np.fft.rfftfreq(nfft, 1 / rate)
    H = np.fft.rfft(sysm, nfft, axis=-1)
    cases = [H[0] + H[1], H[0] - H[1]] + list(H)
    worst = np.max([np.abs(c).max(0) for c in cases], axis=0)
    sm = np.sqrt(_smooth_oct(f, worst ** 2, 1 / 3))
    return 20 * np.log10(np.maximum(sm[np.searchsorted(f, CURVE_F)], 1e-9))


def peak_db(sysm, rate):
    """How far above 0 dB the renderer can push a signal, for the auto preamp.

    The loudest of: the front pair in phase (mono material), in anti-phase,
    and any single channel alone - per ear, on a 1/3-octave smoothed
    response. An unsmoothed reverberant response has needle peaks no music
    lines up with, and taking them at face value would cost 10 dB of volume
    for nothing.
    """
    nfft = 1 << int(np.ceil(np.log2(2 * sysm.shape[-1])))
    f = np.fft.rfftfreq(nfft, 1 / rate)
    H = np.fft.rfft(sysm, nfft, axis=-1)                         # (ch, ears, bins)
    cases = [H[0] + H[1], H[0] - H[1]] + list(H)
    worst = np.max([np.abs(c).max(0) for c in cases], axis=0)
    band = (f > 20) & (f < 20000)
    sm = np.sqrt(_smooth_oct(f, worst ** 2, 1 / 3))
    return float(20 * np.log10(sm[band].max()))


# ---- files for APO -----------------------------------------------------------

def write_wav(path, data, rate):
    """32-bit float WAV, data (frames, channels)."""
    data = np.ascontiguousarray(data, dtype="<f4")
    frames, ch = data.shape
    body = data.tobytes()
    fmt = struct.pack("<HHIIHH", 3, ch, rate, rate * ch * 4, ch * 4, 32)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", 4 + 8 + len(fmt) + 8 + 4 + 8 + len(body)) + b"WAVE")
        f.write(b"fmt " + struct.pack("<I", len(fmt)) + fmt)
        f.write(b"fact" + struct.pack("<II", 4, frames))
        f.write(b"data" + struct.pack("<I", len(body)) + body)
    os.replace(tmp, path)


def read_wav(path):
    """Counterpart of write_wav (and of 16-bit PCM), for the checks."""
    with open(path, "rb") as f:
        b = f.read()
    pos, fmt, data = 12, None, None
    while pos < len(b):
        cid, size = b[pos:pos + 4], struct.unpack("<I", b[pos + 4:pos + 8])[0]
        if cid == b"fmt ":
            fmt = struct.unpack("<HHIIHH", b[pos + 8:pos + 24])
        elif cid == b"data":
            data = b[pos + 8:pos + 8 + size]
        pos += 8 + size + (size & 1)
    tag, ch, rate, _, _, bits = fmt
    if bits == 24:
        u = np.frombuffer(data, np.uint8).reshape(-1, 3).astype(np.int32)
        a = ((u[:, 0] | (u[:, 1] << 8) | (u[:, 2] << 16)) << 8 >> 8) / 8388608.0
        return a.reshape(-1, ch), rate
    if bits == 32 and tag == 1:
        return np.frombuffer(data, "<i4").reshape(-1, ch) / 2147483648.0, rate
    if bits == 32:                                   # float (tag 3, or extensible float)
        return np.frombuffer(data, "<f4").reshape(-1, ch).astype(float), rate
    return np.frombuffer(data, "<i2").reshape(-1, ch) / 32768.0, rate


def file_name(params, rate, channels):
    return f"s-{key(params)}-{rate}-{channels}.wav"


_peaks = {}
_built = set()
_lock = threading.Lock()


def curves(params):
    """peak_curve of each layout at 48 kHz, cached: {channels: array}."""
    k = key(params)
    with _lock:
        if k in _peaks:
            return _peaks[k]
    out = {ch: peak_curve(system(ch, 48000, params), 48000) for ch in LAYOUTS}
    with _lock:
        _peaks[k] = out
    return out


def headroom(params):
    """Peak gain (dB) of each layout, never below 0."""
    return {ch: max(0.0, round(float(c.max()), 1)) for ch, c in curves(params).items()}


def ensure(config_dir, params, rates):
    """Write the IR files APO needs into <config>/eq-surround/, once.

    Returns the folder name relative to the config dir. Files of other
    settings are removed afterwards (APO is pointed at the new ones first).
    """
    d = os.path.join(config_dir, SUBDIR)
    os.makedirs(d, exist_ok=True)
    for rate in rates:
        for ch in LAYOUTS:
            path = os.path.join(d, file_name(params, rate, ch))
            if path in _built and os.path.exists(path):
                continue
            if not os.path.exists(path):
                s = system(ch, rate, params)                     # (ch, 2, taps)
                write_wav(path, s.reshape(-1, s.shape[-1]).T, rate)   # VA-l, VA-r, VB-l, ...
            _built.add(path)
    return SUBDIR


def cleanup(config_dir, keep_params):
    d = os.path.join(config_dir, SUBDIR)
    keep = f"s-{key(keep_params)}-"
    try:
        for f in os.listdir(d):
            if f.startswith("s-") and not f.startswith(keep):
                try:
                    os.remove(os.path.join(d, f))
                except OSError:
                    pass                          # APO may still hold it; next time
    except OSError:
        pass


# APO virtual channel names: V + speaker letter + ear
def vnames(channels):
    return [f"V{chr(65 + i)}{e}" for i in range(channels) for e in "LR"]


def apo_lines(params, rates, gains):
    """The config block. `gains`: channel count -> output factor."""
    folder = SUBDIR
    lines = [f"# surround: binaural, MIT KEMAR HRTF, room {int(_params(params)['room'] * 100)} %,"
             f" distance {_params(params)['distance']} m,"
             f" ambience {int(_params(params)['ambience'] * 100)} %", "Channel: all"]
    first_rate = True
    for rate in rates:
        lines.append(f"{'If' if first_rate else 'ElseIf'}: sampleRate == {rate}")
        first_rate = False
        first_ch = True
        for ch in LAYOUTS:
            v = vnames(ch)
            g = f"{gains.get(ch, 1.0):.4f}"
            lines.append(f"  {'If' if first_ch else 'ElseIf'}: inputChannelCount == {ch}")
            first_ch = False
            lines.append("    Copy: " + " ".join(f"{v[2 * i + e]}={i + 1}" for i in range(ch) for e in (0, 1)))
            lines.append("    Channel: " + " ".join(v))
            lines.append(f"    Convolution: {folder}\\{file_name(params, rate, ch)}")
            lines.append("    Channel: all")
            out = ["1=" + "+".join(f"{g}*{v[2 * i]}" for i in range(ch)),
                   "2=" + "+".join(f"{g}*{v[2 * i + 1]}" for i in range(ch))]
            out += [f"{i + 1}=0.0" for i in range(2, ch)]
            lines.append("    Copy: " + " ".join(out))
        lines.append("  EndIf:")
    lines.append("EndIf:")
    lines.append("Channel: all")
    return lines
