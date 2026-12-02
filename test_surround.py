"""Checks of the surround maths that need no audio device (run in CI)."""
import numpy as np

import surround as s


def run(conv, x, split=None):
    return np.concatenate([conv.process(split.process(x[i:i + s.BLOCK]) if split else x[i:i + s.BLOCK])
                           for i in range(0, len(x), s.BLOCK)])


def test_convolver_matches_direct():
    irs = s.build(1.0, 0.5)
    x = np.random.default_rng(0).standard_normal((s.BLOCK * 40, 8)).astype(np.float32) * 0.1
    y = run(s.Convolver(irs), x)
    ref = sum(np.stack([np.convolve(x[:, c], irs[c, e])[:len(x)] for e in range(2)], 1) for c in range(8))
    assert np.abs(y - ref).max() < 1e-4


def test_pure_front_is_untouched():
    irs = s.build_pure()
    d = int(np.argmax(irs[0, 0]))
    x = np.random.default_rng(1).standard_normal((s.BLOCK * 20, 8)).astype(np.float32) * 0.1
    x[:, 2:] = 0
    y = run(s.Convolver(irs), x)
    assert np.abs(y[d:, 0] - x[:-d, 0]).max() < 1e-6
    assert np.abs(y[d:, 1] - x[:-d, 1]).max() < 1e-6


def test_centre_split_loses_nothing():
    split = s.CentreSplit(1.0)
    rng = np.random.default_rng(2)
    x = np.zeros((s.BLOCK * 40, 8), np.float32)
    v = rng.standard_normal(len(x))
    x[:, 0] = v + 0.3 * rng.standard_normal(len(x))
    x[:, 1] = v
    y = np.concatenate([split.process(x[i:i + s.BLOCK]) for i in range(0, len(x), s.BLOCK)])
    B = s.BLOCK
    # FL' + C = FL and FR' + C = FR, one block late (C here also carries the
    # original centre channel, which is silent)
    for ch in range(2):
        assert np.abs(y[2 * B:, ch] + y[2 * B:, 2] - x[B:-B, ch]).max() < 1e-4
    assert np.sqrt((y[2 * B:, 2] ** 2).mean()) > 0.5 * np.sqrt((v ** 2).mean())   # the shared part moved


def test_side_comes_from_its_side():
    irs = s.build(0.0, 0.0)
    sl = s.CHANNELS.index("SL")
    e = (irs[sl] ** 2).sum(axis=1)
    assert e[0] > 4 * e[1]                                   # SL: louder in the left ear


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
