#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
pair.py -- openwifi and bladeRF-wiphy talk to each other over the air of the arena; the tester's radio listens.

    pair.py --hw DIR --rx DIR --src DIR --host-pkg FILE --work DIR [--nvc-build DIR] openwifi | wiphy | both

The word says who is the access point.  The station joins, then:

    one     a frame at each of the 8 rates, the access point's software sends it back; the next when it is there
    queue   the access point is asked for a queue of 6 frames
    both    the station queues 6 frames; what comes back is on the air among them

What Linux does on the boards is done by the scripts of ../tester/wifi_tester.py.  With --driver KERNEL (one of
../openwifi/openwifi_linux.py build) openwifi has Linux, with hostapd or wpa_supplicant and its own driver.  Linux only answers, so
when openwifi is the station the access point begins, and sends what the station does otherwise.  A line for each finding: from the hosts
(did it arrive, was the sender told the truth) and from the listener (ACKs, their time, repeats, gaps).  Exit status 0
means that the run came to its end, not that they got on.
"""
import argparse
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
WIFI = os.path.dirname(HERE)
RF = os.path.dirname(WIFI)
TESTER_DIR, OPENWIFI, WIPHY = (os.path.join(WIFI, x) for x in ("tester", "openwifi", "wiphy"))
sys.path[:0] = [HERE, WIFI, TESTER_DIR, OPENWIFI, WIPHY]
import openwifi_build           # noqa: E402
from openwifi_linux import on_driver    # noqa: E402
import wifi_mac as mac          # noqa: E402
import wifi_tester as wt        # noqa: E402
import wiphy_arena              # noqa: E402
from wiphy_pair import DUT_MAC  # noqa: E402

wiphy_arena.TOP = "pair"
wiphy_arena.SOURCES = [os.path.join(RF, "ad9361", "rf_spectrum_pkg.vhd"), os.path.join(RF, "ad9361", "ad9361_pkg.vhd"),
                       os.path.join(WIFI, "wifi_air_pkg.vhd"), os.path.join(WIFI, "rf_spec_antenna_wifi.vhd"),
                       os.path.join(TESTER_DIR, "wifi_tester.vhd"), os.path.join(WIPHY, "wiphy_radio.vhd"),
                       os.path.join(OPENWIFI, "openwifi_station.vhd"), os.path.join(WIPHY, "wiphy_station.vhd"), os.path.join(HERE, "pair_tb.vhd")]
MAC = {"openwifi": bytes.fromhex("020000000001"), "wiphy": DUT_MAC}         # (bladeRF-wiphy's is fixed in its hardware)
SHOWN = {"openwifi": "openwifi", "wiphy": "bladeRF-wiphy"}
STATION = os.path.join(TESTER_DIR, "libwifi_station.so")
QUEUE = 6
OURS = mac.llc_snap(wt.ETHERTYPE, b"")           # (Linux has things of its own to say, too)


class Host(wt.DeviceHost):
    """A device's software; keeps what it was given to send"""

    def __init__(self, where, name):
        super().__init__(where, MAC[name], name)
        self.given, self.got = {}, []

    def send(self, frame, rate, keys=None):
        self.given[self.cookie + 1] = mac.Frame(frame)
        return super().send(frame, rate, keys)

    def wait(self, until, eager=False):
        r = super().wait(until, eager)
        if r and r[1].ok and r[1].type == mac.DATA:
            self.got.append(r[1])
        return r


class Driver(wt.Link):
    """openwifi's own driver at its registers; keeps what a Host keeps"""

    def __init__(self, where):
        super().__init__(where, "driver", os.path.join(where, "driver.log"))
        self.me, self.where = MAC["openwifi"], where
        self.given, self.got, self.status, self.at, self.last, self.twice = {}, [], {}, {}, {}, 0

    def sends(self, key, frame):
        self.at[key] = len(self.given) + 1
        self.given[self.at[key]] = frame

    def told(self, key, good):
        if key in self.at:
            self.status[self.at[key]] = good
            self.note("%10.2f  is told: %r %s" % (self.now, self.given[self.at[key]], "acknowledged" if good else "not acknowledged"))

    def gets(self, f):
        if f.type != mac.DATA or f.addr1 != self.me:
            return
        if f.flags & mac.RETRY and self.last.get(f.addr2) == f.seq:
            self.twice += 1
            return
        self.last[f.addr2] = f.seq
        self.got.append(f)


class Talk:
    """What the station does once it has joined; or the access point, once the station has"""

    def __init__(self, access=False):
        self.access = access
        self.over, self.joined = False, None
        self.back, self.queued, self.returned = {}, 0, 0

    def __call__(self, h, peer):
        self.joined = h.now

        def give(p, rate):
            way = dict(from_ds=True) if self.access else dict(to_ds=True)
            h.send(mac.data(peer, h.me, h.me if self.access else peer, p, wt.nav(rate), seq=h.next_seq(), **way), rate)

        def take(us, want):
            """The payloads that come within `us` of the one before, `want` at most"""
            out = []
            while len(out) < want:
                r = h.wait(h.now + us)
                if r is None:
                    break
                if r[1].type == mac.DATA and r[1].addr2 == peer and r[1].body.startswith(OURS):
                    out.append(r[1].body)
            return out
        try:
            take(300, 1)
            for n, rate in enumerate(wt.RATES):
                p = wt.payload(n, 80)
                t = h.now
                give(p, rate)
                self.back[rate] = h.now - t if p in take(2500, 1) else None
            give(mac.llc_snap(wt.ETHERTYPE, b"B" + bytes([QUEUE]) + bytes(200)), 24)
            self.queued = len(take(2500, QUEUE))
            ps = [wt.payload(100 + n, 200) for n in range(QUEUE)]
            for p in ps:
                give(p, 24)
            self.returned = len(set(ps) & set(take(3000, QUEUE)))
            take(1500, 1)
        finally:
            self.over = True


def listen(s, talk, end):
    s.put("set me 0200000000ff")
    while not talk.over and s.now < end:
        s.sleep(200)


def range_of(x, digits=1):
    return "%.*f to %.*f" % (digits, min(x), digits, max(x)) if x else "-"


def judge(rep, heard, bad, sender, receiver, tx, rx):
    """One direction of the data frames: from `sender` to `receiver`; tx, rx their hosts"""
    a, b, way = MAC[sender], MAC[receiver], "%s to %s" % (SHOWN[sender], SHOWN[receiver])
    print("    %s" % way)
    given = {c: f for c, f in tx.given.items() if f.type == mac.DATA and f.addr1 == b}
    there = {f.seq for f in rx.got if f.addr2 == a}
    n = len(given)
    if not n:
        rep.add(None, "sent", "nothing to send")
        return
    arrived = [c for c, f in given.items() if f.seq in there]
    rep.add(len(arrived) == n, "arrived", "%d of %d frames, by the other host" % (len(arrived), n))
    air, acks, gaps, after = {}, 0, [], []
    for i, r in enumerate(heard):
        if not (r.frame.type == mac.DATA and r.frame.addr2 == a and r.fcs_ok and r.frame.addr1 == b):
            continue
        k = [q for q in heard[i + 1:i + 3] if q.start - r.end < 60 and q.frame.type == mac.CTRL and q.frame.subtype == mac.ACK and q.frame.addr1 == a]
        air.setdefault(r.frame.seq, []).append((r, k[0] if k else None))
        if k:
            acks += 1
            gaps.append(k[0].start - r.end)
        nxt = heard[i + (2 if k else 1)] if i + (2 if k else 1) < len(heard) else None
        if nxt is not None and k and nxt.frame.addr2 == a and nxt.frame.type == mac.DATA:
            after.append(nxt.start - k[0].end)
    sends = sum(map(len, air.values()))
    rep.add(len(air) == n, "on the air", "%d of %d frames, %d times in all; %d of the repeats after an ACK" % (
        len(air), n, sends, sum(any(k for _, k in v[:-1]) for v in air.values())))
    rep.add(acks == sends, "acknowledged", "%d of %d times%s" % (acks, sends, "" if not gaps else ", %s us after the frame" % range_of(gaps)))
    told = {c: tx.status.get(c) for c in given}
    lies = [c for c, f in given.items() if told[c] is not None and told[c] != (f.seq in there)]
    rep.add(not lies and None not in told.values(), "told", "of %d frames its host is told: %d arrived, %d lost, %d nothing; %d times wrongly" % (
        n, sum(v is True for v in told.values()), sum(v is False for v in told.values()), sum(v is None for v in told.values()), len(lies)))
    if rx.twice:
        rep.add(None, "twice", "%d repeats dropped by the other host" % rx.twice)
    if after:
        rep.add(min(after) > 33, "own gaps", "%d times one of its frames after another, %.1f us after the ACK at least; 34 due" % (len(after), min(after)))


def one(a, bench, access):
    station = "wiphy" if access == "openwifi" else "openwifi"
    d = os.path.join(os.path.abspath(a.work), access)
    os.makedirs(d, exist_ok=True)
    bench.generate(d, dict(channel=str(a.channel), metres="%.3f" % a.metres, ppm="%.3f" % a.ppm, limit_us=str(int(a.limit * 1000 + 100))))
    libs = [os.path.join(bench.nb, "lib", "sv2vhdl", "libarena.so"), STATION, os.path.join(os.path.abspath(a.work), "build", "obj", "libopenwifi_device.so")]
    cmd = bench.nvc + ["-r", "--ieee-warnings=off", "--load=" + ",".join(libs), "resolved_pair"]
    asks, answers = (access, station) if a.driver and access == "wiphy" else (station, access)
    rep, talk = wt.Report(), Talk(asks == access)
    path = os.path.join(d, "driver.sock")               # (its being there tells openwifi_device.cpp that a driver is)
    if os.path.exists(path):
        os.unlink(path)
    s, hosts = wt.Station(d, bytes.fromhex("0200000000ff"), verbose=a.verbose), {n: Host(d, n) for n in MAC}
    links = [s, *hosts.values()]
    beacon = max(a.beacon, 15) if a.driver else a.beacon        # (the least hostapd takes)
    if a.driver:
        hosts["openwifi"].run(lambda h: [h.wait(1e12) for _ in iter(int, 1)])          # nothing comes that way
        hosts["openwifi"] = low = Driver(d)
        links.append(low)
        low.run(on_driver, "ap" if access == "openwifi" else "client", low.me, wt.SSID.decode(), a.channel, beacon, None, a.driver, a.tools)
    if access == "wiphy" or not a.driver:
        hosts[access].run(wt.AccessPoint, beacon, a.channel, None, talk if asks == access else None)
    if station == "wiphy" or not a.driver:
        hosts[station].run(wt.Client, talk)
    s.run(listen, talk, a.limit * 1000)
    t0 = time.time()
    with open(os.path.join(d, "nvc.log"), "w") as f:
        rc = subprocess.run(cmd, cwd=d, env=dict(bench.env, WIFI_TESTER_DIR=d), stdout=f, stderr=subprocess.STDOUT).returncode
    for l in links:
        l.thread.join(5)
        if l.error:
            raise SystemExit("%s: %s" % (l.label, l.error))
    if rc:
        raise SystemExit("nvc ended with %d (%s/nvc.log)" % (rc, d))
    print("  %s is the access point, %s the station" % (SHOWN[access], SHOWN[station]))
    rep.add(talk.joined is not None, "joined", "never" if talk.joined is None else "%.1f ms after the start" % (talk.joined / 1e3))
    if talk.joined is not None:
        lost = [r for r, t in talk.back.items() if t is None]
        t = [x for x in talk.back.values() if x is not None]
        rep.add(not lost, "one by one", "%d of %d frames came back%s%s" % (len(t), len(talk.back), ", in %s us" % range_of(t, 0) if t else "", "; not at %s Mb/s" % ", ".join(map(str, lost)) if lost else ""))
        rep.add(talk.queued == QUEUE, "queue", "%d of %d frames of the %s's" % (talk.queued, QUEUE, "station" if talk.access else "access point"))
        rep.add(talk.returned == QUEUE, "both", "%d of %d frames came back while the %s was sending" % (talk.returned, QUEUE, "access point" if talk.access else "station"))
        judge(rep, s.heard, s.bad, asks, answers, hosts[asks], hosts[answers])
        judge(rep, s.heard, s.bad, answers, asks, hosts[answers], hosts[asks])
    broken = [r for r in s.heard if not r.fcs_ok]
    at = sorted([r.start for r in broken] + [t for t, _ in s.bad])
    rep.add(not at, "readable", "%d of %d frames%s" % (len(s.heard) - len(broken), len(s.heard) + len(s.bad), ", not those at %s us" % ", ".join("%.0f" % t for t in at[:8]) if at else ""))
    print("    (%.1f ms simulated in %.0f s; %s/tester.log, %s.log, wiphy.log)" % (s.now / 1e3, time.time() - t0, d, "driver" if a.driver else "openwifi"), flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("access", choices=("openwifi", "wiphy", "both"))
    ap.add_argument("--hw", required=True, help="openwifi-hw")
    ap.add_argument("--rx", required=True, help="openofdm_rx")
    ap.add_argument("--src", default=os.environ.get("WIPHY_SRC"))
    ap.add_argument("--host-pkg", default=os.environ.get("WIPHY_HOST_PKG"))
    ap.add_argument("--nvc-build", default=os.environ.get("NB"))
    ap.add_argument("--work", required=True)
    ap.add_argument("--keep", action="store_true", help="do not build the devices again")
    ap.add_argument("--metres", type=float, default=10.0)
    ap.add_argument("--ppm", type=float, default=0.0, help="openwifi's reference error")
    ap.add_argument("--channel", type=int, default=6)
    ap.add_argument("--beacon", type=int, default=3, help="beacon interval, units of 1.024 ms")
    ap.add_argument("--driver", metavar="KERNEL", help="openwifi with Linux and its own driver: a kernel of openwifi_linux.py build")
    ap.add_argument("--tools", help="with --driver: where hostapd, wpa_supplicant and iw are, if not in the usual places")
    ap.add_argument("--limit", type=float, help="ms of simulated time at most (60, with --driver 200)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    a.limit = a.limit or (200.0 if a.driver else 60.0)
    if not (a.src and a.host_pkg and a.nvc_build):
        raise SystemExit("needs --src, --host-pkg and --nvc-build (or WIPHY_SRC, WIPHY_HOST_PKG, NB)")
    if not os.path.exists(STATION):
        raise SystemExit("no %s: run make in %s" % (STATION, TESTER_DIR))
    bench = wiphy_arena.Arena(a)                    # (without --keep it empties the directory)
    if not a.keep:
        import wiphy_build
        wiphy_build.Build(a.src, bench.nb, bench.libs, std="2040").analyse("wlan", os.path.join(WIPHY, "wiphy_live_host.vhd"), relaxed=True)
        openwifi_build.build_device(a.hw, a.rx, os.path.join(bench.work, "build"))
    if a.access != "both":
        one(a, bench, a.access)
        return 0
    me = [sys.executable, "-B", os.path.abspath(__file__)] + [x for x in sys.argv[1:] if x not in ("both", "--keep")] + ["--keep"]
    runs = [subprocess.Popen(me + [p], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True) for p in ("openwifi", "wiphy")]
    bad = 0
    for r in runs:
        print(r.communicate()[0].rstrip(), flush=True)
        bad |= r.returncode
    return bad


if __name__ == "__main__":
    sys.exit(main())
