#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
mac_check.py -- openwifi whole, receiver, transmitter and protocol logic, with a station made of ../wifi_phy.py and ../wifi_mac.py on
the other side of its converters: what it acknowledges and when, what it hands to its host, how it sends, repeats and gives way.

    mac_check.py --hw <openwifi-hw checkout> --rx <openofdm checkout> --work DIR

A line a check; FAIL where openwifi departs from the standard or from what its host asked for.  The exit status only tells
whether the results are those of KNOWN, below.
"""
import argparse
import concurrent.futures as cf
import os
import struct
import subprocess
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
import openwifi_build           # noqa: E402
from openwifi_device import Air, Device, mac, phy       # noqa: E402

ME, STA, OTHER, THIRD = (bytes.fromhex(a) for a in ("024f57000001", "024b43000002", "02aabbcc0003", "02ddeeff0004"))
RATES = (6, 9, 12, 18, 24, 36, 48, 54)
SIFS, SLOT = 16.0, 9.0          # from the last symbol, so with the 6 us of signal extension of 2.4 GHz; short slots
DIFS = SIFS + 2 * SLOT
RADIO = 3.4                     # us from antenna to converter and back, so that its ACK is on time (see the README)
CW = 15
KNOWN = ("ack rate", "backoff", "eifs")        # checks that fail (see the README)


class Bench:
    def __init__(self, a, seed=1):
        self.dev = Device(a.library, ME)
        self.dev.bssid(ME)
        for w in a.write:
            block, reg, v = w.split(":")
            self.dev.write(block, int(reg), int(v, 0))
        self.air = Air(self.dev, seed=seed)
        self.rng = self.air.rng
        self.seq = 0
        self.lines = []
        # its first frame after the start has wrong pilots (README): let it be an ACK to nobody's loss
        self.air.until(self.air.frame(self.air.now + 20, self.data(20), 6) + 100, 1)
        self.air.received = []

    def say(self, ok, what, detail):
        self.lines.append((what, ok, detail))

    def data(self, n, to=ME, frm=STA, bssid=ME, duration=44, **k):
        self.seq += 1
        return mac.data(to, frm, bssid, self.rng.bytes(n), duration, to_ds=True, seq=self.seq & 0xfff, **k)

    def relayed(self, n, to):
        """from an access point, OTHER"""
        self.seq += 1
        return mac.data(to, OTHER, STA, self.rng.bytes(n), 0, from_ds=True, seq=self.seq & 0xfff)

    def host_frame(self, n, to=STA):
        """a frame for its host to send, FCS off"""
        self.seq += 1
        return mac.data(to, ME, ME, self.rng.bytes(n), 44, from_ds=True, seq=self.seq & 0xfff)[:-4]

    def deliver(self, octets, rate, gap=60, within=80, **k):
        """-> end of the frame, the device's bursts after it, what its host got"""
        self.air.received = []
        end = self.air.frame(self.air.now + gap, octets, rate, **k)
        b = self.air.until(end + within, 1)
        b += self.air.until(end + within)
        return end, b, self.air.received

    def serve(self, until, ack=lambda b: True, late=0.0, stop=None):
        """The station: acknowledges what is for it -> the device's bursts"""
        out = []
        while self.air.now < until and not (stop and stop(out)):
            for b in self.air.step():
                out.append(b)
                f = b.frame
                if f and f.addr1 == STA and f.type != mac.CTRL and ack(b):
                    self.air.frame(b.end + SIFS + RADIO + late, mac.ack(ME), mac.ack_rate(b.rate))
        return out

    def outcome(self, n=1, within=20000, **k):
        """Serves until the device's host knows of n frames -> bursts, outcomes"""
        self.air.done = []
        b = self.serve(self.air.now + within, stop=lambda out: len(self.air.done) >= n, **k)
        done, self.air.done = self.air.done, []
        return b, done


def kinds(b):
    return ", ".join(x.frame.name if x.frame else "not readable" for x in b) or "nothing"


def receiving(a):
    t = Bench(a, 1)
    gaps, wrong, got, rates, duration = [], [], 0, [], []
    for r in RATES:
        for n in (0, 1, 2, 3, 77, 500, 1400):
            f = t.data(n, duration=300)
            end, b, rx = t.deliver(f, r)
            if len(rx) == 1 and rx[0].fcs_ok and rx[0].octets[:-1] == f[:-1] and rx[0].rate == r:
                got += 1
            else:
                wrong.append("%d octets at %d" % (len(f), r))
            if len(b) == 1 and b[0].frame and b[0].frame.name == "ACK" and b[0].frame.addr1 == STA:
                gaps.append(b[0].start - end)
                rates.append((r, b[0].rate))
                duration.append(b[0].frame.duration)
    n = 7 * len(RATES)
    t.say(got == n, "delivered", "%d of %d frames at 8 rates to its host, right%s" % (got, n, "; not " + ", ".join(wrong) if wrong else ""))
    t.say(len(gaps) == n, "ack", "%d of %d acknowledged" % (len(gaps), n))
    t.say(bool(gaps) and max(abs(g + RADIO - SIFS) for g in gaps) <= 0.9, "ack time", "%.2f to %.2f us at the converters, whatever the rate and length" % (min(gaps or [0]), max(gaps or [0])))
    bad = sorted({(x, y) for x, y in rates if y != mac.ack_rate(x)})
    t.say(not bad, "ack rate", "as due" if not bad else ", ".join("%g for %d (due %g)" % (y, x, mac.ack_rate(x)) for x, y in bad) + " Mb/s")
    t.say(set(duration) == {0}, "ack duration", "%s in an ACK to a frame without More Fragments" % sorted(set(duration)))
    return t.lines


def filtering(a):
    t = Bench(a, 2)
    broken = bytearray(t.data(60))
    broken[40] ^= 4
    cts = mac.finish(struct.pack("<BBH", 0xC4, 0, 0) + ME)
    for what, f, hears in (("another's", t.data(60, to=OTHER, bssid=OTHER), False), ("wrong FCS", bytes(broken), None),
                           ("to all", t.relayed(60, mac.BROADCAST), True), ("to a group", t.relayed(60, bytes.fromhex("01005e000001")), True),
                           ("an ACK", mac.ack(ME), None), ("a CTS", cts, None)):
        for r in (6, 24):
            end, b, rx = t.deliver(f, r)
            good = [x for x in rx if x.fcs_ok]
            ok = not b and (hears is None or bool(good) == hears)
            t.say(ok, "%s at %d" % (what, r), "sent: %s; to its host: %s" % (kinds(b), "yes" if good else "with its FCS wrong" if rx else "no"))
    # the same frame again: acknowledged again (its host drops it)
    f = t.data(60)
    t.deliver(f, 12)
    end, b, rx = t.deliver(mac.finish(f[:1] + bytes([f[1] | 8]) + f[2:-4]), 12)
    t.say(kinds(b) == "ACK", "repeated", "a frame sent again: " + kinds(b))
    # RTS
    for r in (6, 12, 24):
        d = 200
        end, b, rx = t.deliver(mac.finish(struct.pack("<BBH", 0xB4, 0, d) + ME + STA), r, within=300)
        c = [x for x in b if x.frame and x.frame.name == "CTS" and x.frame.addr1 == STA]
        due = d - SIFS + 6 - 1e6 * phy.txtime(c[0].rate, 14) if c else 0
        t.say(len(c) == 1 and abs(c[0].start - end + RADIO - SIFS) < 0.9, "cts at %d" % r,
              "%.2f us after the RTS, at %g Mb/s" % (c[0].start - end, c[0].rate) if c else kinds(b))
        if c:
            t.say(abs(c[0].frame.duration - (due - 0)) <= 7, "cts duration at %d" % r, "%d for an RTS of %d; %.0f, or 6 more with the signal extension" % (c[0].frame.duration, d, due - 6))
    end, b, rx = t.deliver(mac.finish(struct.pack("<BBH", 0xB4, 0, 200) + OTHER + STA), 6)
    t.say(not b, "another's RTS", kinds(b))
    return t.lines


def sending(a):
    t = Bench(a, 3)
    ok, evm, shown = 0, {}, []
    for r in RATES:
        for n in (1, 50, 300, 1000):
            f = t.host_frame(n)
            i = t.dev.send(f, r)
            b, done = t.outcome()
            right = len(b) == 1 and b[0].frame and b[0].octets[:-4] == f and b[0].rate == r
            told = len(done) == 1 and done[0].id == i and done[0].acked and done[0].retries == 0
            ok += bool(right and told)
            if not (right and told):
                shown.append("%d octets at %d: %s, host told %s" % (len(f) + 4, r, kinds(b), [(d.acked, d.retries) for d in done]))
            if right:
                evm[r] = max(evm.get(r, -99), b[0].evm_db)
    t.say(ok == 32, "sent", "%d of 32 frames at 8 rates right, acknowledged, and its host told so%s" % (ok, "; " + "; ".join(shown[:3]) if shown else ""))
    f = t.host_frame(100, to=mac.BROADCAST)
    t.dev.send(f, 6, ack=False, tries=1)
    b, done = t.outcome(within=5000)
    b += t.serve(t.air.now + 1500)
    t.say(kinds(b) == "data", "to all", "%s; host told: %d outcomes" % (kinds(b), len(done)))
    return t.lines


def repeating(a):
    t = Bench(a, 4)
    seen = []
    for tries in (1, 2, 4, 7):
        f = t.host_frame(100)
        t.dev.send(f, 24, tries=tries)
        b, done = t.outcome(ack=lambda b: False)
        b += t.serve(t.air.now + 12000, ack=lambda b: False)
        seen.append((tries, len(b), done[0].acked if done else None, done[0].retries if done else None))
        same = all(x.frame and x.octets[24:-4] == f[24:] and x.octets[22:24] == f[22:24] for x in b)
        flags = [bool(x.frame.flags & 8) for x in b if x.frame]
        if tries == 7:
            t.say(same, "again the same", "body and sequence number the same in %d tries" % len(b))
            t.say(flags == [False] + [True] * (len(b) - 1), "retry bit", "".join("01"[x] for x in flags))
    t.say(all(n == k and acked is False and re == k - 1 for k, n, acked, re in seen), "tries",
          "asked for, seen, times again its host is told: " + ", ".join("%d %d %s" % (k, n, re) for k, n, acked, re in seen))
    # one lost, then acknowledged
    n = [0]
    t.dev.send(t.host_frame(100), 24)

    def third(b):
        n[0] += 1
        return n[0] == 3
    b, done = t.outcome(ack=third)
    b += t.serve(t.air.now + 3000)
    t.say(len(b) == 3 and done[0].acked and done[0].retries == 2, "third time", "%d sent, host told: %s after %d more" % (len(b), done[0].acked, done[0].retries))
    # ACKs that are not for it, or late
    t.dev.send(t.host_frame(100), 24, tries=1)
    b = t.air.until(t.air.now + 3000, 1)
    t.air.done = []
    t.air.frame(b[0].end + SIFS + RADIO, mac.ack(OTHER), 24)
    t.air.until(t.air.now + 1500)
    t.say(len(t.air.done) == 1 and not t.air.done[0].acked, "another's ACK", "host told: %s" % [d.acked for d in t.air.done])
    took = []
    for late in (-3, -2, -1, 0, 1, 2, 3, 4, 6, 8, 12):
        t.dev.send(t.host_frame(100), 24, tries=1)
        b, done = t.outcome(late=late)
        t.air.until(t.air.now + 200)
        if done and done[0].acked:
            took.append(late)
    t.say(set((-1, 0, 1)) <= set(took), "ACK's time", "taken when %s us off SIFS" % ", ".join("%+d" % x for x in took))
    return t.lines


def windows(a):
    t = Bench(a, 7)
    # each try with a wider window: slots after ACK timeout, many trains
    gap = {k: [] for k in range(1, 7)}
    for _ in range(a.trains):
        t.dev.send(t.host_frame(30), 54, tries=7)
        b, done = t.outcome(ack=lambda b: False)
        for k in range(1, len(b)):
            gap[k].append(b[k].start - b[k - 1].end)
    text, fine = [], True
    for k in range(1, 7):
        w = min(CW * 2 ** k + 2 ** k - 1, 1023)
        lo, hi = min(gap[k]), max(gap[k])
        s = (hi - lo) / SLOT
        fine &= s <= w + 1 and s >= 0.5 * w
        text.append("%.0f of %d" % (s, w))
    t.say(fine, "window", "spread of the gaps before tries 2 to 7, in slots, of the window's: " + ", ".join(text))
    lo = min(min(v) for v in gap.values())
    t.say(lo >= DIFS, "after no ACK", "at least %.1f us to its next try (%d trains)" % (lo, a.trains))
    return t.lines


def giving_way(a):
    t = Bench(a, 5)
    n = a.gaps
    # a queue of frames: from the ACK's end to its next
    gaps = []
    ends = []

    def answer(b):
        ends.append(b.end + SIFS + RADIO + 1e6 * phy.txtime(mac.ack_rate(b.rate), 14))
        return True
    left, b = n, []
    t.air.done = []
    for _ in range(4):
        t.dev.send(t.host_frame(40), 54)
        left -= 1
    told = 0
    while told < n:
        b += t.serve(t.air.now + 30000, ack=answer, stop=lambda out: len(t.air.done) > told)
        if len(t.air.done) == told:
            break
        for _ in range(len(t.air.done) - told):
            if left:
                t.dev.send(t.host_frame(40), 54)
                left -= 1
        told = len(t.air.done)
    gaps = np.array([y.start - e for y, e in zip(b[1:], ends)]) + RADIO
    t.say(len(b) == n and all(d.acked for d in t.air.done), "queue", "%d frames, %d sent, %d acknowledged" % (n, len(b), sum(d.acked for d in t.air.done)))
    t.say(gaps.min() >= DIFS - 0.9, "difs", "between its frames %.2f to %.2f us after the ACK; %g at least" % (gaps.min(), gaps.max(), DIFS))
    s = np.round((gaps - gaps.min()) / SLOT).astype(int)
    off = abs((gaps - gaps.min()) / SLOT - s).max() * SLOT
    h = np.bincount(np.clip(s, 0, 40))
    chi = np.sum((h[:16] - n / 16) ** 2) / (n / 16) if len(h) >= 16 else 999
    t.say(len(h) == CW + 1 and chi < 38, "backoff", "%d gaps on slots within %.2f us; how often 0 to %d: %s; chi squared %.1f of 15" % (len(gaps), off, len(h) - 1, " ".join(map(str, h)), chi))

    # a channel busy with another's frame when its host asks: after it, DIFS and its slots
    def behind(make, k=12):
        out = []
        for _ in range(k):
            free = make()
            b, done = t.outcome()
            if b:
                out.append(b[0].start - free + RADIO)
            t.air.until(t.air.now + 300)
        return np.array(out)

    def busy():
        end = t.air.frame(t.air.now + 30, t.data(400, to=OTHER, bssid=OTHER, duration=0), 12)
        t.air.until(t.air.now + 100)
        t.dev.send(t.host_frame(40), 54)
        return end
    g = behind(busy)
    t.say(g.min() >= DIFS - 0.9, "defer", "after another's frame %.1f to %.1f us; %g at least" % (g.min(), g.max(), DIFS))

    def nav():
        end = t.air.frame(t.air.now + 30, t.data(40, to=OTHER, bssid=OTHER, duration=900), 6)
        t.air.until(end + 40)
        t.dev.send(t.host_frame(40), 54)
        return end + 900
    g = behind(nav, 6)
    t.say(g.min() >= DIFS - 0.9, "reservation", "another's frame claims the 900 us after it: %.1f to %.1f us after that; %g at least" % (g.min(), g.max(), DIFS))

    def noise(dbfs):
        def f():
            x = t.rng.normal(0, dbfs / np.sqrt(2), 12000) + 1j * t.rng.normal(0, dbfs / np.sqrt(2), 12000)
            end = t.air.put(t.air.now + 30, x)
            t.air.until(t.air.now + 100)
            t.dev.send(t.host_frame(40), 54)
            return end
        return f
    g = behind(noise(300.0), 6)
    t.say(g.min() >= DIFS - 0.9, "energy", "noise as strong as a frame (-45 dBm) for 600 us: %.1f to %.1f us after it; %g at least" % (g.min(), g.max(), DIFS))

    def hurt():
        f = bytearray(t.data(100, to=OTHER, bssid=OTHER, duration=0))
        f[50] ^= 1
        end = t.air.frame(t.air.now + 30, bytes(f), 12)
        t.air.until(end + 1)
        t.dev.send(t.host_frame(40), 54)
        return end
    g = behind(hurt)
    eifs = SIFS + 44 + DIFS
    t.say(g.min() >= eifs - 0.9, "eifs", "after a frame with a wrong FCS %.1f to %.1f us; %g at least" % (g.min(), g.max(), eifs))
    return t.lines


def both(a):
    """its host has frames to send while the station sends to it"""
    t = Bench(a, 6)
    n, acked, fine, heard, late = 40, 0, 0, 0, []
    for _ in range(n):
        t.air.received, t.air.done = [], []
        t.dev.send(t.host_frame(60), 24)
        f = t.data(200)
        wait = t.rng.uniform(1, 60)
        b = t.air.until(t.air.now + wait)
        if t.air.open or b:                     # it was first: let it finish
            b = b or t.air.until(t.air.now + 3000, 1)
            t.air.frame(b[0].end + SIFS + RADIO, mac.ack(ME), 24)
            b = t.serve(b[0].end + 150)
        end = t.air.frame(t.air.now + 1, f, 24)
        b = t.serve(end + 1500)
        acked += any(x.frame and x.frame.name == "ACK" for x in b)
        fine += len(t.air.done) == 1 and t.air.done[0].acked
        heard += any(x.fcs_ok and x.octets[:-1] == f[:-1] for x in t.air.received)
    t.say(min(acked, fine, heard) >= 0.8 * n, "both ways", "%d rounds: %d of the station's frames acknowledged, %d at its host; %d of its own through" % (n, acked, heard, fine))
    return t.lines


GROUPS = (windows, giving_way, both, receiving, filtering, sending, repeating)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hw", required=True)
    ap.add_argument("--rx", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--trains", type=int, default=20)
    ap.add_argument("--gaps", type=int, default=160)
    ap.add_argument("--write", action="append", default=[], metavar="BLOCK:REG:VALUE", help="upsets it after its start, to see a check fail")
    ap.add_argument("--only", help="one group, with the library that is there")
    a = ap.parse_args()
    t0 = time.time()
    a.library = os.path.join(os.path.abspath(a.work), "obj", "libopenwifi_device.so")
    if not a.only:
        openwifi_build.build_device(a.hw, a.rx, a.work)
    else:
        for what, ok, detail in globals()[a.only](a):
            print("%-5s %-18s %s" % ("ok" if ok else "FAIL", what, detail), flush=True)
        print("      %.0f s" % (time.time() - t0))
        return 0
    failed = []

    def one(g):
        return subprocess.run([sys.executable, "-B", os.path.abspath(__file__), "--hw", a.hw, "--rx", a.rx, "--work", a.work, "--trains", str(a.trains),
                               "--gaps", str(a.gaps), "--only", g.__name__] + ["--write=" + w for w in a.write], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    with cf.ThreadPoolExecutor(len(GROUPS)) as pool:
        for g, r in zip(GROUPS, pool.map(one, GROUPS)):
            print("%s\n%s" % (g.__name__.replace("_", " "), "".join("  " + l + "\n" for l in r.stdout.splitlines())), end="", flush=True)
            failed += [l[6:24].strip() for l in r.stdout.splitlines() if l.startswith("FAIL")] + (["%s broke off" % g.__name__] if r.returncode else [])
    new, gone = sorted(set(failed) - set(KNOWN)), sorted(set(KNOWN) - set(failed))
    print("%.0f s; %s" % (time.time() - t0, "as known" if not new and not gone else "new failures: %s; known ones not seen: %s" % (new, gone)))
    return int(bool(new or gone))


if __name__ == "__main__":
    sys.exit(main())
