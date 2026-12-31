#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
tx_check.py -- openwifi's transmitter, compiled by openwifi_build.py: its samples against those ../wifi_phy.py makes of the
same frame, through that decoder, and (802.11a and 802.11n) through openwifi's own receiver.

    tx_check.py --hw <openwifi-hw checkout> --rx <openofdm checkout> --work DIR
"""
import argparse
import concurrent.futures as cf
import os
import subprocess
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
import openwifi_build           # noqa: E402
import rx_check                 # noqa: E402
import wifi_mac as mac          # noqa: E402
import wifi_phy as phy          # noqa: E402

RATES = rx_check.RATES
EVM_LIMIT = {6: -5, 9: -8, 12: -10, 18: -13, 24: -16, 36: -19, 48: -22, 54: -25}      # the standard's, dB
HT_DBPS = (26, 52, 78, 104, 156, 208, 234, 260)
SCRAMBLER = "1111111"           # the driver's, for every frame


def number(bits):
    return sum(int(b) << i for i, b in enumerate(bits))


def crc8(bits):
    """HT-SIG's, in the order sent"""
    c = [1] * 8
    for b in bits:
        f = int(b) ^ c[7]
        c = [f, c[0] ^ f, c[1] ^ f] + c[2:7]
    return [1 - b for b in reversed(c)]


def ht_sig(mcs, length, short_gi):
    b = [mcs >> i & 1 for i in range(7)] + [0] + [length >> i & 1 for i in range(16)] + [1, 1, 1, 0, 0, 0, 0, int(short_gi), 0, 0]
    return b + crc8(b) + [0] * 6


def ht_symbols(mcs, length):
    return -(-(16 + 8 * length + 6) // HT_DBPS[mcs])


def words(psdu, rate=None, mcs=None, short_gi=False):
    """What the transmitter's memory is to hold for this frame"""
    n = len(psdu)
    if mcs is None:
        head = [number(phy.signal_bits(rate, n)), 0]
    else:
        us = 36 + -(-ht_symbols(mcs, n) * (9 if short_gi else 10) // 10) * 4        # short: 3.6 us each, whole 4 us
        head = [number(phy.signal_bits(6, -(-(us - 20) // 4) * 3 - 3)) | 1 << 24, number(ht_sig(mcs, n, short_gi))]
    body = psdu[:-4] + bytes(8)
    return head + [int.from_bytes(body[i:i + 8], "little") for i in range(0, len(body) - 7, 8)]


class Sent:
    def __init__(self, line):
        f = line.split()
        self.started = float(f[1])
        self.first, self.samples, self.zeros, self.overflow, self.least = (int(v) for v in f[2:])


def transmit(program, frames, name, work, wait=400, lag=1, first=False):
    """A list of words for each frame -> the samples, a Sent for each frame that ended.  The first frame after a single set-up has wrong
    pilots (see the README), so an ACK goes ahead and is cut off, unless `first`."""
    stem = os.path.join(work, name)
    if not first:
        frames = [words(mac.ack(rx_check.TESTER), 6)] + list(frames)
    with open(stem + ".frames", "w") as f:
        for w in frames:
            f.write("%d %s\n" % (wait, " ".join("%x" % v for v in w)))
    r = subprocess.run([program, stem + ".frames", stem + ".iq", str(lag)], cwd=os.path.dirname(os.path.dirname(program)),
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    lines = r.stdout.splitlines()
    if r.returncode or not lines or not lines[-1].startswith("end"):
        raise SystemExit("%s: tx_sim ended with %d\n%s" % (name, r.returncode, r.stdout[-2000:]))
    odd = [l for l in lines if not l.startswith(("frame", "stuck", "end"))]
    if odd:
        print("  %s: %s" % (name, odd[0]))
    v = np.fromfile(stem + ".iq", "<i2").astype(float)
    x, sent = v[0::2] + 1j * v[1::2], [Sent(l) for l in lines if l.startswith("frame")]
    if not first:
        cut = sent[0].first + sent[0].samples + 100
        x, sent = x[cut:], sent[1:]
        for s in sent:
            s.first -= cut
            s.started -= cut
    return x, sent


def against(theirs, ours):
    """-> dB of the difference below the signal, with one complex gain fitted"""
    g = np.vdot(ours, theirs) / np.vdot(ours, ours)
    return 10 * np.log10(np.sum(abs(theirs - g * ours) ** 2) / np.sum(abs(g * ours) ** 2))


def payload(kind, n, rng):
    return {"random": rng.bytes(n), "zeros": bytes(n), "ones": b"\xff" * n}[kind]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hw", required=True)
    ap.add_argument("--rx", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--jobs", type=int, default=12)
    a = ap.parse_args()
    a.work = os.path.abspath(a.work)
    t0 = time.time()
    with cf.ThreadPoolExecutor(2) as two:
        tx = two.submit(openwifi_build.build_tx, a.hw, os.path.join(a.work, "build_tx"))
        rx = two.submit(openwifi_build.build, a.rx, os.path.join(a.work, "build"))
        tx, rx = tx.result(), rx.result()
    print("built in %.0f s" % (time.time() - t0))
    failed = []

    def say(ok, text):
        print("%s  %s" % ("pass" if ok else "FAIL", text), flush=True)
        if not ok:
            failed.append(text)

    # the example that comes with it (unit_test/test_vec, MCS 0, 100 octets): our CRC of its HT-SIG is the one it has
    example = [0x3EC84006400 >> i & 1 for i in range(48)]
    say(crc8(example[:34]) == example[34:42], "the HT-SIG's CRC as in openwifi's example")

    sizes = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 63, 64, 65, 300, 1500]

    def legacy(rate):
        rng = np.random.default_rng(rate)
        psdus = [mac.data(rx_check.DUT, rx_check.TESTER, rx_check.TESTER, payload(k, n, rng), 44, seq=i)
                 for i, (k, n) in enumerate([("random", n) for n in sizes] + [("zeros", 300), ("ones", 300)])]
        psdus += [mac.ack(rx_check.TESTER), mac.finish(rng.bytes((3050 if rate == 6 else 4095) - 4))]    # 14 octets; the longest SIGNAL can say, or it can send
        x, sent = transmit(tx, [words(p, rate) for p in psdus], "tx_%d" % rate, a.work)
        res = dict(diff=[], evm=[], right=0, count=len(psdus), whole=0, short=0, zeros=0, overflow=0, delay=[], least=512, state=set())
        for p, s in zip(psdus, sent):
            ours = phy.encode(p, rate, SCRAMBLER).samples(window=False)
            res["whole"] += len(ours) - 1 <= s.samples <= len(ours)     # the last sample may be lost, see below
            res["short"] += s.samples < len(ours)
            theirs = x[s.first:s.first + len(ours)]
            res["diff"].append(against(theirs[:-80], ours[:-80]))     # but the last symbol: its pad bits are others, see the README
            r = phy.decode(x[max(s.first - 200, 0):s.first + s.samples + 200])
            res["right"] += r.ok and r.rate == rate and r.psdu == p
            res["evm"].append(r.evm_db if r.ok else 0)
            res["state"].add(r.scrambler_state if r.ok else None)
            res["zeros"] += s.zeros
            res["overflow"] += s.overflow
            res["delay"].append((s.first - s.started) / 20)
            res["least"] = min(res["least"], s.least)
        got = rx_check.run(rx, x, "back_%d" % rate, a.work)
        res["back"] = [g.octets for g in got if g.fcs_ok and g.rate == rate] == psdus
        res["back_n"] = sum(g.fcs_ok for g in got)
        return res

    def ht(key):
        mcs, short_gi = key
        rng = np.random.default_rng(100 + mcs)
        psdus = [mac.finish(rng.bytes(n)) for n in (24, 25, 26, 27, 28, 29, 100, 324, 1500, 1532)]
        x, sent = transmit(tx, [words(p, mcs=mcs, short_gi=short_gi) for p in psdus], "ht_%d_%d" % key, a.work, wait=600)
        length = [720 + ht_symbols(mcs, len(p)) * (72 if short_gi else 80) for p in psdus]
        got = rx_check.run(rx, x, "htback_%d_%d" % key, a.work)
        good = [g.octets for g in got if g.fcs_ok and g.rate == "MCS%d" % mcs]
        return (good == psdus, sum(g in psdus for g in good), len(psdus), all(n - 1 <= s.samples <= n for s, n in zip(sent, length)) and len(sent) == len(length),
                sum(s.zeros for s in sent), sum(s.overflow for s in sent), min(s.least for s in sent))

    pool = cf.ThreadPoolExecutor(a.jobs)
    todo = {r: pool.submit(legacy, r) for r in RATES}
    todo_ht = {(m, g): pool.submit(ht, (m, g)) for g in (False, True) for m in range(8)}

    print("\n802.11a: %d frames a rate, payloads of 0 to 1500 octets, an ACK, 4095 octets" % (len(sizes) + 4))
    states, delays = set(), []
    for r in RATES:
        v = todo[r].result()
        states |= v["state"]
        delays += v["delay"]
        ok = v["right"] == v["count"] == v["whole"] and v["back"] and max(v["evm"]) < EVM_LIMIT[r] - 20 and max(v["diff"]) < -60 and not v["zeros"] and not v["overflow"]
        say(ok, "%2d Mb/s: %d right by ours, %d of the right length (%d without the last sample), %d back through its receiver; samples %.1f dB off ours at worst, EVM %.1f dB "
            "(limit %d); %d zeros amid, %d overflows, FIFO never below %d" % (r, v["right"], v["whole"], v["short"], v["back_n"], max(v["diff"]), max(v["evm"]),
                                                                          EVM_LIMIT[r], v["zeros"], v["overflow"], v["least"]))
    print("      first sample %.2f to %.2f us after the start; scrambler starts at %s" % (min(delays), max(delays), ", ".join(sorted(map(str, states)))))

    print("\n802.11n, 20 MHz, one stream, back through its receiver")
    for (m, g), j in todo_ht.items():
        ok, n, of, whole, zeros, over, least = j.result()
        say(ok and whole and not zeros and not over, "MCS %d, %s guard interval: %d of %d right; lengths %s; %d zeros amid, %d overflows, FIFO never below %d" % (
            m, "short" if g else "long", n, of, "right" if whole else "WRONG", zeros, over, least))

    print("\nwhat is wrong with it: these pass if it is as the README says")
    rng = np.random.default_rng(5)

    def single(psdu, rate, name, **kw):
        """-> samples of the frame, its Sent (None: it does not end), whether it decodes"""
        x, sent = transmit(tx, [words(psdu, rate)], name, a.work, **kw)
        if not sent:
            return None, None, False
        d = phy.decode(x[max(sent[0].first - 200, 0):])
        return x[sent[0].first:], sent[0], bool(d.ok and d.psdu == psdu)

    p = mac.finish(rng.bytes(296))
    ours = phy.encode(p, 24, SCRAMBLER).samples(window=False)
    x, s, ok = single(p, 24, "first", first=True)
    g = np.vdot(ours[:320], x[:320]) / np.vdot(ours[:320], ours[:320])
    ratio = [np.real(phy.to_freq(x[at:at + 64] / g)[np.array(phy.PILOT_K) % 64] / phy.PILOT_V).mean() for at in range(336, len(ours) - 64, 80)]
    say(not ok and min(ratio) > 0.9, "the first frame after a single set-up: pilots of one sign throughout, not the 127-long sequence; %s by our decoder" % ("right" if ok else "wrong"))
    long_ = {n: single(mac.finish(rng.bytes(n - 4)), 6, "long_%d" % n) for n in (3053, 3057, 3070)}
    say(long_[3053][2] and long_[3057][1] and not long_[3057][2] and not long_[3070][1],
        "6 Mb/s: 3053 octets right, 3057 wrong, 3070 never end (guard intervals forgotten when 65536 samples have gone)")
    lost = []
    for lag in (-1, 0, 1, 2, 3, 4):
        r2 = np.random.default_rng(7)
        ps = [(mac.finish(r2.bytes(n - 4)), rate) for rate in RATES for n in (14, 100, 301, 1500)]
        x, sent = transmit(tx, [words(p, rate) for p, rate in ps], "lag_%d" % lag, a.work, lag=lag)
        lost.append(sum(s.samples < 400 + 80 * phy.data_symbol_count(rate, len(p)) for s, (p, rate) in zip(sent, ps)))
    say(lost[0] == 0 and min(lost[1:]) > 0, "last sample lost if there is a hold just then: never without holds, else in %s of %d frames (count 0 to 4 clocks late)" % (lost[1:], len(ps)))

    # The scrambler always starts at the same place, so there is a payload that undoes it: every symbol the same point on each
    # subcarrier, the highest peak there is.  A frame sent again is the same frame again.
    over = []
    for r in RATES:
        seq = phy.scrambler(SCRAMBLER, 16 + 8 * 324)
        x, s, ok = single(mac.finish(phy.octets_of(seq[16:16 + 8 * 320])), r, "worst_%d" % r)
        over.append("%d: %d, %s" % (r, s.overflow, "right" if ok else "WRONG"))
    print("      a payload that is the scrambler's own sequence, so the highest peaks; overflows, and our decoder: " + "; ".join(over))

    print("\n%s (%.0f s)" % ("%d FAILED" % len(failed) if failed else "all checks passed", time.time() - t0))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
