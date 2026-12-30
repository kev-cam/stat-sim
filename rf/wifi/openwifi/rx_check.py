#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
rx_check.py -- openwifi's receiver, compiled by openwifi_build.py, on the recordings that come with it and on frames of
../wifi_phy.py.

    rx_check.py --rx <openofdm checkout> --work DIR [--delays]
"""
import argparse
import concurrent.futures as cf
import glob
import os
import subprocess
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
import openwifi_build           # noqa: E402
import wifi_mac as mac          # noqa: E402
import wifi_phy as phy          # noqa: E402

RATE_CODE = {11: 6, 15: 9, 10: 12, 14: 18, 9: 24, 13: 36, 8: 48, 12: 54}     # SIGNAL's four bits
RATES = (6, 9, 12, 18, 24, 36, 48, 54)
DUT, TESTER = bytes.fromhex("020000000001"), bytes.fromhex("020000000002")


class Got:
    def __init__(self, line):
        f = line.split()
        code = int(f[1], 16)
        self.ht = bool(code & 0x80)
        self.rate = "MCS%d" % (code & 7) if self.ht else RATE_CODE.get(code & 15)
        self.length, self.fcs_ok, self.header, self.end = int(f[2]), f[3] == "1", float(f[4]), float(f[5])
        self.octets = bytes.fromhex(f[6]) if len(f) > 6 else b""


def run(program, x, name, work, phase=11):
    """Complex samples through the receiver -> the frames it reports"""
    path = os.path.join(work, name + ".iq")
    np.clip(np.round(np.stack((x.real, x.imag), 1)), -32768, 32767).astype("<i2").tofile(path)
    r = subprocess.run([program, path, str(phase)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    lines = r.stdout.splitlines()
    if r.returncode or not lines or not lines[-1].startswith("end"):
        raise SystemExit("%s: rx_sim ended with %d\n%s" % (name, r.returncode, r.stdout[-2000:]))
    odd = [l for l in lines if not l.startswith(("frame", "end"))]
    if odd:
        print("  %s: %s" % (name, odd[0]))
    return [Got(l) for l in lines if l.startswith("frame")]


def recording(path):
    if path.endswith(".dat"):
        v = np.fromfile(path, "<i2").astype(float)
        return v[0::2] + 1j * v[1::2]
    rows = [l.split() for l in open(path)]
    return np.array([float(r[0]) + 1j * float(r[1]) for r in rows if len(r) == 2])


def all_of(x):
    """Every frame ../wifi_phy.py finds in x with its FCS right"""
    out, at, end = [], 0, -10 ** 6
    while at < len(x) - 400:
        r = phy.decode(x[at:])
        if r.start is None:
            break
        if r.ok and mac.fcs_ok(r.psdu):
            out.append((at + r.start - end, r.rate, r.cfo_hz, r.psdu))
            end = at + r.start + 400 + 80 * phy.data_symbol_count(r.rate, len(r.psdu))
            at += r.start + 400 + 80 * phy.data_symbol_count(r.rate, len(r.psdu)) - 20
        else:
            at += r.start + 160
    return out


def frames(n, size, rng, rate):
    return [mac.data(DUT, TESTER, TESTER, rng.bytes(size), 44, seq=i) for i in range(n)]


def train(sent, rate, level, snr, ppm, rng, gap=600):
    """The frames one after another, as samples of `level` rms; -> samples, where each ends"""
    parts, ends, at = [], [], 0
    for f in sent:
        x = phy.encode(f, rate, "".join(rng.choice(["0", "1"], 6)) + "1").samples()
        x = x / np.sqrt(np.mean(abs(x) ** 2)) * level
        parts += [np.zeros(gap, complex), x]
        at += gap + len(x)
        ends.append(at)
    x = np.concatenate(parts + [np.zeros(2000, complex)])
    x = x * np.exp(2j * np.pi * ppm * 2437.0 / phy.FS * np.arange(len(x)))
    s = level * 10 ** (-snr / 20) / np.sqrt(2)
    return x + s * (rng.standard_normal(len(x)) + 1j * rng.standard_normal(len(x))), ends


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rx", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--delays", action="store_true", help="also with other delays of the FFT and the Viterbi decoder")
    ap.add_argument("--jobs", type=int, default=12)
    a = ap.parse_args()
    a.work = os.path.abspath(a.work)
    t0 = time.time()
    program = openwifi_build.build(a.rx, os.path.join(a.work, "build"))
    print("built in %.0f s" % (time.time() - t0))
    pool = cf.ThreadPoolExecutor(a.jobs)
    failed = []

    def say(ok, text):
        print("%s  %s" % ("pass" if ok else "FAIL", text))
        if not ok:
            failed.append(text)

    base = os.path.join(a.rx, "testing_inputs")
    files = sorted(glob.glob(base + "/conducted/*.dat") + glob.glob(base + "/radiated/*.dat") + glob.glob(base + "/*/*openwifi.txt"))
    jobs = [(f, pool.submit(lambda f=f: (recording(f), run(program, recording(f), "rec_" + os.path.basename(f), a.work)))) for f in files]
    print("the recordings (each a Wi-Fi card's transmission); beside it what ../wifi_phy.py makes of it, 802.11a only")
    for f, j in jobs:
        x, got = j.result()
        name = os.path.relpath(f, base)
        ours, missed = "", []
        if "dot11a" in name and f.endswith(".dat"):
            mine = all_of(x)
            theirs = [g.octets for g in got if g.fcs_ok]
            missed = [m for m in mine if m[3] not in theirs or theirs.remove(m[3])]
            ours = "; ours: %d" % len(mine) + (", theirs %s among them" % ("all" if not theirs else "NOT all"))
            ours += "".join("\n          missed: %.1f us after the one before, %d Mb/s, %d octets, %+.0f kHz" % (m[0] / 20, m[1], len(m[3]), m[2] / 1e3) for m in missed)
        good = [g for g in got if g.fcs_ok]
        # the recordings are cut together: a frame that starts sooner than SIFS after another is not openwifi's to receive
        bad = any(m[0] / 20 >= 9 for m in missed)
        none = any(w in name for w in ("unsupport", "wrong"))     # broken on purpose
        ours += "; none asked for" if none else ""
        say((len(good) > 0) != none and len(good) == len(got) and not bad and "NOT" not in ours, "%-72s %d of %d frames right: %s%s" % (
            name[:72], len(good), len(got), ", ".join(sorted({"%s x %d" % (g.rate, g.length) for g in good})), ours))

    def trial(tag, rate, level=2000, snr=35.0, ppm=8.0, n=12, size=300, prog=program, phase=11):
        rng = np.random.default_rng(abs(hash((rate, level, int(snr * 10), int(ppm * 10), size))) % 2 ** 32)
        sent = frames(n, size, rng, rate)
        x, ends = train(sent, rate, level, snr, ppm, rng)
        got = run(prog, x, "%s_%d_%d_%d_%d_%d" % (tag, rate, level, snr * 10, ppm * 10, size), a.work, phase)
        right = [g for g in got if g.fcs_ok and g.octets in sent and g.rate == rate]
        late = [min((g.end - e for e in ends if g.end > e), default=0) / 20 for g in right]
        return len(right), len(got), late

    def table(title, tag, columns, key, need, **kw):
        print(title)
        print("       Mb/s " + "".join("%8s" % c for c in columns))
        todo = {(r, c): pool.submit(trial, tag, r, **dict(kw, **{key: c})) for r in RATES for c in columns}
        for r in RATES:
            cells = [todo[r, c].result()[0] for c in columns]
            ok = all(v == 12 for c, v in zip(columns, cells) if need(r, c))
            if not ok:
                failed.append("%s, %d Mb/s" % (title, r))
            print("%s %6d " % ("pass" if ok else "FAIL", r) + "".join("%8d" % v for v in cells))

    print("\nour frames, 12 a cell, 324 octets + FCS; how many come out right, at the right rate")
    table("carrier offset, ppm of 2437 MHz (35 dB, 2000 rms)", "ppm", [-40, -30, -27, -20, 0, 20, 27, 30, 40], "ppm", lambda r, c: abs(c) <= 25)
    table("the same with the driver's limit on the phase offset lifted", "ppm_open", [-60, -40, -30, 0, 30, 40, 60], "ppm", lambda r, c: abs(c) <= 40, phase=1000)
    table("level, rms of 32768 (35 dB)", "lev", [50, 100, 250, 1000, 4000, 8000], "level", lambda r, c: c >= 1000)
    table("signal to noise, dB", "snr", [4, 7, 10, 14, 18, 22, 26, 30], "snr", lambda r, c: c >= 30)
    table("octets of payload (35 dB)", "len", [0, 1, 2, 3, 64, 65, 66, 1000, 1500], "size", lambda r, c: True)

    late = {r: trial("late", r)[2] for r in RATES}
    print("\nthe FCS is known, us after the frame's last sample: " + ", ".join("%d: %.2f" % (r, np.median(v)) for r, v in late.items() if v))

    if a.delays:
        for k, d in enumerate((["VITERBI_DELAY=120", "FFT_DELAY=80"], ["VITERBI_DELAY=250", "FFT_DELAY=200"])):
            p = openwifi_build.build(a.rx, os.path.join(a.work, "build%d" % k), d)
            res = list(pool.map(lambda r: trial("delay%d" % k, r, prog=p), RATES))
            say(all(v[0] == 12 for v in res), "%s: %s of 12; FCS known %s us after the end" % (
                ", ".join(d), [v[0] for v in res], ["%.2f" % np.median(v[2]) if v[2] else "-" for v in res]))
    print("\n%s (%.0f s)" % ("%d FAILED" % len(failed) if failed else "all checks passed", time.time() - t0))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
