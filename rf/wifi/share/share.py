#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
share.py -- a full channel: stations that always have a frame to send, all to one access point, and who gets how much.

    share.py [--hw DIR --rx DIR] [--src DIR --host-pkg FILE] --work DIR [--nvc-build DIR] MIX [MIX ...]

A MIX is the stations of a run: a number of the reference's and the devices, as 5, 4+openwifi, 4+wiphy, 3+openwifi+wiphy.
"greedy" is one of the reference's that draws no slots and is right in all else: what that alone does to the others.
With access classes (QoS): vo, vi, be, bk are a station of the reference with only voice, video, best effort or background
frames, vo/bk one with both, all with the four, 3bk three stations; openwifi:vo/bk is the device with its host filling a
queue for each.  vo@1000: a voice frame every 1000 us, not always one more; then it says how long they took.
The access point is the tester's station too, in the middle of a circle on which the others stand.  Nobody joins: the
frames are sent as they would be after that, all of one length and rate.  The runs of one call go at the same time.

Every transmission is known from its sender (the reference's report, the words at a device's DAC), so a collision is an
overlap, not a guess; and for each it is known whether the later one began in the same slot, which the rules allow, or
into a channel that had been busy for longer than it takes to hear that.  A run with the reference's stations only is
held against a model of the rules by themselves (class Rules), which shares no code with the stations.

--fed: the same again with each device in a simulation of its own (devices), or every station (each), joined in the arena,
beside the one simulation; every log of the two has to be the same.  On two machines, each with the same arguments and
--here with the simulations it is to run: one has the arena's meeting point (--listen HOST:PORT), the other goes there
(--join HOST:PORT).  Each compares its own logs with its own run as one simulation, or does without that
(--no-single: it needs no other's design then).  "house" is the reference's.
"""
import argparse
import os
import json
import math
import random
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
WIFI = os.path.dirname(HERE)
RF = os.path.dirname(WIFI)
TESTER_DIR, OPENWIFI, WIPHY = (os.path.join(WIFI, x) for x in ("tester", "openwifi", "wiphy"))
sys.path[:0] = [HERE, WIFI, TESTER_DIR, OPENWIFI, WIPHY]
import wifi_mac as mac          # noqa: E402
import wifi_tester as wt        # noqa: E402

STATION = os.path.join(TESTER_DIR, "libwifi_station.so")
AP = bytes.fromhex("0200000000ff")
DEVICES = {"openwifi": bytes.fromhex("020000000001"), "wiphy": bytes.fromhex("70b3d57d8001")}      # (wiphy's is fixed in its hardware)
SHOWN = {"openwifi": "openwifi", "wiphy": "bladeRF-wiphy"}
RADIO = 3.2                              # us from a device's DAC to the air (wiphy_radio.vhd gathers 64 samples)
CCA = 4.0                                # us in which a busy channel is to be noticed
TRIES = 7
WARM = 2000.0                            # us left out at the start


# ---------------------------------------------------------------------------------------------- the rules by themselves
class Way:
    """How a station, or one access class of it, gets at the channel.  (The standard's defaults for a station, OFDM)"""

    def __init__(self, aifsn, least, most, txop=0.0, plain=False):
        self.aifs, self.least, self.most, self.txop, self.plain = wt.SIFS + aifsn * wt.SLOT, least, most, txop, plain


PLAIN = Way(2, 15, 1023, plain=True)     # without classes
CLASSES = ("vo", "vi", "be", "bk")       # Linux's order, mac.VOICE to mac.BACKGROUND
SPOKEN = dict(vo="voice", vi="video", be="best effort", bk="background")
WAYS = dict(vo=Way(2, 3, 7, 1504.0), vi=Way(2, 7, 15, 3008.0), be=Way(3, 15, 1023), bk=Way(7, 15, 1023))
TID = dict(vo=6, vi=5, be=0, bk=1)


class Rules:
    """Stations that hear each other and always have a frame in each of their classes; slots are counted as the
    reference does it: without classes when they are over, with them as they begin.
    stations: for each its Ways, the higher class first.  data, ack: how long they last (with classes, without)"""

    def __init__(self, stations, data, ack):
        self.stations, self.data, self.ack = stations, data, ack

    def run(self, us, dice):
        """-> frames delivered, sends, sends that collided, of each class of each station, in `us` after WARM: what has begun
        by then and ended at the end, as `account` has it (bursts of 3 ms make a difference of the window's place)"""
        st = self.stations
        who = [(k, c) for k, w in enumerate(st) for c in range(len(w))]
        good, sends, hits, tries = ({x: 0 for x in who} for _ in range(4))
        way = {(k, c): st[k][c] for k, c in who}
        cw = {x: way[x].least for x in who}
        slots = {x: dice.randint(0, cw[x]) for x in who}
        base = {x: way[x].aifs for x in who}

        def failed(x):
            tries[x] += 1
            cw[x] = min(2 * cw[x] + 1, way[x].most)
            if tries[x] == TRIES:
                cw[x], tries[x] = way[x].least, 0
            slots[x] = dice.randint(0, cw[x])

        while True:
            at = {x: base[x] + wt.SLOT * slots[x] for x in who}
            first = min(at.values())
            if first > WARM + us:
                return good, sends, hits
            on, drawn = {}, set()                                       # station -> its class that sends
            for x in who:                                               # (a microsecond to hear another begin)
                if at[x] < first + 1.0 and at[x] <= min(at[y] for y in who if y[0] == x[0]) + 0.01:
                    if x[0] not in on:
                        on[x[0]] = x
                    else:                                               # two of one station's: the lower one's turn to back off
                        failed(x)
                        drawn.add(x)
            end = max(at[x] + self.data[way[x].plain] for x in on.values())
            for x in who:
                if x not in on.values() and x not in drawn and first + 0.5 >= base[x]:
                    slots[x] = max(0, slots[x] - int((first + 0.5 - base[x]) / wt.SLOT) - (not way[x].plain))
            if len(on) == 1:
                x, = on.values()
                w, t = way[x], at[x]
                one = self.data[w.plain] + wt.SIFS + self.ack
                n = 1 + (int((w.txop - one) / (one + wt.SIFS)) if w.txop > one else 0)
                for j in range(n):
                    begun = t + j * (one + wt.SIFS)
                    if begun >= WARM and begun + one <= WARM + us:
                        sends[x], good[x] = sends[x] + 1, good[x] + 1
                t += n * (one + wt.SIFS) - wt.SIFS
                cw[x], tries[x] = w.least, 0
                slots[x] = dice.randint(0, w.least)
                base = {y: t + way[y].aifs for y in who}
                continue
            for x in who:
                if x[0] not in on:                                      # the others heard a broken frame: EIFS
                    base[x] = end + wt.SIFS + wt.airtime(6, 14) + way[x].aifs
                    continue
                mine = on[x[0]]                                         # the senders waited for an ACK
                over = at[mine] + self.data[way[mine].plain] + 45.0
                base[x] = max(over + (0 if way[x].plain else way[x].aifs), end + way[x].aifs)
            for x in on.values():
                if at[x] >= WARM:
                    sends[x] += 1
                    hits[x] += 1
                failed(x)

    def expect(self, us, runs=300):
        """-> mean and spread, over runs as long as ours: of all frames delivered, of the share of sends that collide, of
        each class's frames (by its Way); and what one station delivers: the middle 98 % of them"""
        dice, a, b, c, by = random.Random(1), [], [], [], {}
        for _ in range(runs):
            good, sends, hits = self.run(us, dice)
            a.append(sum(good.values()))
            b.append(sum(hits.values()) / max(1, sum(sends.values())))
            c += [sum(n for (k, _), n in good.items() if k == j) for j in range(len(self.stations))]
            sums = {}
            for (k, j), n in good.items():
                w = self.stations[k][j]
                sums[w] = sums.get(w, 0) + n
            for w, n in sums.items():
                by.setdefault(w, []).append(n)
        c.sort()
        return (statistics.mean(a), statistics.stdev(a), statistics.mean(b), statistics.stdev(b), {w: (statistics.mean(n), statistics.stdev(n)) for w, n in by.items()},
                (c[len(c) // 100], c[-1 - len(c) // 100]))


# ---------------------------------------------------------------------------------------------- the stations' software
def frame(me, seq, octets, rate, again=False, kind=None):
    return mac.data(AP, me, AP, wt.payload(seq, octets), wt.nav(rate), to_ds=True, seq=seq & 0xFFF, retry=again, tid=TID.get(kind))


class Supply:
    """The frames of a station's classes: always one more, or one every so many microseconds from a random moment on"""

    def __init__(self, me, kinds, a, seed):
        dice = random.Random(seed)
        self.me, self.kinds, self.a = me, kinds, a
        self.seq = {k: 0 for k in kinds}
        self.due = {k: dice.uniform(0.2, 1.0) * every for k, every in kinds.items() if every}
        self.waiting = {k: [] for k in kinds}                           # moments they came
        self.there = {k: {} for k in kinds}                             # handed over: number -> the moment it came
        self.late, self.lost = {k: [] for k in kinds}, {k: 0 for k in kinds}      # (us it took; None for one still on its way at the end)

    def next(self):
        return min(self.due.values(), default=1e9)

    def give(self, now, most):
        """-> (class, number, frame) for each that can go over now, no more than `most` of a class with the station"""
        for k, every in self.kinds.items():
            while every and self.due[k] <= now:
                self.waiting[k].append(self.due[k])
                self.due[k] += every
            while len(self.there[k]) < most and (self.waiting[k] or not every):
                self.seq[k] += 1
                self.there[k][self.seq[k]] = self.waiting[k].pop(0) if every else now
                yield k, self.seq[k], frame(self.me, self.seq[k], self.a.octets, self.a.rate, kind=k)

    def gone(self, k, number, good, now):
        came = self.there[k].pop(number)
        if good:
            self.late[k].append((came, now - came))
        else:
            self.lost[k] += 1

    def stuck(self, k):
        return len(self.waiting[k]) + len(self.there[k])


class Ours:
    """A station of the reference: sends, sends again, gives up"""

    def __init__(self, d, n, a, greedy=False):
        self.name, self.me, self.sent, self.a, self.greedy = "greedy" if greedy else "ours%d" % n, bytes([2, 0, 0, 0, 1, n]), [], a, greedy
        self.link = wt.Station(d, self.me, log=os.path.join(d, self.name + ".log"), label=self.name)
        self.link.run(self.script, n)

    def script(self, s, n):
        s.begin()
        s.put("set seed %d" % (n + 100 * self.a.seed))
        s.put("set sharing 1")
        seq = 0
        while True:
            seq += 1
            for k in range(TRIES):
                if self.greedy:
                    s.put("set cw 0")
                x = s.send(frame(self.me, seq, self.a.octets, self.a.rate, k > 0), self.a.rate)
                self.sent.append((x.start, x.end))
                if x.gap is not None:
                    break
            else:
                s.put("set cw 15")


class Classed:
    """A station of the reference with access classes, each with frames of its own"""

    def __init__(self, d, name, n, a, kinds):
        self.name, self.me, self.sent, self.a, self.kinds = name, bytes([2, 0, 0, 0, 1, n]), [], a, kinds
        self.supply = Supply(self.me, kinds, a, n + 100 * a.seed)
        self.link = wt.Station(d, self.me, log=os.path.join(d, name + ".log"), label=name)
        self.link.run(self.script, n)

    def script(self, s, n):
        s.begin()
        s.put("set seed %d" % (n + 100 * self.a.seed))
        s.put("set sharing 1")
        s.put("set classes 1")
        ids = {}
        while True:
            for k, seq, f in self.supply.give(s.now, 8):
                s.ids += 1
                ids[s.ids] = k, seq
                s.put("tx %d ac%d %d 1 %s" % (s.ids, CLASSES.index(k), self.a.rate, f.hex()))
            x = s._event(self.supply.next())
            if isinstance(x, wt.Sent):
                s.now = max(s.now, x.end)
                self.sent.append((x.start, x.end))
                s.note("%10.2f  sends  %s %d, %d slots; %s" % (x.start, *ids[x.id], x.slots, "no ACK" if x.gap is None else "ACK after %.2f us" % x.gap))
            elif isinstance(x, wt.Done):
                self.supply.gone(*ids.pop(x.id), x.good, s.now)


class Device:
    """A device under test, its queue kept filled by its host; or, with access classes, a queue for each, as Linux has them"""

    def __init__(self, d, name, a, kinds=None):
        self.name, self.me, self.a, self.d, self.kinds = name, DEVICES[name], a, d, kinds
        self.supply = Supply(self.me, kinds, a, DEVICES[name][5] + 100 * a.seed) if kinds else None
        self.told, self.given = {2: 0, 3: 0}, 0
        self.at = d                      # where its simulation runs
        self.link = wt.Link(d, name, os.path.join(d, name + ".log"))
        self.link.run(self.script)

    def script(self, h):
        def give(f, rate):
            self.given += 1
            h.put("host-tx %d %d %s" % (rate, self.given, f[:-4].hex()))
        # what a station sends first: openwifi has its BSSID from it, and its first frame after the start cannot be read
        give(mac.authentication(AP, self.me, AP, 1, wt.nav(6)), 6)
        ids = {}
        while self.supply:
            for k, seq, f in self.supply.give(h.now, self.a.queue):
                give(f, self.a.rate)
                ids[self.given] = k, seq
            t = h.step(min(h.now + 1000.0, self.supply.next()))
            if t[0] == "host-rx" and t[2] in ("2", "3"):
                self.told[int(t[2])] += 1
                if int(t[3]) in ids:
                    self.supply.gone(*ids.pop(int(t[3])), t[2] == "2", h.now)
        seq, left = 0, 1
        while True:
            while left < self.a.queue:
                seq, left = seq + 1, left + 1
                give(frame(self.me, seq, self.a.octets, self.a.rate), self.a.rate)
            t = h.step(h.now + 1000.0)
            if t[0] == "host-rx" and t[2] in ("2", "3"):
                left -= 1
                self.told[int(t[2])] += 1

    @property
    def sent(self):
        """From the words at its DAC"""
        out = []
        with open(os.path.join(self.at, self.name + ".air.log")) as f:
            for l in f:
                if l[:2] == "T ":
                    t = int(l.split()[1]) / 40 + RADIO
                    if out and t - out[-1][1] < 1.0:
                        out[-1][1] = t
                    else:
                        out.append([t, t])
        return [tuple(x) for x in out]


# ---------------------------------------------------------------------------------------------- the bench
def names(mix):
    return ["ap"] + list(mix)


def bench(who, here, a):
    """The text of the bench: the access point in the middle, the others on a circle.  here: those in this simulation"""
    sig, body = [], []
    for k, w in enumerate(who):
        if w not in here:
            continue
        r = 0.0 if k == 0 else a.metres
        t = 2 * math.pi * k / (len(who) - 1)
        sig.append("    signal feed_%s : std_logic;\n    signal pos_%s : rf_position := (%.6f, %.6f, 0.0);" % (w, w, r * math.cos(t), r * math.sin(t)))
        if w == "openwifi":
            g = 'openwifi_station\n      generic map (NAME => "openwifi", MAC => "%s", seed => %d, frequency => FREQ, xo_ppm => 0.0)' % (DEVICES[w].hex(), 10 + a.seed)
        elif w == "wiphy":
            g = 'wiphy_station\n      generic map (NAME => "wiphy", seed => %d, frequency => FREQ, xo_ppm => 0.0)' % (22 + a.seed)
        else:
            g = 'wifi_tester\n      generic map (NAME => "%s", frequency => FREQ, run_time => %d us)' % (w, a.ms * 1000 + 100)
        body.append("    sta_%s : entity work.%s\n      port map (ant => feed_%s);\n    ant_%s : entity work.rf_spec_antenna_wifi\n"
                    "      generic map (frequency => FREQ, gain_dbi => 0.0)\n      port map (feed => feed_%s, air => air, position => pos_%s);" % (w, g, w, w, w, w))
    return ("library ieee;\n    use ieee.std_logic_1164.all;\nuse work.rf_spectrum_pkg.all;\nuse work.wifi_air_pkg.all;\n\nentity share is\nend entity;\n\n"
            "architecture bench of share is\n    constant FREQ : real := wifi_channel_hz(6);\n    signal air : std_logic;\n%s\nbegin\n%s\nend architecture;\n" % (
                "\n".join(sig), "\n".join(body)))


def sources(d, here):
    devices = [w for w in here if w in DEVICES]
    s = [os.path.join(RF, "ad9361", "rf_spectrum_pkg.vhd"), os.path.join(RF, "ad9361", "ad9361_pkg.vhd"), os.path.join(WIFI, "wifi_air_pkg.vhd"),
         os.path.join(WIFI, "rf_spec_antenna_wifi.vhd"), os.path.join(TESTER_DIR, "wifi_tester.vhd")]
    if devices:
        s.append(os.path.join(WIPHY, "wiphy_radio.vhd"))
    s += [os.path.join(WIFI, w, w + "_station.vhd") for w in devices]
    return s + [os.path.join(d, "share_tb.vhd")]


# ---------------------------------------------------------------------------------------------- what came of it
def jain(x):
    return sum(x) ** 2 / (len(x) * sum(v * v for v in x)) if any(x) else 0.0


def account(stations, ap, a, end):
    data = {plain: wt.airtime(a.rate, len(frame(AP, 0, a.octets, a.rate, kind=None if plain else "be"))) for plain in (True, False)}
    ack = wt.airtime(mac.ack_rate(a.rate), 14)
    span = end - WARM
    air = sorted((s, e, st.name) for st in stations for s, e in st.sent if s < end)
    acks = [(r.end + wt.SIFS, r.end + wt.SIFS + ack) for r in ap.heard if r.answered]
    got = {}
    for r in ap.heard:
        if r.fcs_ok and r.frame.type == mac.DATA and r.start >= WARM:
            got.setdefault(r.frame.addr2, set()).add((None if r.frame.tid is None else mac.CLASS_OF[r.frame.tid & 7], r.frame.seq))
    rows = []
    for st in stations:
        mine = [(s, e) for s, e in st.sent if WARM <= s < end and e - s > data[True] / 2]
        same = late = victim = on_ack = 0
        gaps = []
        for s, e in mine:
            over = [o for o in air if o[2] != st.name and o[0] < e and o[1] > s]
            if over:
                first = min(o[0] for o in over)
                if s - first > CCA:
                    late += 1
                elif first - s > CCA:
                    victim += 1
                else:
                    same += 1
            on_ack += any(x < e and y > s for x, y in acks)
            if not over:                 # how long the channel was free before it: since the last frame or ACK
                before = [o[1] for o in air if o[1] <= s] + [y for _, y in acks if y <= s]
                if before:
                    gaps.append(s - max(before))
        kinds = getattr(st, "kinds", None) or {}
        rows.append(dict(name=st.name, kinds={k: (every, sum(c == CLASSES.index(k) for c, _ in got.get(st.me, ()))) for k, every in kinds.items()},
                         supply=getattr(st, "supply", None), good=len(got.get(st.me, ())), sends=len(mine), same=same, late=late, victim=victim, on_ack=on_ack, gaps=gaps,
                         busy=sum(e - s for s, e in mine) / span))
    return rows, data, ack, span


def report(mix, rows, data, ack, span, a):
    total = sum(r["good"] for r in rows)
    print("  %s: %d octets at %d Mb/s, %.1f ms" % (mix, a.octets, a.rate, span / 1e3))
    print("    %-14s %6s %6s %6s | collisions: %5s %6s %7s %6s | free before it, us: %5s %6s" % (
        "station", "frames", "share", "sends", "same", "walks", "is hit", "on an", "least", "median"))
    print("    %-14s %6s %6s %6s | %17s %6s %7s %6s |" % ("", "", "", "", "slot", "in", "", "ACK"))
    for r in rows:
        print("    %-14s %6d %5.0f%% %6d | %17d %6d %7d %6d | %25s %6s" % (
            SHOWN.get(r["name"], r["name"]), r["good"], 100.0 * r["good"] / max(1, total), r["sends"], r["same"], r["late"], r["victim"], r["on_ack"],
            "%.1f" % min(r["gaps"]) if r["gaps"] else "-", "%.1f" % statistics.median(r["gaps"]) if r["gaps"] else "-"))
    sends = sum(r["sends"] for r in rows)
    hit = sum(r["same"] + r["late"] + r["victim"] for r in rows) / max(1, sends)
    ours = [r for r in rows if r["name"] not in DEVICES and r["name"] != "greedy"]
    full = not any(every for r in rows for every, _ in r["kinds"].values())        # nobody ever without a frame
    mbps = a.octets * 8 / span
    print("    together %d frames, %.1f Mb/s, %.1f%% of the sends in a collision, fairness %.2f" % (total, total * mbps, 100 * hit, jain([r["good"] for r in rows])))
    by = {}
    for r in rows:
        for k, (every, good) in r["kinds"].items():
            by.setdefault(k, []).append(good)
            late = sorted(us for came, us in r["supply"].late[k] if came >= WARM)
            print("    %-14s %-12s %4d frames%s%s" % (SHOWN.get(r["name"], r["name"]), SPOKEN[k], good, "" if not every else ", one every %.0f us; it took %s" % (
                every, "-" if not late else "%.0f us in the middle, %.0f at most" % (statistics.median(late), late[-1])),
                "" if not every else ", %d still there at the end" % r["supply"].stuck(k)) + (", %d given up" % r["supply"].lost[k] if r["supply"].lost[k] else ""))
    if not full:
        return True
    # the devices as if they were the reference's
    rules = Rules([[WAYS[k] for k in CLASSES if k in r["kinds"]] or [PLAIN] for r in rows], data, ack)
    m, dm, c, dc, each, one = rules.expect(span)
    print("    by the rules, %d such stations: %.1f +- %.1f frames, %.1f Mb/s, %.1f +- %.1f%%" % (len(rows), m, dm, m * mbps, 100 * c, 100 * dc))
    off = []
    if by:
        by = {k: sum(v) for k, v in by.items()}
        plain = sum(r["good"] for r in rows if not r["kinds"])
        for k, got, w in [(SPOKEN[k], by[k], WAYS[k]) for k in CLASSES if k in by] + ([("no class", plain, PLAIN)] if PLAIN in each else []):
            print("    %-14s all in all %4d frames; by the rules %.1f +- %.1f" % (k, got, *each[w]))
            if abs(got - each[w][0]) > 3 * each[w][1] + 1:
                off.append(k)
    else:
        print("    one of %d equals delivers %d to %d frames (98 of 100 times)%s" % (len(rows), *one, "".join("; %s %d" % (SHOWN.get(r["name"], r["name"]), r["good"]) for r in rows if r not in ours)))
    if len(ours) < len(rows):
        return True
    ok = abs(total - m) <= 3 * dm + 1 and abs(hit - c) <= 3 * dc + 0.005 and not off and not any(r["late"] or r["on_ack"] for r in rows)
    print("    %s  the reference's stations %s" % (("PASS", "share as the rules have it") if ok else ("FAIL", "do not share as the rules have it")))
    return ok


def parse(mix):
    """-> name -> its access classes, with the time between two frames of each (0: always one more); None without classes"""
    plain, classed, devices = 0, {}, {}
    for p in mix.split("+"):
        m = re.fullmatch(r"(?:(\d*)|(openwifi|wiphy):)((?:vo|vi|be|bk)(?:@\d+)?(?:/(?:vo|vi|be|bk)(?:@\d+)?)*)", p.replace("all", "vo/vi/be/bk"))
        if p.isdigit():
            plain += int(p)
        elif (p in DEVICES or p == "greedy") and p not in devices:
            devices[p] = None
        elif m and m[2] not in devices:
            kinds = {k: int(every or 0) for k, _, every in (x.partition("@") for x in m[3].split("/"))}
            if m[2]:
                devices[m[2]] = kinds
                continue
            for _ in range(int(m[1] or 1)):
                n = "".join(kinds)
                classed["%s%d" % (n, 1 + sum(x.rstrip("0123456789") == n for x in classed))] = kinds
        else:
            raise SystemExit("what is %r in %r?" % (p, mix))
    return {**{"ours%d" % k: None for k in range(1, plain + 1)}, **classed, **devices}


def prepare(a, d, who, here):
    """The simulation of the stations `here`, elaborated in d -> its command, its environment"""
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "share_tb.vhd"), "w") as f:
        f.write(bench(who, here, a))
    if "wiphy" in here:
        import wiphy_arena as tool
        t = tool.Arena(argparse.Namespace(nvc_build=a.nvc_build, work=a.work, keep=True))
    else:
        import wifi_air_check as tool
        t = tool.Tool(a.nvc_build, a.work)
    tool.TOP, tool.SOURCES = "share", sources(d, here)
    t.generate(d, {})
    libs = [os.path.join(t.nb, "lib", "sv2vhdl", "libarena.so"), STATION]
    if "openwifi" in here:
        libs.append(os.path.join(os.path.abspath(a.work), "build", "obj", "libopenwifi_device.so"))
    # (the reference's stations end their simulation; one without them has to be told)
    stop = [] if any(w not in DEVICES for w in here) else ["--stop-time=%dns" % (a.ms * 1e6 + 1000)]
    return t, t.nvc + ["-r", "--ieee-warnings=off"] + stop + ["--load=" + ",".join(libs), "resolved_share"]


class Run:
    """A run: the scripts, and one simulation (parts None) or one for each of `parts`, name -> its stations"""

    def __init__(self, a, d, mix, parts=None):
        self.a, self.d, self.parts, self.sims = a, d, parts, len(parts or [1])
        who = names(mix)
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
        if parts is None:
            t, self.cmd = prepare(a, d, who, who)
        else:
            sims = []
            for n, here in parts.items():
                if a.here and n not in a.here:
                    sims.append({"name": n, "bands": ["wifi20_td"]})
                    continue
                sd = os.path.join(d, n)
                t, cmd = prepare(a, sd, who, here)
                sims.append({"name": n, "cwd": sd, "gen": os.path.join(sd, "gen"), "cmd": cmd})
            with open(os.path.join(d, "federation.json"), "w") as f:
                json.dump({"arenas": {"lab": {"listen": a.listen or a.join} if a.here else {"vlan": "rf-lab"}}, "bands": {"wifi20_td": "lab"}, "simulations": sims}, f, indent=1)
            self.cmd = [sys.executable, os.path.join(t.sv, "arena_ctl.py"), "run", "federation.json", "--logdir", os.path.join(d, "logs")]
            if a.here:
                self.cmd += ["--here", ",".join(a.here)] + (["--join"] if a.join else [])
                parts = self.parts = {n: h for n, h in parts.items() if n in a.here}
                who = [w for h in parts.values() for w in h]
        self.env = dict(t.env, WIFI_TESTER_DIR=d)
        self.ap = None
        if "ap" in who:
            self.ap = wt.Station(d, AP, label="ap", log=os.path.join(d, "ap.log"))
            self.ap.run(self.listen)
        self.stations = [Device(d, w, a, kinds) if w in DEVICES else Ours(d, 99, a, True) if w == "greedy" else Classed(d, w, k, a, kinds) if kinds else
                         Ours(d, k, a) for k, (w, kinds) in enumerate(mix.items(), 1) if w in who]
        for n, here in (parts or {}).items():
            for s in self.stations:
                if s.name in here:
                    s.at = os.path.join(d, n)

    def listen(self, s):
        s.begin()
        s.put("set seed %d" % (99 + 100 * self.a.seed))
        s.put("set sharing 1")
        s.sleep(self.a.ms * 1000.0)

    def start(self):
        self.t0 = time.time()
        self.out = open(os.path.join(self.d, "nvc.log"), "w")
        self.proc = subprocess.Popen(self.cmd, cwd=self.d, env=self.env, stdout=self.out, stderr=subprocess.STDOUT)
        self.watch = threading.Thread(target=self.time_it, daemon=True)
        self.watch.start()

    def time_it(self):
        self.proc.wait()
        self.took = time.time() - self.t0

    def finish(self):
        self.watch.join()
        rc = self.proc.returncode
        self.out.close()
        for l in ([self.ap] if self.ap else []) + [s.link for s in self.stations]:
            l.thread.join(5)
            l.log.close()
            if l.error:
                raise SystemExit("%s: %s" % (l.label, l.error))
        if rc:
            raise SystemExit("nvc ended with %d (%s/nvc.log)" % (rc, self.d))

    def logs(self):
        """What the run left: name -> file"""
        f = {"ap.log": os.path.join(self.d, "ap.log")} if self.ap else {}
        for s in self.stations:
            f[s.name + ".log"] = os.path.join(self.d, s.name + ".log")
            if isinstance(s, Device):
                f[s.name + ".air.log"] = os.path.join(s.at, s.name + ".air.log")
        return f


def lines_until(path, us):
    """A log up to that time.  (The simulations of a federation do not all end at the same instant, and a line has the time
    its frame began: what was still to end then is in one log and not in the other.)"""
    out = []
    with open(path) as f:
        for l in f:
            w = l.split()
            t = int(w[1]) / 40 if w[0] in ("T", "G", "P") else float(w[0]) if w[0][0].isdigit() else 0.0
            if t < us:
                out.append(l)
    return out


def one(a, mix):
    who = parse(mix)
    d = os.path.join(os.path.abspath(a.work), re.sub("[^0-9a-z]", "_", mix) + ("" if a.seed == 1 else "_s%d" % a.seed))
    run, fed = None if a.no_single else Run(a, d, who), None
    if a.fed:
        mixed, who = who, names(who)
        if a.fed == "each":
            parts = {w: [w] for w in who}
        else:
            parts = {"house": [w for w in who if w not in DEVICES], **{w: [w] for w in who if w in DEVICES}}
        fed = Run(a, d + "_fed", mixed, parts)
        fed.start()
    if not run:
        fed.finish()
        print("  %s, %s: %s (%.0f s)" % (mix, ", ".join(fed.parts), " ".join(sorted(fed.logs().values())), fed.took), flush=True)
        return 0
    run.start()
    run.finish()
    ok = report(mix, *account(run.stations, run.ap, a, run.ap.now), a)
    for s in run.stations:
        if isinstance(s, Device):
            print("    %s's host is told: %d arrived, %d lost" % (SHOWN[s.name], s.told[2], s.told[3]))
    print("    (%.0f s; %s)" % (run.took, d), flush=True)
    if fed:
        fed.finish()
        x, y = run.logs(), fed.logs()
        n = {k: (lines_until(x[k], a.ms * 1000 - 500), lines_until(y[k], a.ms * 1000 - 500)) for k in y}
        differ = [k for k, (p, q) in n.items() if p != q]
        print("    %s  federated, %d simulations: %s (%.0f s)" % ("FAIL" if differ else "PASS", fed.sims, "DIFFERENT: " + ", ".join(
            "%s from line %d" % (k, next((i for i, (u, v) in enumerate(zip(*n[k])) if u != v), min(map(len, n[k]))) + 1) for k in differ) if differ else
            "%d logs the same, %d lines" % (len(n), sum(len(p) for p, _ in n.values())), fed.took), flush=True)
        ok = ok and not differ
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mix", nargs="+")
    ap.add_argument("--hw", help="openwifi-hw")
    ap.add_argument("--rx", help="openofdm_rx")
    ap.add_argument("--src", default=os.environ.get("WIPHY_SRC"))
    ap.add_argument("--host-pkg", default=os.environ.get("WIPHY_HOST_PKG"))
    ap.add_argument("--nvc-build", default=os.environ.get("NB"))
    ap.add_argument("--work", required=True)
    ap.add_argument("--keep", action="store_true", help="do not build the devices again")
    ap.add_argument("--ms", type=float, default=30.0, help="simulated time")
    ap.add_argument("--octets", type=int, default=500, help="of payload in a frame")
    ap.add_argument("--rate", type=int, default=24, choices=wt.RATES)
    ap.add_argument("--metres", type=float, default=10.0, help="of each station from the access point")
    ap.add_argument("--queue", type=int, default=3, help="frames a device's host keeps with it")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--fed", choices=("devices", "each"), help="also with a simulation for each device, or for each station")
    ap.add_argument("--here", type=lambda v: v.split(","), help="of those, the simulations on this machine")
    ap.add_argument("--listen", metavar="HOST:PORT", help="with --here: the arena meets here")
    ap.add_argument("--join", metavar="HOST:PORT", help="with --here: the arena meets there")
    ap.add_argument("--no-single", action="store_true", help="with --here: not as one simulation too")
    a = ap.parse_args()
    if a.no_single and not a.here:
        ap.error("--no-single needs --here")
    if a.here and not (a.fed and len(a.mix) == 1 and bool(a.listen) != bool(a.join)):
        ap.error("--here needs --fed, one mix, and --listen or --join")
    if not a.nvc_build:
        raise SystemExit("needs --nvc-build (or NB)")
    if not os.path.exists(STATION):
        raise SystemExit("no %s: run make in %s" % (STATION, TESTER_DIR))
    devices = {w for m in a.mix for w in parse(m)}
    if not a.keep:
        if "wiphy" in devices:           # (empties the directory)
            import wiphy_arena
            import wiphy_build
            if not (a.src and a.host_pkg):
                raise SystemExit("needs --src and --host-pkg (or WIPHY_SRC, WIPHY_HOST_PKG)")
            t = wiphy_arena.Arena(a)
            wiphy_build.Build(a.src, t.nb, t.libs, std="2040").analyse("wlan", os.path.join(WIPHY, "wiphy_live_host.vhd"), relaxed=True)
        if "openwifi" in devices:
            import openwifi_build
            if not (a.hw and a.rx):
                raise SystemExit("needs --hw and --rx")
            openwifi_build.build_device(a.hw, a.rx, os.path.join(os.path.abspath(a.work), "build"))
    if len(a.mix) == 1:
        return one(a, a.mix[0])
    rest = [x for k, v in vars(a).items() if k not in ("mix", "keep") and v is not None and v is not False for x in ("--" + k.replace("_", "-"), str(v))]
    runs = [subprocess.Popen([sys.executable, "-B", os.path.abspath(__file__), m, "--keep"] + rest, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             universal_newlines=True) for m in a.mix]
    bad = 0
    for r in runs:
        print(r.communicate()[0].rstrip(), flush=True)
        bad |= r.returncode
    return bad


if __name__ == "__main__":
    sys.exit(main())
