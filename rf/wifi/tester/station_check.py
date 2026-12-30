#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""station_check.py -- the tester's radio (wifi_station.cpp) by itself, against ../wifi_phy.py."""
import ctypes
import math
import os
import sys
import zlib

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import wifi_phy as phy          # noqa: E402

lib = ctypes.CDLL(os.path.join(HERE, "libwifi_station.so"))
RATES = (6, 9, 12, 18, 24, 36, 48, 54)


def ptr(a):
    return a.ctypes.data_as(ctypes.c_void_p)


def frame(rng, octets):
    b = rng.integers(0, 256, octets - 4, np.uint8).tobytes()
    return b + zlib.crc32(b).to_bytes(4, "little")


def modulate(psdu, rate, scr0):
    out = np.zeros(320 + 80 * (1 + phy.data_symbol_count(rate, len(psdu))), np.complex64)
    lib.wt_modulate(psdu, len(psdu), rate, scr0, ptr(out))
    return out


def demodulate(x, most=2000):
    x = np.ascontiguousarray(x, np.complex64)
    rows, psdus = np.zeros((most, 8)), np.zeros((most, 4096), np.uint8)
    n = lib.wt_demodulate(ptr(x), ctypes.c_int64(len(x)), ptr(rows), most, ptr(psdus))
    return [(r, bytes(p[:int(r[7])])) for r, p in zip(rows[:n], psdus)]


def main():
    failed = 0

    def say(ok, what, detail=""):
        nonlocal failed
        failed += not ok
        print("  %s %-62s %s" % ("ok  " if ok else "FAIL", what, detail))
        sys.stdout.flush()

    rng = np.random.default_rng(5)

    def noise(n):
        return (rng.normal(size=n) + 1j * rng.normal(size=n)) / math.sqrt(2)

    good, worst = 0, 0.0
    for rate in RATES:
        for octets in (14, 100, 777):
            psdu = frame(rng, octets)
            x = modulate(psdu, rate, int(rng.integers(0, 127)))
            worst = max(worst, abs(np.mean(np.abs(x) ** 2) - 1))
            r = phy.decode(np.concatenate((np.zeros(60), x, np.zeros(100))))
            good += r.ok and r.psdu == psdu and r.rate == rate and r.evm_db < -45
    say(good == 24 and worst < 0.12, "its frames, as the reference receiver takes them", "%d of 24, mean power within %.2f" % (good, worst))

    # off by up to 40 ppm at 5.5 GHz, 30 dB up: timing, offset, contents
    ok = n = 0
    dt, df = [], []
    for rate in RATES:
        for cfo in (-220e3, -90e3, 0.0, 1e3, 220e3):
            for octets in (14, 333, 1500):
                psdu, lead = frame(rng, octets), int(rng.integers(100, 400))
                y = np.concatenate((np.zeros(lead), modulate(psdu, rate, 3) * 10 ** 1.5, np.zeros(200)))
                y = y * np.exp(2j * np.pi * cfo / 20e6 * np.arange(len(y))) + noise(len(y))
                got = demodulate(y)
                n += 1
                if len(got) == 1 and got[0][1] == psdu and got[0][0][3]:
                    ok += 1
                    dt.append(got[0][0][0] - lead)
                    df.append(got[0][0][4] - cfo)
    say(ok == n and not np.any(dt), "40 ppm of carrier error, 30 dB: found to the sample, decoded",
        "%d of %d, carrier within %.1f kHz" % (ok, n, max(map(abs, df), default=0) / 1e3))

    print("        frames lost of 200 (500 octets, one path); the reference decoder on the first 25 of them")
    here = there = 0
    for rate, snrs in ((6, (3, 5)), (24, (10, 12)), (54, (20, 22))):
        for snr in snrs:
            lost = ref = first = 0
            for t in range(200):
                psdu = frame(rng, 500)
                y = np.concatenate((np.zeros(150), modulate(psdu, rate, t % 127) * 10 ** (snr / 20), np.zeros(150)))
                y = y * np.exp(2j * np.pi * (rng.uniform(-60e3, 60e3) / 20e6 * np.arange(len(y)) + rng.uniform())) + noise(len(y))
                miss = not any(p == psdu for _, p in demodulate(y))
                lost += miss
                if t < 25:
                    first += miss
                    r = phy.decode(y)
                    ref += not (r.ok and r.psdu == psdu)
            print("        %2d Mb/s at %2d dB: %3d  (first 25: %d, reference %d)" % (rate, snr, lost, first, ref))
            here, there = here + first, there + ref
    say(10 < there < 140 and here <= there + 6, "loses no more than the reference decoder", "%d and %d of 150" % (here, there))
    got = demodulate(noise(4000000))
    say(not got, "0.2 s of noise alone: no frame", "%d" % len(got))
    parts, want = [np.zeros(200)], []
    for i in range(100):
        psdu = frame(rng, int(rng.integers(14, 300)))
        want.append(psdu)
        parts += [modulate(psdu, RATES[i % 8], i) * 10 ** (rng.uniform(26, 60) / 20), np.zeros(320)]
    y = np.concatenate(parts)
    got = [p for _, p in demodulate(y + noise(len(y)))]
    say(got == want, "100 frames 16 us apart, levels up to 34 dB apart", "%d in order" % sum(a == b for a, b in zip(got, want)))
    print("%d check(s) failed" % failed if failed else "all checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
