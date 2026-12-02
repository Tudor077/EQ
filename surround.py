"""7.1 surround on headphones, from real measurements.

    game (7.1) -> NGENUITY - 8 Channel Spatial -> [APO: the EQ] -> loopback here
      -> each speaker channel convolved with the HRIR of a KU 100 dummy head
         measured from that speaker's direction (+ the room, see below)
      -> 2 channels -> the headphones

Nothing is guessed or widened: the game hands over 8 separate channels, and
each one reaches the ears the way a real speaker at that angle does - the
interaural delay, level difference and pinna filtering are the dummy head's
own (data/ku100_circ360.npz, measured every 1 degree).

Space: dry HRIRs put the sound close, and on a voice panned to the centre the
two front speakers comb-filter (-7 dB at 1.8 kHz). Real speakers also reach
you through the walls, so Space adds the reflections of a treated 5.6 x 4.6 m
room (image sources, each through the HRIR of the direction it arrives from);
past 1 the room grows. Reverb is only the diffuse tail after them.

Runs in its own process (Surround below) so the window's thread work never
makes it skip.
"""

import math
import multiprocessing as mp
import os
import sys
import threading
import time
from collections import deque

import numpy as np

RATE = 48000
BLOCK = 240                         # 5 ms
CHANNELS = ["FL", "FR", "C", "LFE", "BL", "BR", "SL", "SR"]     # WASAPI 7.1 order
AZIMUTH = {"FL": 30, "FR": -30, "C": 0, "SL": 100, "SR": -100, "BL": 145, "BR": -145}
INPUT_NAME = "8 Channel Spatial"

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(getattr(sys, "_MEIPASS", HERE), "data", "ku100_circ360.npz")


# ---------------------------------------------------------------- the filters

def load_hrirs():
    """ir[az, ear, n]: az 0..359 counter-clockwise from the front, ear 0 = left."""
    return np.load(DATA)["ir"].astype(np.float64)


def _min_phase(mag, n_out):
    """Minimum-phase FIR with magnitude `mag` (rfft bins), via the cepstrum."""
    n = 2 * (len(mag) - 1)
    cep = np.fft.irfft(np.log(np.maximum(mag, 1e-6)), n)
    fold = np.zeros(n)
    fold[0] = cep[0]
    fold[1:n // 2] = 2 * cep[1:n // 2]
    fold[n // 2] = cep[n // 2]
    h = np.fft.irfft(np.exp(np.fft.rfft(fold)), n)[:n_out]
    h[-32:] *= np.hanning(64)[32:]
    return h


def diffuse_field_eq(ir, n=1024):
    """Flatten what every direction has in common.

    A dummy head's HRIRs all carry its ear's resonances; heard on headphones
    on top of your own ears, that is coloration, not direction. Dividing by
    the average over all 360 directions keeps only what changes with
    direction. Smoothed to 1/2 octave and limited to -12..+6 dB, so no narrow
    boost of the measurement's own peaks makes it sharp.
    """
    H = np.fft.rfft(ir, n, axis=-1)
    avg = np.sqrt((np.abs(H) ** 2).mean(axis=(0, 1)))
    f = np.fft.rfftfreq(n, 1 / RATE)
    sm = np.empty_like(avg)
    for i, fc in enumerate(f):
        lo, hi = fc * 2 ** (-1 / 4), fc * 2 ** (1 / 4)
        m = (f >= lo) & (f <= hi)
        sm[i] = math.sqrt((avg[m] ** 2).mean()) if m.any() else avg[i]
    band = (f > 500) & (f < 2000)
    inv = sm[band].mean() / sm
    inv = np.clip(inv, 10 ** (-12 / 20), 10 ** (6 / 20))
    inv[f < 60] = inv[np.argmax(f >= 60)]                  # no boost of the measurement's own roll-offs
    inv[f > 16000] = inv[np.argmax(f >= 16000)]
    eq = _min_phase(inv, 256)
    return np.stack([[np.convolve(ir[a, e], eq) for e in range(2)] for a in range(ir.shape[0])])


def _one_pole_lp(fc, n=64):
    a = math.exp(-2 * math.pi * fc / RATE)
    return (1 - a) * a ** np.arange(n)


def _hrir_at(h, az):
    return h[int(round(az)) % 360]


ROOM_HP = 150.0
EQ_TAPS = 256
LEVEL = 10 ** (-3 / 20)


def _highpass(x, fc):
    """2nd-order Butterworth high-pass along the last axis (bilinear biquad)."""
    w = math.tan(math.pi * fc / RATE)
    k = 1 / (1 + math.sqrt(2) * w + w * w)
    b0, b1, b2 = k, -2 * k, k
    a1, a2 = 2 * (w * w - 1) * k, (1 - math.sqrt(2) * w + w * w) * k
    flat = x.reshape(-1, x.shape[-1])
    y = np.zeros_like(flat)
    x1 = x2 = y1 = y2 = np.zeros(flat.shape[0])
    for i in range(flat.shape[1]):
        x0 = flat[:, i]
        y0 = b0 * x0 + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        y[:, i] = y0
        x2, x1, y2, y1 = x1, x0, y1, y0
    return y.reshape(x.shape)


def _timbre(out):
    """Give the front pair the tone of plain headphones.

    A speaker heard through a head is not flat: what reaches the near ear from
    30 degrees has less 300-800 Hz body and a 6-12 kHz dip compared with the
    same music played straight into the headphones. One minimum-phase EQ on
    every channel makes the near ear of the front speaker flat (1/2 octave,
    +-6 dB), so a panned sound has the tone it has without surround; the
    other directions keep their differences from it.
    """
    n = out.shape[-1]
    f = np.fft.rfftfreq(n, 1 / RATE)
    sm = _smooth(np.abs(np.fft.rfft(out[0, 0], n)) ** 2, f)
    band = (f > 200) & (f < 4000)
    inv = np.sqrt(sm[band].mean() / np.maximum(sm, 1e-12))
    inv = np.clip(inv, 10 ** (-6 / 20), 10 ** (6 / 20))
    inv[f < 30] = inv[np.argmax(f >= 30)]
    inv[f > 16000] = inv[np.argmax(f >= 16000)]
    eq = _min_phase(inv, EQ_TAPS)
    res = np.zeros_like(out)
    for c in range(out.shape[0]):
        for e in range(2):
            res[c, e] = np.convolve(out[c, e], eq)[:n]
    # the centre speaker on its own: it carries what CentreSplit takes out of
    # FL/FR, so a centred voice must come out as flat as a panned one
    ci = CHANNELS.index("C")
    P = _smooth((np.abs(np.fft.rfft(res[ci], n, axis=-1)) ** 2).mean(axis=0), f)
    inv = np.sqrt(P[band].mean() / np.maximum(P, 1e-12))
    inv = np.clip(inv, 10 ** (-6 / 20), 10 ** (6 / 20))
    inv[f < 30] = inv[np.argmax(f >= 30)]
    inv[f > 16000] = inv[np.argmax(f >= 16000)]
    eq = _min_phase(inv, EQ_TAPS)
    for e in range(2):
        res[ci, e] = np.convolve(res[ci, e], eq)[:n]
    return res


def _smooth(P, f, octave=0.5):
    """Power spectrum averaged over `octave`-wide bands: the broad tone,
    without the narrow peaks and notches of one head's ears."""
    c = np.concatenate([[0.0], np.cumsum(P)])
    lo = np.searchsorted(f, f * 2 ** (-octave / 2))
    hi = np.searchsorted(f, f * 2 ** (octave / 2), side="right")
    hi = np.maximum(hi, lo + 1)
    return (c[hi] - c[lo]) / (hi - lo)


def build(space=1.0, reverb=0.5, hrir=None, pure=False):
    """(8, 2, N) impulse responses: input channel -> left/right ear.

    pure: FL/FR straight to their ear and C to both at -3 dB, untouched; only
    the sides and backs through their HRTF, and no room at all: walls heard
    outside the head around a dry sound inside it don't fuse with it.

    space 0..2: the wall reflections - what puts the sound outside your head
    and smooths the comb filter two dry speakers make on a centred voice. Up
    to 1 they fade in; past 1 the room grows and the walls get livelier.
    reverb 0..1: only the diffuse tail after them (0.5 = 0.25 s RT60).
    """
    h = diffuse_field_eq(load_hrirs()) if hrir is None else hrir
    if pure:
        space = reverb = 0.0
    space = float(np.clip(space, 0, 2))
    reverb = float(np.clip(reverb, 0, 1))
    big = max(0.0, space - 1)
    mix = min(space, 1.0)
    order = 4 if big >= 0.5 else 3
    rt60 = 0.15 + 0.2 * reverb
    reach = int(0.06 * (1 + 1.2 * big) * RATE) if space > 0 else 0
    tail = int(rt60 * 0.9 * RATE) if reverb > 0 else 0
    n = h.shape[-1] + max(reach, tail) + EQ_TAPS
    n = -(-n // BLOCK) * BLOCK
    out = np.zeros((8, 2, n))
    refl = np.zeros((8, 2, n))
    tailbuf = np.zeros((8, 2, n))

    W, D, Hh = 5.6 * (1 + 0.4 * big), 4.6 * (1 + 0.4 * big), 2.7 * (1 + 0.2 * big)   # left is -x, front is +y
    lis = np.array([W / 2, D * 0.54, 1.2])
    r0, c, beta = 2.0 + 0.6 * big, 343.0, 0.78 + 0.1 * big     # at 1: 2 m away, walls absorb ~40 %
    lps = [None] + [_one_pole_lp(9000 / math.sqrt(k)) for k in range(1, 7)]   # walls take some treble per bounce

    def images(s, size, order):
        for m in range(-order, order + 1):
            yield 2 * m * size + s, abs(2 * m)
            yield 2 * m * size - s, abs(2 * m - 1)

    rng = np.random.default_rng(1)
    f = np.fft.rfftfreq(n, 1 / RATE)
    band = (f > 200) & (f < 4000)
    d0 = int(np.argmax(np.abs(_hrir_at(h, 30)[0])))      # pure: the dry channels line up with the HRIR onsets
    for ci, name in enumerate(CHANNELS):
        if name == "LFE":
            continue
        a = math.radians(AZIMUTH[name])
        spk = lis + r0 * np.array([-math.sin(a), math.cos(a), 0.0])
        direct = _hrir_at(h, AZIMUTH[name])
        sc = 1.0
        if pure:
            # level every path of this speaker so its near ear gets what a dry channel gives
            near = (np.abs(np.fft.rfft(direct, n, axis=-1)[:, band]) ** 2).mean(axis=-1).max()
            sc = 1 / math.sqrt(near) * (10 ** (-3 / 20) if name == "C" else 1)
            direct = sc * direct
        if pure and name in ("FL", "FR", "C"):
            if name == "C":
                out[ci, :, d0] = 10 ** (-3 / 20)
            else:
                out[ci, CHANNELS.index(name), d0] = 1.0
        else:
            out[ci, :, :direct.shape[-1]] += direct
        for x, rx in images(spk[0], W, order) if space > 0 else ():
            for y, ry in images(spk[1], D, order):
                for z, rz in images(spk[2], Hh, order):
                    k = rx + ry + rz
                    if k == 0 or k > order:
                        continue
                    v = np.array([x, y, z]) - lis
                    d = float(np.linalg.norm(v))
                    az = math.degrees(math.atan2(-v[0], v[1]))
                    g = mix * beta ** k * r0 / d
                    t = int(round((d - r0) / c * RATE))
                    ir = np.stack([np.convolve(_hrir_at(h, az)[e], lps[k]) for e in range(2)])
                    end = min(n, t + ir.shape[-1])
                    if end > t:
                        refl[ci, :, t:end] += sc * g * ir[:, :end - t]
        if reverb <= 0:
            continue
        # diffuse tail: two independent decays (left and right), one pair per speaker
        t0 = int(0.02 * RATE)
        tt = np.arange(n - t0) / RATE
        env = np.exp(-6.91 * tt / rt60) * np.minimum(1, tt / 0.01)
        spec_f = np.fft.rfftfreq(n - t0, 1 / RATE)
        shape = 1 / np.sqrt(1 + (spec_f / 6000) ** 2) * (spec_f ** 2 / (spec_f ** 2 + ROOM_HP ** 2))
        e_direct = (direct ** 2).sum() / 2
        for e in range(2):
            noise = np.fft.irfft(np.fft.rfft(rng.standard_normal(n - t0)) * shape, n - t0) * env
            noise *= math.sqrt(e_direct * 0.7 * reverb / (noise ** 2).sum())
            tailbuf[ci, e, t0:] += noise

    # walls only above 150 Hz: in the bass the image sources pile up into room
    # modes (+-5 dB swings at 40-80 Hz), and a treated room doesn't have them
    out += _highpass(refl, ROOM_HP) + tailbuf
    lfe = CHANNELS.index("LFE")
    taps = 255
    t = np.arange(taps) - taps // 2
    lp = np.sinc(2 * 120 / RATE * t) * 2 * 120 / RATE * np.hanning(taps)
    if pure:
        lp = lp[taps // 2 - d0:][:n]
        out[lfe, :, :len(lp)] = lp * 10 ** (-3 / 20)
        return out.astype(np.float32)
    out = _timbre(out)

    # loudness: a centred stereo source (FL + FR) at -3 dB per ear: close to the
    # level without surround and enough headroom that the limiter rarely acts
    pair = np.fft.rfft(out[0, 0] + out[1, 0])
    gain = LEVEL / np.sqrt((np.abs(pair[band]) ** 2).mean())
    out *= gain
    # LFE: low-passed into both ears, no direction (there is none below 120 Hz)
    lp = lp[taps // 2 - 20:]                       # centre at 20 samples, near the HRIR onsets
    out[lfe, :, :len(lp)] = lp * LEVEL * 10 ** (-3 / 20)
    return out.astype(np.float32)


def build_pure(hrir=None):
    """Stereo as it is, plus directions for the channels stereo doesn't have:
    FL/FR bit for bit as without surround, C and LFE as the usual downmix,
    sides and backs through their HRTF. Nothing else."""
    return build(0.0, 0.0, hrir, pure=True)


def centre_gain(irs):
    """Level for the centre speaker that makes a centred voice as loud through
    it as through the front pair (200-4000 Hz, left ear)."""
    n = irs.shape[-1]
    f = np.fft.rfftfreq(n, 1 / RATE)
    band = (f > 200) & (f < 4000)
    pair = np.abs(np.fft.rfft(irs[0, 0] + irs[1, 0])[band]) ** 2
    c = np.abs(np.fft.rfft(irs[CHANNELS.index("C"), 0])[band]) ** 2
    return float(np.sqrt(pair.mean() / c.mean()))


class CentreSplit:
    """Moves what sits in the middle of FL/FR onto the centre speaker.

    Two speakers playing the same signal reach each ear twice, 0.25 ms apart,
    and that cancels around 1.8 kHz: a centred voice or kick comes out hollow
    and phasey (-8 dB there). Real speakers have it too; in a room the
    reflections fill it in. Here, per frequency and 5 ms at a time, the part of FL/FR that is
    the same in both (coherent and about equally loud) goes to C at 0
    degrees, which has no comb. Panned sounds stay on their speakers: split
    between C and FL they would comb at 4 kHz instead. FL = FL' + C
    and FR = FR' + C exactly, so nothing is lost or added.
    """

    def __init__(self, gain, block=BLOCK):
        self.B, self.N = block, 2 * block
        self.win = np.sqrt(np.hanning(self.N + 1)[:-1]).astype(np.float32)   # sqrt-Hann, 50 % overlap: WOLA
        k = self.N // 2 + 1
        self.pll = np.full(k, 1e-9, np.float32)
        self.prr = np.full(k, 1e-9, np.float32)
        self.plr = np.zeros(k, np.complex64)
        self.inp = np.zeros((self.N, 2), np.float32)
        self.ola = np.zeros((self.N, 3), np.float32)
        self.delay = np.zeros((block, 8), np.float32)      # the other channels wait one block too
        self.gain = gain

    def process(self, x):
        B = self.B
        self.inp[:B] = self.inp[B:]
        self.inp[B:] = x[:, :2]
        X = np.fft.rfft(self.inp * self.win[:, None], axis=0)
        L, R = X[:, 0], X[:, 1]
        a = 0.7
        self.pll = a * self.pll + (1 - a) * (np.abs(L) ** 2)
        self.prr = a * self.prr + (1 - a) * (np.abs(R) ** 2)
        self.plr = a * self.plr + (1 - a) * (L * np.conj(R))
        tot = self.pll + self.prr
        coh = 2 * np.abs(self.plr) / tot                   # 1 = the same signal in both
        pan = (self.pll - self.prr) / tot                  # 0 = equally loud
        w = np.clip(coh, 0, 1) * np.exp(-(pan / 0.3) ** 2)
        w = np.convolve(w, np.ones(3) / 3, mode="same")    # a little smoothing across bins
        C = w * (L + R) / 2
        Y = np.stack([L - C, R - C, C], axis=1)
        y = np.fft.irfft(Y, self.N, axis=0) * self.win[:, None]
        self.ola[:B] = self.ola[B:]
        self.ola[B:] = 0
        self.ola += y
        out = self.delay.copy()
        self.delay = x.copy()
        out[:, 0], out[:, 1] = self.ola[:B, 0], self.ola[:B, 1]
        out[:, 2] += self.gain * self.ola[:B, 2]
        return out


class Convolver:
    """Uniform partitioned convolution (overlap-save), 8 in -> 2 out, BLOCK at a time."""

    def __init__(self, irs, block=BLOCK):
        c, e, n = irs.shape
        self.B = block
        self.P = -(-n // block)
        h = np.zeros((c, e, self.P * block), np.float32)
        h[..., :n] = irs
        h = h.reshape(c, e, self.P, block).transpose(2, 0, 1, 3)          # (P, C, E, B)
        self.H = np.fft.rfft(h, 2 * block, axis=-1).astype(np.complex64).reshape(self.P * c, e, block + 1)
        self.fdl = np.zeros((2 * self.P, c, block + 1), np.complex64)     # doubled: a slice is always contiguous
        self.pos = self.P
        self.prev = np.zeros((c, block), np.float32)

    def process(self, x):
        """x: (B, 8) float32 -> (B, 2)."""
        x = x.T
        X = np.fft.rfft(np.concatenate([self.prev, x], axis=1), axis=1).astype(np.complex64)
        self.prev = x.copy()
        self.pos -= 1
        if self.pos < 0:
            self.fdl[self.P:] = self.fdl[:self.P]
            self.pos = self.P - 1
        self.fdl[self.pos] = X
        self.fdl[self.pos + self.P] = X
        F = self.fdl[self.pos:self.pos + self.P].reshape(-1, 1, self.B + 1)
        Y = (F * self.H).sum(axis=0)
        return np.fft.irfft(Y, 2 * self.B, axis=1)[:, self.B:].T.astype(np.float32)


# ---------------------------------------------------------------- real time

class _Resampler:
    """Streaming cubic (Catmull-Rom) resampler for the small clock difference
    between the virtual 7.1 device and the headphones."""

    def __init__(self):
        self.buf = np.zeros((3, 2), np.float32)
        self.t = 1.0

    def feed(self, x):
        self.buf = np.concatenate([self.buf, x])

    def available(self, ratio):
        return int((len(self.buf) - 3 - self.t) / ratio)

    def take(self, n, ratio):
        pos = self.t + ratio * np.arange(n)
        i = pos.astype(int)
        u = (pos - i)[:, None]
        p0, p1, p2, p3 = self.buf[i - 1], self.buf[i], self.buf[i + 1], self.buf[i + 2]
        y = p1 + 0.5 * u * (p2 - p0 + u * (2 * p0 - 5 * p1 + 4 * p2 - p3 + u * (3 * (p1 - p2) + p3 - p0)))
        self.t += ratio * n
        drop = int(self.t) - 1
        self.buf = self.buf[drop:]
        self.t -= drop
        return y.astype(np.float32)


def _norm(name):
    import re
    return re.sub(r"\(\d+- ", "(", name.replace(" [Loopback]", "")).strip().lower()


def make(cfg):
    """(convolver, centre split or None) for a settings dict."""
    if cfg.get("pure"):
        return Convolver(build_pure()), None
    irs = build(cfg.get("room", 1.0), cfg.get("reverb", 0.5))
    return Convolver(irs), CentreSplit(centre_gain(irs))


def _run(conn, status, cfg, out_name):
    """Child process: capture 7.1, convolve, play to the headphones."""
    import pyaudiowpatch as pa
    status[0] = 0
    try:
        conv, split = make(cfg)
        p = pa.PyAudio()
        wasapi = p.get_host_api_info_by_type(pa.paWASAPI)["index"]
        devs = [p.get_device_info_by_index(i) for i in range(p.get_device_count())]
        src = next((d for d in devs if d["hostApi"] == wasapi and INPUT_NAME in d["name"]
                    and d["maxOutputChannels"] >= 8 and not d.get("isLoopbackDevice")), None)
        loop = next((d for d in p.get_loopback_device_info_generator() if INPUT_NAME in d["name"]), None)
        dst = next((d for d in devs if d["hostApi"] == wasapi and d["maxOutputChannels"] >= 2
                    and not d.get("isLoopbackDevice") and _norm(d["name"]) == _norm(out_name)), None)
        if not (src and loop):
            raise RuntimeError(f"no 7.1 device named '{INPUT_NAME}' (is NGENUITY installed?)")
        if not dst:
            raise RuntimeError(f"output '{out_name}' not found")

        stop = threading.Event()
        ring = deque()
        lock = threading.Lock()
        fill = [0]
        levels = np.full(8, -100.0)
        busy = [0.0]

        # The loopback only delivers while something plays into the device;
        # a silent stream of our own keeps it (and the clock) going.
        keep = p.open(format=pa.paFloat32, channels=8, rate=RATE, output=True,
                      output_device_index=src["index"], frames_per_buffer=480)
        cap = p.open(format=pa.paFloat32, channels=8, rate=RATE, input=True,
                     input_device_index=loop["index"], frames_per_buffer=BLOCK)
        out = p.open(format=pa.paFloat32, channels=2, rate=RATE, output=True,
                     output_device_index=dst["index"], frames_per_buffer=BLOCK)

        def keepalive():
            z = np.zeros((480, 8), np.float32).tobytes()
            while not stop.is_set():
                keep.write(z)

        def capture():
            nonlocal conv, split
            while not stop.is_set():
                x = np.frombuffer(cap.read(BLOCK, exception_on_overflow=False), np.float32).reshape(-1, 8)
                t = time.perf_counter()
                if conn.poll():
                    msg = conn.recv()
                    if msg[0] == "cfg":
                        conv, split = make(msg[1])
                    elif msg[0] == "stop":
                        stop.set()
                y = conv.process(split.process(x) if split else x)
                # no limiter riding the volume (audible): only a soft knee on
                # the samples above 0.97, so a rare over doesn't crackle
                y = np.where(np.abs(y) > 0.97, np.sign(y) * (0.97 + 0.03 * np.tanh((np.abs(y) - 0.97) / 0.03)), y)
                rms = np.sqrt((x ** 2).mean(axis=0)) + 1e-9
                levels[:] = np.maximum(20 * np.log10(rms), levels - 0.3)        # falls 60 dB/s
                busy[0] = 0.95 * busy[0] + 0.05 * (time.perf_counter() - t) / (BLOCK / RATE)
                with lock:
                    ring.append(y)
                    fill[0] += len(y)

        threads = [threading.Thread(target=keepalive, daemon=True), threading.Thread(target=capture, daemon=True)]
        for t in threads:
            t.start()

        rs = _Resampler()
        target = 3 * BLOCK
        ratio = 1.0
        primed = False
        under = 0
        silence = np.zeros((BLOCK, 2), np.float32)
        status[0] = 1
        while not stop.is_set():
            with lock:
                while ring:
                    rs.feed(ring.popleft())
                fill[0] = 0
            have = len(rs.buf) - 3
            if not primed:
                if have >= target:
                    primed = True
                else:
                    out.write(silence.tobytes())
                    continue
            # keep about `target` samples queued: drift is corrected by resampling, not by skipping
            err = (have - target) / target
            ratio = 0.999 * ratio + 0.001 * (1 + float(np.clip(err, -1, 1)) * 0.002)
            if rs.available(ratio) < BLOCK:
                under += 1
                primed = False
                out.write(silence.tobytes())
                continue
            out.write(rs.take(BLOCK, ratio).tobytes())
            status[1] = have / RATE * 1000 + 2 * BLOCK / RATE * 1000          # queued + in/out blocks
            status[2] = busy[0] * 100
            status[3:11] = levels
            status[11] = under
            status[12] = (ratio - 1) * 1e6
        for s in (cap, out, keep):
            s.close()
        p.terminate()
    except Exception as e:
        status[0] = -1
        try:
            conn.send(("error", str(e)))
        except Exception:
            pass
    status[0] = 0 if status[0] != -1 else -1


class Surround:
    """Runs _run in a child process; the window talks to it through this."""

    def __init__(self):
        self.proc = None
        self.conn = None
        self.status = mp.Array("d", 16, lock=False)
        self.error = ""
        self.output = ""

    def start(self, cfg, out_name):
        self.stop()
        self.error = ""
        self.output = out_name
        self.conn, child = mp.Pipe()
        self.proc = mp.Process(target=_run, args=(child, self.status, dict(cfg), out_name), daemon=True)
        self.proc.start()

    def set_cfg(self, cfg):
        if self.running():
            self.conn.send(("cfg", dict(cfg)))

    def running(self):
        return bool(self.proc and self.proc.is_alive())

    def stop(self):
        if self.proc:
            try:
                self.conn.send(("stop",))
            except Exception:
                pass
            self.proc.join(1.5)
            if self.proc.is_alive():
                self.proc.terminate()
        self.proc = None
        self.status[0] = 0

    def snapshot(self):
        if self.conn:
            try:
                while self.conn.poll():
                    msg = self.conn.recv()
                    if msg[0] == "error":
                        self.error = msg[1]
            except Exception:
                pass
        s = self.status
        return {"running": self.running() and s[0] == 1, "error": self.error, "output": self.output,
                "latency_ms": round(s[1], 1), "cpu": round(s[2], 1),
                "levels": {c: round(s[3 + i], 1) for i, c in enumerate(CHANNELS)},
                "underruns": int(s[11]), "drift_ppm": round(s[12])}


# ---------------------------------------------------------------- Windows default output

def outputs():
    """{id: name} of the active outputs."""
    from pycaw.pycaw import AudioUtilities
    from pycaw.constants import AudioDeviceState
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return {d.id: d.FriendlyName for d in AudioUtilities.GetAllDevices()
                if d.state == AudioDeviceState.Active and d.id.startswith("{0.0.0.")}


def default_output():
    from pycaw.pycaw import AudioUtilities
    d = AudioUtilities.GetSpeakers()
    return getattr(d, "id", None) or d.GetId(), d.FriendlyName


def set_default_output(dev_id):
    """Default for games and media; the communications default (calls) is left alone."""
    from pycaw.constants import ERole
    from pycaw.pycaw import AudioUtilities
    AudioUtilities.SetDefaultDevice(dev_id, [ERole.eConsole, ERole.eMultimedia])


def surround_device():
    return next(((i, n) for i, n in outputs().items() if INPUT_NAME in n), (None, None))


def mute_forwarder(out_id, mute):
    """Mute or unmute the virtual device's own stream to the headphones.

    The software behind the 7.1 device can play it to the headphones as well;
    with surround on that would be a second copy next to ours. Only that
    process's session on that device is touched. Returns True if one was found.
    """
    import comtypes
    import psutil
    from pycaw.pycaw import AudioUtilities
    from pycaw.api.audiopolicy import IAudioSessionManager2, IAudioSessionControl2
    from pycaw.api.audioclient import ISimpleAudioVolume
    dev = AudioUtilities.GetDeviceEnumerator().GetDevice(out_id)
    mgr = dev.Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(IAudioSessionManager2)
    se = mgr.GetSessionEnumerator()
    found = False
    for j in range(se.GetCount()):
        s = se.GetSession(j).QueryInterface(IAudioSessionControl2)
        try:
            name = psutil.Process(s.GetProcessId()).name().lower()
        except Exception:
            continue
        if name.startswith("ngenuity") and "audio-engine" in name:
            v = s.QueryInterface(ISimpleAudioVolume)
            if bool(v.GetMute()) != mute:
                v.SetMute(mute, None)
            found = True
    return found
