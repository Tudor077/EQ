# HRTF set

`mit_kemar.npz`: head-related impulse responses of a KEMAR dummy head
(normal pinna), measured at the MIT Media Lab - 710 directions, elevation
-40 to +90 degrees, 512 taps at 44.1 kHz, both ears. Stored as int16 with a
scale factor (98 dB below full scale, far under the measurement's own noise).

> Gardner, W. G. & Martin, K. D. (1994). *HRTF Measurements of a KEMAR
> Dummy-Head Microphone.* MIT Media Lab Perceptual Computing Technical
> Report #280.

The MIT data may be used freely provided the source is credited, as above.
This copy was taken from the `slab` Python package (MIT licence), which
ships the same measurements; nothing in it was altered beyond the int16
storage. Every correction (diffuse-field EQ, bass extension, minimum phase
+ ITD) happens at run time in `surround.py`, so it can be read and changed.

Arrays: `ir` (710, 512, 2: left ear, right ear), `scale`, `az` (degrees,
counter-clockwise, 0 = front, 90 = left), `el` (degrees), `rate`.
