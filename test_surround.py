"""Checks for the surround renderer that run anywhere (no Windows, no APO).

    python test_surround.py

1. Localisation cues of every virtual speaker, from the rendered IRs:
   interaural time and level difference point to the right side, grow
   towards 90 degrees, and front/back mirror images differ in the treble
   (the pinna cue that resolves the front-back confusion).
2. Bass is kept: the renderer is flat within 3.5 dB from 30 to 200 Hz.
3. The config block apo.py writes, run through a small interpreter of the
   APO commands it uses (Channel, Copy, Convolution with round-robin
   channel assignment, If/ElseIf/EndIf on sampleRate and
   inputChannelCount), gives exactly the renderer's output for stereo,
   5.1 and 7.1 input, and leaves unknown sample rates untouched.

verify_apo.py does the same check against the real APO engine on Windows.
"""

import os
import re
import sys
import tempfile
import types

import numpy as np

sys.modules.setdefault("winreg", types.ModuleType("winreg"))     # apo.py on Linux
import apo  # noqa: E402
import surround  # noqa: E402

FS = 48000
P = {"room": 0.5, "ambience": 0.5}
fails = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg)
    if not ok:
        fails.append(msg)


def cues(ir, fs):
    d = ir[:, :int(0.004 * fs)]                                  # direct sound only
    xc = np.correlate(d[0], d[1], "full")
    itd = -(np.argmax(xc) - (d.shape[1] - 1)) / fs * 1e3         # + = left ear first
    ild = 10 * np.log10((d[0] ** 2).sum() / (d[1] ** 2).sum())
    return itd, ild


def band_db(x, fs, lo, hi):
    X = np.abs(np.fft.rfft(x, 1 << 15)) ** 2
    f = np.fft.rfftfreq(1 << 15, 1 / fs)
    return 10 * np.log10(X[(f >= lo) & (f < hi)].mean())


# ---- 1. cues -------------------------------------------------------------------
sysm = surround.system(8, FS, {"room": 0.0})
for i, (name, az) in enumerate(surround.LAYOUTS[8]):
    if az is None:
        continue
    itd, ild = cues(sysm[i], FS)
    side = np.sign(az)
    check(az == 0 and abs(itd) < 0.03 and abs(ild) < 0.5 or
          side * itd > 0.15 and side * ild > 3,
          f"{name:3} at {az:+4d} deg: ITD {itd:+.2f} ms, ILD {ild:+.1f} dB")
itd30, _ = cues(sysm[0], FS)
itd100, _ = cues(sysm[6], FS)
check(itd100 > itd30 + 0.2, f"ITD grows towards the side ({itd30:.2f} -> {itd100:.2f} ms)")
h = surround.hrtf()
front = h.at(FS)[h.nearest(surround._unit(30, 0))][:, 0]
back = h.at(FS)[h.nearest(surround._unit(150, 0))][:, 0]
diff = abs(band_db(front, FS, 4000, 10000) - band_db(back, FS, 4000, 10000))
check(diff > 2, f"30 vs 150 deg (same cone of confusion) differ by {diff:.1f} dB at 4-10 kHz")

# ---- 2. bass -------------------------------------------------------------------
for room in (0.0, 0.5, 1.0):
    s2 = surround.system(2, FS, {"room": room, "ambience": 0.5})
    mono = s2[0, 0] + s2[1, 0]
    f = np.fft.rfftfreq(1 << 16, 1 / FS)
    m = np.sqrt(surround._smooth_oct(f, np.abs(np.fft.rfft(mono, 1 << 16)) ** 2, 1 / 3))
    lo = 20 * np.log10(m[(f > 30) & (f < 200)])
    check(lo.max() - lo.min() < 3.5, f"room {room}: 30-200 Hz within {lo.max() - lo.min():.1f} dB")

# ---- 3. the config, interpreted -------------------------------------------------
NAMES = {2: ["L", "R"], 6: ["L", "R", "C", "LFE", "SL", "SR"],
         8: ["L", "R", "C", "LFE", "RL", "RR", "SL", "SR"]}


def run_config(text, cfg_dir, x, fs):
    """x: (frames, ch) -> (frames, ch), per the commands we emit."""
    ch = x.shape[1]
    bufs = {str(i + 1): x[:, i].copy() for i in range(ch)}
    names = NAMES.get(ch, [])
    alias = {n: str(i + 1) for i, n in enumerate(names)}
    ident = lambda c: alias.get(c, c)                             # noqa: E731
    sel = [str(i + 1) for i in range(ch)]
    stack = []                                                    # [active, taken]
    active = lambda: all(a for a, _ in stack)                     # noqa: E731
    env = {"sampleRate": fs, "inputChannelCount": ch}

    def cond(expr):
        return bool(eval(expr, {}, env))

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        cmd, _, arg = line.partition(":")
        arg = arg.strip()
        if cmd == "If":
            stack.append([active() and cond(arg), False])
            stack[-1][1] = stack[-1][0]
            if not all(a for a, _ in stack[:-1]):
                stack[-1] = [False, True]
            continue
        if cmd == "ElseIf":
            top = stack[-1]
            parent = all(a for a, _ in stack[:-1])
            top[0] = parent and not top[1] and cond(arg)
            top[1] = top[1] or top[0]
            continue
        if cmd == "EndIf":
            stack.pop()
            continue
        if not active():
            continue
        if cmd == "Channel":
            sel = [str(i + 1) for i in range(ch)] if arg == "all" else [ident(c) for c in arg.split()]
        elif cmd == "Copy":
            new = {}
            for a in arg.split():
                tgt, src = a.split("=")
                acc = np.zeros(len(x))
                for term in src.split("+"):
                    if "*" in term:
                        k, c = term.split("*")
                        acc = acc + float(k) * bufs[ident(c)]
                    elif "." in term:
                        acc = acc + float(term)
                    else:
                        acc = acc + bufs[ident(term)]
                new[ident(tgt)] = acc
            bufs.update(new)
        elif cmd == "Convolution":
            ir, r = surround.read_wav(os.path.join(cfg_dir, arg.replace("\\", os.sep)))
            assert r == fs, "IR sample rate must match"
            for j, c in enumerate(sel):                           # round robin
                bufs[c] = np.convolve(bufs[c], ir[:, j % ir.shape[1]])[:len(x)]
        elif cmd in ("Preamp",):
            g = 10 ** (float(arg.split()[0]) / 20)
            for c in [str(i + 1) for i in range(ch)]:
                bufs[c] = bufs[c] * g
        else:
            raise ValueError("not modelled: " + line)
    assert not stack, "unbalanced If/EndIf"
    return np.stack([bufs[str(i + 1)] for i in range(ch)], -1)


cfg = tempfile.mkdtemp()
rates = (44100, 48000)
gains = {2: 1.0, 6: 0.9, 8: 0.8}
surround.ensure(cfg, P, rates)
text = apo.render({"enabled": True, "preamp": 0.0, "bands": [], "fx": {"surround": True},
                   "surround": {"params": P, "rates": rates, "gains": gains}})
rng = np.random.default_rng(7)
for ch in (2, 6, 8):
    for fs in rates:
        x = rng.standard_normal((fs // 4, ch)) * 0.1
        y = run_config(text, cfg, x, fs)
        s = surround.system(ch, fs, P)
        want = np.stack([sum(np.convolve(x[:, i], s[i, e])[:len(x)] for i in range(ch)) for e in (0, 1)], -1)
        want *= gains[ch]
        err = 20 * np.log10(np.abs(y[:, :2] - want).max() / np.abs(want).max())
        rest = np.abs(y[:, 2:]).max() if ch > 2 else 0.0
        check(err < -100 and rest == 0, f"{ch} ch @ {fs}: config = renderer ({err:.0f} dB), other channels silent")
x = rng.standard_normal((4000, 2))
y = run_config(text, cfg, x, 32000)
check(np.array_equal(x, y), "sample rate without IRs (32 kHz): sound passes untouched")

# files of other settings are cleaned up, the current ones stay
surround.ensure(cfg, {"room": 0.2, "ambience": 0.5}, rates)
surround.cleanup(cfg, P)
left = os.listdir(os.path.join(cfg, surround.SUBDIR))
check(len(left) == 6 and all(f.startswith(f"s-{surround.key(P)}") for f in left),
      f"cleanup keeps exactly the {len(left)} current files")

print("\n" + ("all passed" if not fails else f"{len(fails)} failed"))
sys.exit(1 if fails else 0)
