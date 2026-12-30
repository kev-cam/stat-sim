#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
wifi_rt.py -- how close to real time: baseband software joined to a spectral RF model at the subcarriers.

    make                  builds libwifi_rt.so (g++, FFTW for the comparison)
    wifi_rt.py check      the C++ baseband against ../wifi_phy.py; the spectral RF against the sampled one
    wifi_rt.py live       two stations against the wall clock: is the acknowledgement ready in 16 us?
    wifi_rt.py bench      air time / wall time, stage by stage, spectral and sampled, one core and several
"""
import argparse
import ctypes
import math
import os
import sys
import zlib

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import wifi_phy as phy          # noqa: E402

K = 64
RATES = (6, 9, 12, 18, 24, 36, 48, 54)
USED = np.array(phy.USED_K) % K
lib = ctypes.CDLL(os.path.join(HERE, "libwifi_rt.so"))
D, I, U = ctypes.c_double, ctypes.c_int, ctypes.c_uint64

# the radio as numbers: thermal noise on a line at the chip's noise figure, and the EVM floor of the two radios
NF_DB, TX_EVM_DB, RX_EVM_DB = 3.0, -40.0, -42.0            # AD9361 data sheet, 2.4 GHz
LINE_NOISE = math.sqrt(1.380649e-23 * 290 * 312.5e3 * 10 ** (NF_DB / 10))
FLOOR = 10 ** (TX_EVM_DB / 10) + 10 ** (RX_EVM_DB / 10)


def ptr(a):
    return a.ctypes.data_as(ctypes.c_void_p)


def pack(x):
    return np.ascontiguousarray(np.stack((x.real, x.imag), axis=1), np.float32)


def transmit(psdu, rate, scr0):
    out = np.zeros((phy.data_symbol_count(rate, len(psdu)) + 3, 2, K), np.float32)
    n = lib.rt_transmit(psdu, I(len(psdu)), I(rate), I(scr0), ptr(out))
    assert n == len(out)
    return out[:, 0] + 1j * out[:, 1]


def receive(y):
    b, psdu, evm = pack(y), np.zeros(4096, np.uint8), ctypes.c_float()
    n = lib.rt_receive(ptr(b), I(len(b)), ptr(psdu), ctypes.byref(evm))
    return bytes(psdu[:n]), 10 * math.log10(max(evm.value, 1e-30))


def channel(x, seed, taps, gain, noise, floor, over_samples):
    b, h = pack(x), np.zeros((2, K), np.float32)
    out = np.zeros_like(b)
    lib.rt_channel(ptr(b), I(len(b)), U(seed), I(taps), D(gain), D(noise), D(floor), I(over_samples), ptr(out), ptr(h))
    return out[:, 0] + 1j * out[:, 1], h[0] + 1j * h[1]


def bench(rate, octets, frames, listeners=1, threads=1, over_samples=0, taps=8, gain=1e-6, noise=LINE_NOISE, floor=FLOOR, seed=1):
    r = np.zeros(10)
    lib.rt_bench(I(rate), I(octets), I(frames), I(listeners), I(threads), I(over_samples), I(taps), D(gain), D(noise), D(floor), U(seed), ptr(r))
    return dict(zip(("air", "wall", "tx", "rf", "rx", "lost", "evm", "longest", "decode", "reply"), r))


def live_receive(y):
    b, psdu, n = pack(y), np.zeros(4096, np.uint8), I()
    got = lib.rt_live_receive(ptr(b), I(len(b)), ptr(psdu), ctypes.byref(n))
    return got, bytes(psdu[:n.value])


def with_fcs(body):
    return body + zlib.crc32(body).to_bytes(4, "little")


def live(rate, octets, frames, cpus, taps=8, gain=1e-6, noise=LINE_NOISE, floor=FLOOR, seed=1):
    reply, late, work, acked = np.zeros(frames), np.zeros(frames), np.zeros(frames), np.zeros(frames, np.int32)
    lib.rt_live(I(rate), I(octets), I(frames), I(cpus[0]), I(cpus[1]), I(taps), D(gain), D(noise), D(floor), U(seed), ptr(reply), ptr(late), ptr(work), ptr(acked))
    return reply, late, work, acked


def pauses(cpu, seconds):
    gap = np.zeros(1000000)
    n = lib.rt_pauses(I(cpu), D(seconds), ptr(gap), I(len(gap)))
    return gap[:n]


def python_receive(y):
    """The reference receiver on lines: they become the samples it takes, its timing known."""
    body = np.fft.ifft(y, axis=1) * K
    cp = np.concatenate((body[:, -16:], body), axis=1)
    x = np.concatenate((np.zeros(160), body[0][-32:], body[0], body[1], cp[2:].reshape(-1), np.zeros(8)))
    return phy.decode(x / math.sqrt(np.mean(np.abs(body[0]) ** 2)), start=0, cfo_hz=0.0)


def check():
    failed = 0

    def say(ok, what, detail=""):
        nonlocal failed
        failed += not ok
        print("  %s %-64s %s" % ("ok  " if ok else "FAIL", what, detail))
        sys.stdout.flush()

    rng = np.random.default_rng(3)
    ones = "".join(str(b) for b in phy.scrambler("1111111", 254))
    worst = 0.0
    for rate in RATES:
        for octets in (1, 14, 137, 400):
            psdu, s0 = rng.integers(0, 256, octets, np.uint8).tobytes(), int(rng.integers(0, 127))
            # the register that makes the sequence from s0 on: its first seven bits, by the reference's own search
            state = next(s for s in (format(v, "07b") for v in range(1, 128))
                         if "".join(str(b) for b in phy.scrambler(s, 14)) == ones[s0:s0 + 14])
            want = np.array([phy.LTF_FREQ] * 2 + phy.encode(psdu, rate, state).symbols) * phy.SCALE
            worst = max(worst, np.abs(transmit(psdu, rate, s0) - want).max() / phy.SCALE)
    say(worst < 1e-6, "transmitter: every line of 32 frames, all rates, as wifi_phy.py's", "%.0e" % worst)
    good = 0
    for rate in RATES:
        psdu = rng.integers(0, 256, 300, np.uint8).tobytes()
        x = np.array([phy.LTF_FREQ] * 2 + phy.encode(psdu, rate).symbols) * phy.SCALE
        good += receive(x * (0.3 - 0.4j))[0] == psdu
    say(good == 8, "receiver: wifi_phy.py's frames at every rate", "%d of 8" % good)

    # the spectral RF is the sampled one: the same echoes, no noise
    x = transmit(rng.integers(0, 256, 500, np.uint8).tobytes(), 54, 5)
    a, h = channel(x, 7, 16, 1e-6, 0, 0, 0)
    b, _ = channel(x, 7, 16, 1e-6, 0, 0, 1)
    e = np.linalg.norm(a[1:] - b[1:]) / np.linalg.norm(a[1:])
    say(e < 1e-6, "16 echoes, no noise: one gain a line against IFFT, delay line, FFT", "%.0f dB" % (20 * math.log10(e)))
    # and with noise, its power on the lines
    z = np.zeros((20000, K), complex)
    p = [np.mean(np.abs(channel(z, 9, 1, 1e-6, 2.0, 0, s)[0]) ** 2) / 4 for s in (0, 1)]
    say(max(abs(v - 1) for v in p) < 5e-3, "noise on a line, spectral and sampled", "%.4f %.4f" % tuple(p))
    n = channel(z, 9, 1, 1e-6, 1.0, 0, 0)[0]
    k4 = np.mean(np.abs(n) ** 4)
    c = max(abs(np.mean(n[1:] * n[:-1].conj())), abs(np.mean(n[:, 1:] * n[:, :-1].conj())), abs(np.mean(n * n)))
    say(abs(k4 - 2) < 0.02 and c < 4.5 / math.sqrt(n.size), "it is Gaussian and white", "4th moment %.3f, largest correlation %.1e" % (k4, c))

    # frame loss where it starts, against the reference receiver and between the two RFs
    print("        frames lost of 60 (300 octets, 8 echoes), and with the reference receiver on the same lines")
    tot = np.zeros(3, int)
    for rate, snrs in ((6, (1, 3)), (18, (7, 10)), (36, (14, 17)), (54, (20, 23))):
        for snr in snrs:
            lost = [0, 0, 0]
            for t in range(60):
                psdu = rng.integers(0, 256, 300, np.uint8).tobytes()
                x = transmit(psdu, rate, t)
                nz = math.sqrt(1e-6 / 52 / 10 ** (snr / 10))
                ys, _ = channel(x, 1000 + t, 8, 1e-6, nz, 0, 0)
                yt, _ = channel(x, 1000 + t, 8, 1e-6, nz, 0, 1)
                lost[0] += receive(ys)[0] != psdu
                lost[1] += receive(yt)[0] != psdu
                if t < 30:
                    rx = python_receive(ys)
                    lost[2] += not (rx.ok and rx.psdu == psdu)
            tot += lost
            print("        %2d Mb/s at %2d dB:  spectral %2d  sampled %2d  | reference, first 30: %2d" % (rate, snr, *lost))
    a, b, c = tot
    say(100 < a < 400 and abs(a - b) < 4 * math.sqrt(a + b + 1) and abs(a / 2 - c) < 4 * math.sqrt(a / 2 + c + 1), "losses alike", "%d and %d of 480, reference %d of 240" % (a, b, c))
    # the 8-bit decoder against the 16-bit one, on the same frames
    say(lib.rt_spread() == 8, "the bound the 8-bit path metrics rest on", "distance %d" % lib.rt_spread())
    n8, n16, total = 0, 0, 0
    for rate, snr, octets in ((6, 5, 300), (12, 8, 60), (24, 14, 300), (36, 18, 1000), (54, 23, 1500)):    # one, two and four stretches
        for s in range(40):
            g, nz = 1e-6, math.sqrt(1e-6 / 52 / 10 ** (snr / 10))
            v = []
            for wide in (0, 1):
                lib.rt_wide(I(wide))
                v.append(int(bench(rate, octets, 25, gain=g, noise=nz, floor=0, seed=5000 + s)["lost"]))
            n8, n16, total = n8 + v[0], n16 + v[1], total + 25
    lib.rt_wide(I(0))
    say(0.05 * total < n16 < 0.5 * total and n8 < 1.03 * n16, "8-bit decoder against 16-bit, frames lost in fading", "%d and %d of %d" % (n8, n16, total))
    # the live receiver, symbol by symbol, against the whole-frame one
    good = same = wrong = lost = lost_whole = n = 0
    for rate in RATES:
        for octets in (14, 15, 60, 333, 1500, 4095):
            psdu = with_fcs(rng.integers(0, 256, octets - 4, np.uint8).tobytes())
            good += live_receive(transmit(psdu, rate, int(rng.integers(0, 127)))) == (1, psdu)
    say(good == 48, "live receiver: all rates, 14 to 4095 octets, no noise", "%d of 48" % good)
    for rate, snr in ((6, 5), (12, 8), (24, 14), (36, 18), (54, 23)):
        for t in range(400):
            psdu = with_fcs(rng.integers(0, 256, 496, np.uint8).tobytes())
            y, _ = channel(transmit(psdu, rate, t % 127), 20000 + t, 8, 1e-6, math.sqrt(1e-6 / 52 / 10 ** (snr / 10)), 0, 0)
            got, out = live_receive(y)
            whole = receive(y)[0] == psdu
            n += 1
            wrong += got == 1 and out != psdu
            lost += got != 1
            lost_whole += not whole
            same += (got == 1) == whole
    say(not wrong and 0.05 * n < lost < 0.5 * n and lost < 1.05 * lost_whole + 5, "the same frames lost in fading, none let through wrong",
        "%d and %d of %d, %d wrong, alike in %d" % (lost, lost_whole, n, wrong, same))
    # EVM over level against the radios' budget
    worst = 0.0
    for dbm in (-85, -75, -65, -45):
        g = 1e-3 * 10 ** (dbm / 10)
        r = bench(12, 500, 100, taps=1, gain=g)
        snr = g / 52 / LINE_NOISE ** 2
        # of a line's error: itself, 1/2 for the estimate from two symbols, and (1 + 1/2) / 8 for the four pilots' phase
        want = 10 * math.log10(1.6875 * (1 / snr + FLOOR))
        worst = max(worst, abs(10 * math.log10(r["evm"]) - want))
    say(worst < 0.2, "EVM from -85 to -45 dBm against the budget the AD9361 model keeps", "within %.2f dB" % worst)
    return failed


def table(threads):
    print("one sender, one listener, one core; 1500 octets, 8 echoes, -30 dBm; microseconds a symbol (4 us of air)")
    print("%5s %-9s %6s %6s %6s %9s | %9s | %7s | %-23s | %s" % ("Mb/s", "RF", "tx", "RF", "rx", "(decoder)", "real time", "lost", "longest frame, us (air)", "median and longest receive after a frame's end, us"))
    for rate in (6, 24, 54):
        for over in (0, 1):
            f = 400
            v = sorted((bench(rate, 1500, f, over_samples=over) for _ in range(9)), key=lambda q: q["wall"])
            r = v[4]
            n = r["air"] / 4e-6
            print("%5d %-9s %6.3f %6.3f %6.3f %9.3f | %8.1fx | %3d/%d | %6.0f (%4.0f)%10s | %.0f  %.0f" % (
                rate, "samples" if over else "spectral", *(1e6 * r[k] / n for k in ("tx", "rf", "rx", "decode")), r["air"] / r["wall"], r["lost"], f,
                1e6 * max(q["longest"] for q in v), 1e6 * r["air"] / f, "", 1e6 * r["rx"] / f, 1e6 * max(q["reply"] for q in v)))
            sys.stdout.flush()
    print("one sender at 54 Mb/s, every listener hears and decodes every frame; up to %d threads, in step frame by frame" % threads)
    print("%9s | %10s %10s" % ("listeners", "spectral", "samples"))
    for n in (1, 8, 16, 32, 64, 128):
        v = []
        for over in (0, 1):
            f = max(40, 6400 // n)
            r = sorted((bench(54, 1500, f, n, min(threads, n), over) for _ in range(5)), key=lambda q: q["wall"])[2]
            v.append(r["air"] / r["wall"])
        print("%9d | %9.2fx %9.2fx" % (n, *v))
        sys.stdout.flush()


def live_table(cpus, seconds):
    q = (50, 99, 99.9, 100)
    print("a loop that only reads the clock, %d s on each of the two cores: its pauses over 1 us" % 5)
    for c in cpus:
        g = pauses(c, 5)
        print("  core %2d: %6d pauses, %5d over 4 us, %4d over 12 us, longest %.0f us" % (c, len(g), (g > 4).sum(), (g > 12).sum(), g.max(initial=0)))
        sys.stdout.flush()
    print("frame -> acknowledgement ready, us after the frame's end (due: 16); 1500 octets, 8 echoes, -30 dBm, cores %d and %d" % tuple(cpus))
    print("%5s %7s %6s | %28s | %7s %9s | %s" % ("Mb/s", "frames", "lost", "reply: median 99% 99.9% most", "missed", "ACK heard", "work on one symbol: median of the longest, most (4 us)"))
    for rate in (6, 24, 54):
        air = 16 + 4 * (phy.data_symbol_count(rate, 1500) + 1)
        n = int(1e6 * seconds / (air + 98))
        reply, late, work, acked = live(rate, 1500, n, cpus)
        r = reply[reply >= 0]
        print("%5d %7d %6d | %s | %3d %.3f%% %7d | %.1f %.0f" % (rate, n, (reply < 0).sum(), " ".join("%6.1f" % v for v in np.percentile(r, q)),
                                                               (r > 16).sum(), 100 * np.mean(r > 16), acked.sum(), np.median(work), work.max()))
        sys.stdout.flush()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("check", "bench", "live"))
    ap.add_argument("--threads", type=int, default=16)
    ap.add_argument("--cpus", type=int, nargs=2, default=(8, 12), help="live: the two stations' cores")
    ap.add_argument("--seconds", type=float, default=8, help="live: of air time a rate")
    o = ap.parse_args()
    if o.cmd == "live":
        return live_table(o.cpus, o.seconds)
    if o.cmd == "bench":
        return table(o.threads)
    failed = check()
    print("%d check(s) failed" % failed if failed else "all checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
