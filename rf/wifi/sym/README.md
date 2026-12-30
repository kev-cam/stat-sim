# Symbol-aligned Wi-Fi arena on a GPU

All stations keep one 4 us symbol clock, and everything between their antennas is linear.  While
every path is shorter than the 0.8 us guard interval (240 m), a path is exactly one complex gain on
each of the 64 lines, so what station i receives on line k in symbol s is

    Y[k][s][i] = sum over senders j of H[k][j][i] X[k][s][j]  +  noise

one matrix product a line, with no FFT and no coupling between lines.  H is worked out when the
stations or their surroundings change, not per event.  This is the arena for many reference
stations; a real modem that streams samples (../wiphy) stays in the sample arena (../README.md).

    make                    (or smak) builds libwifi_sym.so; CUDA=/opt/cuda-12.9, HOSTCXX=g++-14
    wifi_sym.py check       the checks; NB=<nvc build> adds the comparison with the VHDL arena
    wifi_sym.py bench       real-time factor, GPU against the CPU of the same machine

`wifi_sym.cu` is the library (C interface), `wifi_sym.py` its front end: `free_space` makes paths
(line of sight and one bounce off given walls), `Arena.channel` sets them, `Arena.run` takes a window of
lines and returns the lines heard, the power received per symbol and the error vector sums against the
sender each station wants; `frame_lines` and `receive_lines` connect it to `../wifi_phy.py`.

## Numbers

Path and carrier phases are formed in double or as 64-bit fractions of a turn; the lines are single
precision.  Against the same sum in double the worst line is -121 dB of the largest (300 stations, 3
paths a pair); against nvc's Wi-Fi arena, three frames at once, -141 dB.  The noise of a value depends only
on (seed, listener, symbol, line), so a run cut into windows gives the same noise.

## Chips at the stations

`chip.py` puts a radio chip at each station: data-port lines in, data-port lines out, with baseband
filters, converters, phase noise, residual error, carrier leakage, quadrature error, noise, compression and
gain control, by the event model of `../../ad9361/gpu/ad9361_kernels.h`.  Everything about a chip is in
`chips/<name>.json` (value, unit, where it is from); to match a part, change its file.

    chip.py check --program DIR --nvc-log FILE     DIR: a built ad9361_gpu; FILE: an2597_nvc.py's output
    chip.py curve                                  EVM against level, receiver and transmitter
    chip.py bench                                  real-time factor

What `check` holds the AD9361 to: each figure of its file measured on the model as on a bench (within
0.3 dB; EVM reads up to 0.9 dB better, because the residual error is white over 64 lines and EVM counts the
52 in use); the older GPU program with the same random numbers, event for event (every gain the same,
lines -89 dB apart); the AN-2597 link from 1 to 300 m in nvc (gain the same, mean EVM within 0.25 dB).

The file's figures are data sheet values, some from recollection (status `rec`: LO phase noise among
them), and the way intercept and noise follow the gain is the model's own assumption.  Nothing here has
been held against a measured chip.

A sender's carrier error is a phase ramp over the event and must come after the path and the
receiver's filter.  It is expanded as a short power series, one matrix product a term, so carriers may be
any fraction of a line apart (checked to 40 ppm at 5.5 GHz); the 1.7 kHz limit below is for `Arena` alone.

## What it assumes

- Linearity between the antennas; in `Arena` alone, of the radios too.  The received power comes back per symbol; `Window.over(limit)` marks where a front end
  would have left its linear range.  Compression, converters and
  gain control are in `RadioArena` (chip.py).
- Carriers corrected to within 1.7 kHz of each other (-40 dB of a line spilt into the others); only the
  common phase per symbol of what is left is modelled.  More is refused.
- One channel, 20 MHz, one polarisation, every frame on the common symbol clock.  Stations do not hear
  themselves.  Paths are fixed within a window.
- Every pair is computed, silent senders too.

## CUDA

Pascal cards (Quadro GP100) need CUDA 12.x: 13 dropped them.  With glibc 2.42 or later (Ubuntu 26.04)
CUDA 12.9's `include/crt/math_functions.h` clashes with the C library over rsqrt, sinpi and cospi; its
six `extern ... __device_builtin__` declarations of them (double and float) need `noexcept(true)`.
