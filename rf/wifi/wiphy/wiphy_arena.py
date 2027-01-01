#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
wiphy_arena.py -- bladeRF-wiphy's complete modem (wlan_top) as stations in the Wi-Fi arena, in nvc's
--std=2040 spectral event-driven mode: each modem behind the AD9361 model (wiphy_radio.vhd) and an
antenna at a place of its own, the reference's station (../wifi_air_tester.vhd) at the origin, free
space between them.  The reference transmitter (../wifi_phy.py) makes the frames the reference's
station sends, and the reference receiver and MAC (../wifi_mac.py) judge what its antenna hears and
what the modems' DACs put out.  The bench is wiphy_arena_tb.vhd.

    wiphy_arena.py [options] ack | send | defer | pair | hidden | range | cfo | all

    ack     reference frames at every rate to a modem --dist metres away: what its host is handed, its
            acknowledgements as the reference's antenna hears them, their timing at the modem's antenna
    send    its host sends: a broadcast, a frame nobody answers, one the reference acknowledges; what of
            it the reference's antenna decodes
    defer   its host has frames while a frame from the reference is on the air, strong and weak: when
            its own goes out
    pair    two modems --dist apart, one sends to the other, which acknowledges
    hidden  two modems each side of the reference's station, in each other's reach and out of it: the
            second has a frame while the first's is on the air
    range   frames at 6 and at 54 Mb/s to the modem at each of --dists: where the link ends, and why
            (a second row of distances with gain after the ADC, which moves the level and not the
            signal against the noise)
    cfo     the modem's reference off by --ppms against the reference station's

    --src DIR         a bladeRF-wiphy checkout (WIPHY_SRC)
    --host-pkg FILE   fifo_readwrite_p.vhd of the bladeRF's hdl (WIPHY_HOST_PKG)
    --nvc-build DIR   an nvc build with the arena support (NB)
    --work DIR        where the libraries and the runs go
    --keep            do not rebuild the modem's libraries
    --fed             also with every station in a simulation of its own, sharing the arena: the same
                      scenario must give the same files

Times are in microseconds from the start of the simulation, at the place named with them; a sampling
instant of the 20 MS/s grid is an even clock of the modems' 40 MHz.  The standard's figures in the
report (sensitivities, carrier sense, intervals, frequency tolerance) are those of IEEE 802.11's OFDM
PHYs as remembered, not read off its text.
"""
import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
WIFI = os.path.dirname(HERE)
RF = os.path.dirname(WIFI)
sys.path.insert(0, WIFI)
sys.path.insert(0, HERE)
import wifi_mac
import wifi_phy
import wiphy_build
from wiphy_pair import (BROADCAST, DUT_MAC, OTHER, RATES, TESTER, US, Burst, Report, dac_bursts, host_packets, mac,
                        nominal_samples, to_dut, whole_frames)

SOURCES = [os.path.join(RF, "ad9361", "rf_spectrum_pkg.vhd"), os.path.join(RF, "ad9361", "ad9361_pkg.vhd"),
           os.path.join(WIFI, "wifi_air_pkg.vhd"), os.path.join(WIFI, "rf_spec_antenna_wifi.vhd"),
           os.path.join(WIFI, "wifi_air_tester.vhd"), os.path.join(HERE, "wiphy_radio.vhd"),
           os.path.join(HERE, "wiphy_arena_tb.vhd")]
TOP = "wiphy_arena"
BAND = "wifi20_td"                               # rf_air_wifi's arena_band (rf_spectrum_pkg.vhd)
C0 = 299792458.0
TX_LATENCY = 2 * 63                              # clocks from a modem's DAC word to the air (wiphy_radio: a block of 64)
CHANNEL_HZ = lambda ch: 2484e6 if ch == 14 else (2407e6 + 5e6 * ch if ch <= 13 else 5000e6 + 5e6 * ch)


def heard_clock(clock, metres):
    """The clock at which a receiver `metres` away first reads what was put on the air at `clock`: its
    first sampling instant (an even clock) after the path's delay (wifi_air_pkg).  The reference's
    samples are put on the air at even clocks; a modem's DAC words are mostly at odd ones, half a sample
    off everybody's sampling instants."""
    c = int(math.floor(clock + metres / C0 / 25e-9)) + 1
    return c + (c & 1)


def friis_db(metres, hz):
    return 20.0 * math.log10(4.0 * math.pi * metres * hz / C0)


def dbm(x):
    return 10.0 * math.log10(max(float(np.mean(np.abs(x) ** 2)), 1e-300) / 1e-3)


class Arena:
    """The build: the modem's libraries for --std=2040, and a directory per run with the bench, the
    resolver network nvc's plugin writes for it, and the run's files."""

    def __init__(self, a):
        self.a = a
        self.nb = a.nvc_build
        self.work = os.path.abspath(a.work)
        self.libs = os.path.join(self.work, "libs")
        self.nvc = [os.path.join(self.nb, "bin", "nvc"), "--std=2040", "-H", "1g", "-L", os.path.join(self.nb, "lib"), "-L", self.libs]
        with open(os.path.join(self.nb, "Makefile")) as fh:
            m = re.search(r"^abs_top_srcdir = (.*)$", fh.read(), re.M)
        self.sv = os.path.join(m.group(1), "lib", "sv2vhdl")
        self.env = dict(os.environ, NVC_NO_EVAL_ARENA="1")
        if not a.keep:
            shutil.rmtree(self.work, ignore_errors=True)
            b = wiphy_build.Build(a.src, self.nb, self.libs, std="2040")
            b.libraries(nuand=[a.host_pkg])
            b.modem()
            b.analyse("wlan", os.path.join(HERE, "wiphy_pair_tb.vhd"), relaxed=True)     # entity wiphy_host

    def sh(self, cwd, *cmd, env=None, nvc=True, ok=(0,)):
        full = (self.nvc if nvc else []) + list(cmd)
        r = subprocess.run(full, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                           env=dict(self.env, **(env or {})))
        if r.returncode not in ok:
            keep = [l for l in r.stdout.splitlines() if l.strip() and "metavalue" not in l and "numeric_std-body" not in l]
            raise SystemExit("%s\n%s\nfailed (rc %d) in %s" % (" ".join(full), "\n".join(keep[-30:]), r.returncode, cwd))
        return r.stdout

    def generate(self, d, generics):
        """Compile the bench in d, elaborate it with these generics and have the plugin write its resolver
        network; leaves resolved_wiphy_arena elaborated there."""
        shutil.rmtree(os.path.join(d, "gen"), ignore_errors=True)
        shutil.rmtree(os.path.join(d, "work"), ignore_errors=True)
        os.makedirs(os.path.join(d, "gen"))
        self.sh(d, "-a", *SOURCES)
        self.sh(d, "-e", TOP, *["-g%s=%s" % kv for kv in generics.items()])
        self.sh(d, "-r", "--stop-time=1fs", "--load=" + os.path.join(self.nb, "lib", "sv2vhdl", "libresolver.so"), TOP,
                env=dict(NVC_RESOLVER_DIR=os.path.join(d, "gen"), NVC_RCMODE="none", SV2VHDL_FORWARD_GENERICS="1",
                         PYTHONPATH=self.sv))
        gen = sorted(f for f in os.listdir(os.path.join(d, "gen")) if f.endswith(".vhd"))
        wrapper = [f for f in gen if f.endswith("_wrapper.vhd")]
        if not wrapper:
            raise SystemExit("the resolver plugin wrote no wrapper in %s/gen" % d)
        self.sh(d, "-a", *[os.path.join("gen", f) for f in gen if f not in wrapper], os.path.join("gen", wrapper[0]),
                "-e", "resolved_" + TOP)

    def run_cmd(self):
        return self.nvc + ["-r", "--load=" + os.path.join(self.nb, "lib", "sv2vhdl", "libarena.so"), "resolved_" + TOP]

    def federate(self, d, sims):
        """sims: name -> directory, each generated for its part.  Runs them together in one arena."""
        fed = {"arenas": {"lab": {"vlan": "rf-lab"}}, "bands": {BAND: "lab"},
               "simulations": [{"name": n, "cwd": sd, "gen": os.path.join(sd, "gen"), "cmd": self.run_cmd()}
                               for n, sd in sims.items()]}
        with open(os.path.join(d, "federation.json"), "w") as fh:
            json.dump(fed, fh, indent=1)
        logs = os.path.join(d, "logs")
        shutil.rmtree(logs, ignore_errors=True)
        self.sh(d, sys.executable, os.path.join(self.sv, "arena_ctl.py"), "run", "federation.json", "--logdir", logs, nvc=False)
        return {n: open(os.path.join(logs, n + ".log")).read() for n in sims}


def complaints(out):
    return [l for l in out.splitlines() if ("rror" in l or "atal" in l or "ailure" in l) and "End of Simulation" not in l]


class Heard:
    """A transmission as the reference's antenna heard it: c0, the clock of its first sample there."""

    def __init__(self, c0, x):
        self.c0, self.n = c0, len(x)
        self.dbm = dbm(x)
        rms = float(np.sqrt(np.mean(np.abs(x[:160]) ** 2))) or 1.0
        self.rx = wifi_phy.decode(np.concatenate((np.zeros(60), x / rms, np.zeros(240))))
        self.ok = self.rx.ok
        self.rate, self.psdu, self.evm = self.rx.rate, self.rx.psdu, self.rx.evm_db
        self.cfo = self.rx.cfo_hz
        self.frame = wifi_mac.Frame(self.psdu) if self.ok else None
        self.nominal = nominal_samples(self.rate, len(self.psdu)) if self.ok else self.n

    @property
    def start(self):
        return self.c0 / US

    def __repr__(self):
        if not self.ok:
            return "%9.2f  heard  %d samples at %.1f dBm, not decoded: %s" % (self.start, self.n, self.dbm, self.rx.why)
        return "%9.2f  heard  %2g Mb/s  %s  [%.1f dBm, EVM %.0f dB, carrier %+.1f kHz]" % (
            self.start, self.rate, self.frame, self.dbm, self.evm, self.cfo / 1e3)


class Scenario:
    """Stations, where they are, what the reference's station sends and what the hosts send."""

    def __init__(self, places=((10.0, 0.0),), ref_dbm=0.0, channel=6, ppm=None, gain_mode=2, rx_gain=73.0, tx_atten=0.0,
                 ant_dbi=0.0, dig_gain=0.0, lock_pulse=True):
        self.places = [tuple(map(float, p)) for p in places]
        self.stations = len(self.places)
        self.ref_dbm, self.channel = ref_dbm, channel
        self.hz = CHANNEL_HZ(channel)
        self.ppm = list(ppm or [0.0] * self.stations)
        self.gain_mode, self.rx_gain, self.tx_atten, self.ant_dbi = gain_mode, rx_gain, tx_atten, ant_dbi
        self.dig_gain, self.lock_pulse = dig_gain, lock_pulse
        self.injected = []               # (c0, samples in sqrt(W), rate, psdu, dBm)
        self.scripts = [[] for _ in range(self.stations)]

    @staticmethod
    def clk(t_us):
        return 2 * int(round(t_us * US / 2))

    def distance(self, s, other=None):
        ox, oy = (0.0, 0.0) if other is None else self.places[other]
        return math.hypot(self.places[s][0] - ox, self.places[s][1] - oy)

    def level(self, s, tx_dbm, other=None):
        """What a transmission of tx_dbm from the reference's station (or from station `other`) is at
        station s's antenna feed, dBm."""
        return tx_dbm + 2.0 * self.ant_dbi - friis_db(self.distance(s, other), self.hz)

    def inject(self, t_us, psdu, rate, ref_dbm=None):
        """A reference frame from the origin, its first sample on the air at t_us.  Returns the time its
        last symbol ends there."""
        p = self.ref_dbm if ref_dbm is None else ref_dbm
        x = wifi_phy.encode(psdu, rate).samples() * math.sqrt(1e-3 * 10.0 ** (p / 10.0))
        c0 = self.clk(t_us)
        self.injected.append((c0, x, rate, bytes(psdu), p))
        return (c0 + 2 * nominal_samples(rate, len(psdu))) / US

    def send(self, station, t_us, rate, frame, cookie=0):
        """Station's host hands its modem a frame (without the FCS) at t_us."""
        self.scripts[station].append((self.clk(t_us), RATES.index(rate), cookie, bytes(frame)))

    def generics(self, run_us, only=-1):
        g = dict(STATIONS=str(self.stations), only=str(only), channel=str(self.channel), gain_mode=str(self.gain_mode),
                 rx_gain="%.3f" % self.rx_gain, tx_atten="%.3f" % self.tx_atten, ant_dbi="%.3f" % self.ant_dbi,
                 dig_gain="%.3f" % self.dig_gain, lock_pulse="1" if self.lock_pulse else "0",
                 RUN_CLOCKS=str(int(run_us * US)))
        for s, (x, y) in enumerate(self.places):
            g["x%d" % s], g["y%d" % s], g["ppm%d" % s] = "%.6f" % x, "%.6f" % y, "%.6f" % self.ppm[s]
        return g

    def files(self, d, only=-1):
        """The run's input files in d (for the part `only` of a federation, or for all of it)."""
        os.makedirs(d, exist_ok=True)
        for s in range(self.stations):
            if only in (-1, s + 1):
                with open(os.path.join(d, "sta%d.script" % s), "w") as f:
                    for c, r, cookie, frame in sorted(self.scripts[s]):
                        f.write("%d %d %d %s\n" % (c, r, cookie, " ".join("%02X" % o for o in frame)))
        if only in (-1, 0):
            air = {}
            for c0, x, _, _, _ in self.injected:
                for k, v in enumerate(x):
                    air[c0 + 2 * k] = air.get(c0 + 2 * k, 0) + v
            with open(os.path.join(d, "tester.tx"), "w") as f:
                for c in sorted(air):
                    f.write("%d %.12e %.12e\n" % (c, air[c].real, air[c].imag))
        for n in ("tester.rx",) + tuple("sta%d.%s" % (s, e) for s in range(self.stations) for e in ("log", "air.log")):
            if os.path.exists(os.path.join(d, n)):
                os.remove(os.path.join(d, n))

    def outputs(self):
        return ["tester.rx"] + ["sta%d.%s" % (s, e) for s in range(self.stations) for e in ("log", "air.log")]

    def run(self, arena, run_us, name="run", fed=False):
        d = os.path.join(arena.work, name)
        self.files(d)
        arena.generate(d, self.generics(run_us))
        t0 = time.time()
        out = arena.sh(d, *arena.run_cmd()[len(arena.nvc):])
        took = time.time() - t0
        if complaints(out):
            raise SystemExit("simulation of %s:\n%s" % (name, "\n".join(complaints(out)[-25:])))
        res = Result(self, d, took, run_us)
        if fed:
            res.fed = self.run_fed(arena, run_us, name, d)
        return res

    def run_fed(self, arena, run_us, name, mono):
        """The same with the reference's station and every modem in a simulation of its own.  Returns
        (seconds, the files that differ from the one simulation's)."""
        top = os.path.join(arena.work, name + "_fed")
        shutil.rmtree(top, ignore_errors=True)
        os.makedirs(top)
        sims = {}
        for only in range(self.stations + 1):
            n = "ref" if only == 0 else "sta%d" % (only - 1)
            sims[n] = os.path.join(top, n)
            self.files(sims[n], only)
            arena.generate(sims[n], self.generics(run_us, only))
        t0 = time.time()
        logs = arena.federate(top, sims)
        took = time.time() - t0
        bad = [l for text in logs.values() for l in complaints(text)]
        if bad:
            raise SystemExit("federated %s:\n%s" % (name, "\n".join(bad[-25:])))
        differ = []
        for f in self.outputs():
            where = sims["ref"] if f.startswith("tester") else sims[f.split(".")[0]]
            a, b = os.path.join(mono, f), os.path.join(where, f)
            if not os.path.exists(b) or open(a).read() != open(b).read():
                differ.append(f)
        return took, differ


class Result:
    def __init__(self, sc, d, took, run_us):
        self.sc, self.dir, self.took, self.run_us = sc, d, took, run_us
        self.fed = None
        self.remarks = []
        self.ref = [Burst("ref", c0, x, known=(rate, psdu)) for c0, x, rate, psdu, _ in sc.injected]
        self.dac, self.gain, self.host, self.power = [], [], [], []
        for s in range(sc.stations):
            rows, gains, powers = [], [], []
            for l in open(os.path.join(d, "sta%d.air.log" % s)):
                t = l.split()
                if t[0] == "T":
                    rows.append((int(t[1]), int(t[2]), int(t[3])))
                elif t[0] == "G":
                    gains.append((int(t[1]), float(t[2])))
                elif t[0] == "P":
                    powers.append((int(t[1]), float(t[2])))
                elif t[0] == "#":
                    self.remarks.append("sta%d: %s" % (s, l[1:].strip()))
            self.dac.append(dac_bursts(s, rows))
            self.gain.append(gains)
            self.power.append(powers)
            self.host.append(host_packets(os.path.join(d, "sta%d.log" % s)))
        self.heard = []
        rows = []
        for l in open(os.path.join(d, "tester.rx")):
            if l.startswith("#"):
                self.remarks.append("ref: " + l[1:].strip())
                continue
            t = l.split()
            rows.append((int(t[0]), complex(float(t[1]), float(t[2]))))
        at = 0
        while at < len(rows):
            end = at
            while end + 1 < len(rows) and rows[end + 1][0] - rows[end][0] <= 4:
                end += 1
            self.heard.append(Heard(rows[at][0], np.array([v for _, v in rows[at:end + 1]])))
            at = end + 1
        self.bursts = sorted(self.ref + [b for per in self.dac for b in per], key=lambda b: b.c0)
        self.unclean = [r for r in self.remarks if not re.search(r"blocks without a stream 0, streams not closed 0", r)
                        and "stream" in r]

    def gain_at(self, s, clk):
        """Station s's receive gain at that clock, dB."""
        g = self.gain[s][0][1]
        for c, v in self.gain[s]:
            if c > clk:
                break
            g = v
        return g

    def tx_dbm(self, s, burst):
        """The level of station s's transmission at its antenna feed, dBm, as its radio wrote it down."""
        for c, v in self.power[s]:
            if c >= burst.c0:
                return v
        return float("nan")

    def dac_after(self, s, clk, within_us=400.0):
        """Station s's first transmission whose DAC starts after clock clk."""
        for b in self.dac[s]:
            if clk - 2 * US <= b.c0 <= clk + within_us * US:
                return b
        return None

    def heard_from(self, s, b):
        """What the reference's antenna heard of station s's transmission b: it is on the air the radio's
        latency after the DAC, and read at the reference's first sampling instant after the path.  A station
        whose reference is off counts its own clocks, and its radio takes 4 samples and 1 ns more."""
        ppm = self.sc.ppm[s]
        want = heard_clock(b.c0 / (1 + ppm * 1e-6) + TX_LATENCY + (8.04 if ppm else 0), self.sc.distance(s))
        for h in self.heard:
            if h.c0 == want:
                return h
        return None

    def timeline(self, limit=80):
        rows = [(b.c0, repr(b)) for b in self.ref]
        for s, per in enumerate(self.dac):
            rows += [(b.c0, repr(b).replace("sta %d" % s, "sta %d DAC" % s)) for b in per]
        rows += [(h.c0, repr(h)) for h in self.heard]
        for s, pk in enumerate(self.host):
            rows += [(p.clk, repr(p).replace("host:", "host %d:" % s)) for p in pk]
        rows.sort()
        return "\n".join("    " + r for _, r in rows[:limit])


def fed_line(rep, res, name):
    if res.fed is None:
        return
    took, differ = res.fed
    rep.add(not differ, name, "a simulation per station, one arena (%.0f s; the one simulation %.0f s): %s" % (
        took, res.took, "the same files" if not differ else "DIFFERENT: " + ", ".join(differ)))


def clean_line(rep, res, name="streams"):
    if res.unclean:
        rep.add(False, name, "the receivers lost track of the air: " + "; ".join(res.unclean))


# ------------------------------------------------------------------------------------------- scenarios
ADC_FS_DBM = 5.9                                 # CW at the chip's input that fills its ADC at 0 dB gain (ad9361_pkg)
BURST_RMS = math.sqrt(150000.0)                  # wlan_agc.vhd: a burst is on while the smoothed |sample|^2 is over 150000


def adc_rms(level_dbm, gain_db, dig_db=0.0):
    """rms of the ADC's words (full scale 2048) for a signal of that level at the antenna, at that gain."""
    return 2048.0 * 10.0 ** ((level_dbm - (ADC_FS_DBM - gain_db) + dig_db) / 20.0)


def floor_dbm(gain_db, dig_db=0.0):
    """The level at the antenna whose mean just reaches the modem's burst threshold at that gain."""
    return ADC_FS_DBM - gain_db - dig_db + 20.0 * math.log10(BURST_RMS / 2048.0)


def chip(res):
    """(full-scale tone, noise floor), dBm, of the modems' chip model, from its log."""
    for r in res.remarks:
        m = re.search(r"full-scale tone (\S+) dBm, noise floor (\S+) dBm", r)
        if m:
            return float(m.group(1)), float(m.group(2))
    return 7.5, -98.0


def from_ds_cases():
    """Frames that an access point sends (From DS: receiver, BSSID, source): one to the modem, which it
    has to acknowledge to the access point, and two of a BSS that bears the modem's own address, to
    another station and to all, which are not its to acknowledge."""
    return [("from an AP", wifi_mac.data(DUT_MAC, TESTER, OTHER, b"\x77" * 40, 44, from_ds=True, seq=26), 24, True),
            ("its BSS, another", wifi_mac.data(OTHER, TESTER, DUT_MAC, b"\x78" * 40, 44, from_ds=True, seq=27), 24, False),
            ("its BSS, to all", wifi_mac.data(BROADCAST, TESTER, DUT_MAC, b"\x79" * 40, 0, from_ds=True, seq=28), 24, False)]


def run_ack(arena, rep, a):
    sc = Scenario(places=((a.dist, 0.0),), ref_dbm=a.power, channel=a.channel, gain_mode=a.gain_mode, rx_gain=a.gain)
    t = 300.0
    cases = []
    for k, rate in enumerate(RATES):
        psdu = to_dut(100, seq=k + 1)
        cases.append(("ack %g" % rate, t, psdu, rate, True))
        t = sc.inject(t, psdu, rate) + 160.0
    extra = [("other address", wifi_mac.data(OTHER, TESTER, OTHER, b"\x55" * 40, 44, to_ds=True, seq=20), 24, False),
             ("broadcast", wifi_mac.data(BROADCAST, TESTER, DUT_MAC, b"\x66" * 40, 0, seq=21), 24, False),
             ("bad FCS", to_dut(100, seq=22)[:-1] + b"\x00", 24, False),
             ("long frame", to_dut(1536, seq=24), 54, True)] + from_ds_cases()
    for name, psdu, rate, expect in extra:
        cases.append((name, t, psdu, rate, expect))
        t = sc.inject(t, psdu, rate) + 160.0
    res = sc.run(arena, t + 100.0, "ack", fed=a.fed)
    if a.verbose:
        print(res.timeline())
    level = sc.level(0, a.power)
    print("      the modem %g m from the reference's station, channel %d (%.0f MHz): free space %.1f dB, %.1f dBm at its antenna; "
          "the path's %.1f ns are %d ns to its next sampling instant" % (
              a.dist, a.channel, sc.hz / 1e6, friis_db(a.dist, sc.hz), level, a.dist / C0 * 1e9, heard_clock(0, a.dist) * 25))
    delays, levels, evms, want, under = [], [], [], [], 0.0
    for name, t0, psdu, rate, expect in cases:
        b = next(x for x in res.ref if x.c0 == sc.clk(t0))
        end_there = heard_clock(b.c0, a.dist) + 2 * b.nominal    # the frame's end at the modem's antenna
        got = any(p.kind == 1 and p.octets == psdu for p in res.host[0])
        ack = res.dac_after(0, end_there, within_us=60.0)
        is_ack = ack is not None and ack.ok and ack.frame.name == "ACK" and ack.frame.addr1 == psdu[10:16]
        heard = res.heard_from(0, ack) if ack is not None else None
        gain = res.gain_at(0, end_there - 2 * US)
        if not expect and ack is not None:
            detail = ("SENT an ACK to %s" % mac(ack.frame.addr1)) if ack.ok and ack.frame.name == "ACK" else "SENT %r" % ack
        elif is_ack:
            delay = (ack.c0 + TX_LATENCY - end_there) / US
            detail = "ACK on the air %.2f us after the frame (its DAC %.2f us)" % (delay, (ack.c0 - end_there) / US)
            if heard is not None and heard.ok and heard.frame.name == "ACK":
                detail += "; heard at %.1f dBm, EVM %.0f dB" % (heard.dbm, heard.evm)
                levels.append(heard.dbm)
                evms.append(heard.evm)
                want.append(res.tx_dbm(0, ack) - friis_db(a.dist, sc.hz))
                under = -20.0 * math.log10(ack.rms / 2047.0)
            else:
                detail += "; NOT heard by the reference"
            delays.append(delay)
        elif ack is not None:
            detail = "sent something else: %r" % ack
        else:
            detail = "nothing sent"
        detail += "; host got the frame: %s; receive gain %.0f dB" % ("yes" if got else "no", gain)
        ok = (is_ack and heard is not None and heard.ok and got) if expect else (ack is None and got == (name != "bad FCS"))
        rep.add(ok, name, detail)
    if delays:
        rep.add(None, "ack timing", "acknowledgements are on the air %.2f to %.2f us after the frame, at the modem's antenna "
                "(16 us is the standard's; 3.15 us of it is this radio model's block of 64 samples)" % (min(delays), max(delays)))
    if levels:
        off = max(abs(l - w) for l, w in zip(levels, want))
        rep.add(off < 0.2, "ack level", "heard at %.1f to %.1f dBm, EVM %.0f to %.0f dB; the chip model puts them out at %.1f dBm "
                "(the modem's words are %.1f dB under the DAC's full scale), and the path leaves %.1f dBm" % (
                    min(levels), max(levels), max(evms), min(evms), sum(want) / len(want) + friis_db(a.dist, sc.hz),
                    under, sum(want) / len(want)))
    whole_frames(rep, res)
    clean_line(rep, res)
    fed_line(rep, res, "federated")
    return res


def range_rows(arena, a, dists, rates, dig_gain, tag, gain_mode=None):
    rows = []
    for dist in dists:
        sc = Scenario(places=((dist, 0.0),), ref_dbm=a.power, channel=a.channel, gain_mode=a.gain_mode if gain_mode is None else gain_mode,
                      rx_gain=a.gain, dig_gain=dig_gain)
        t = 300.0
        cases = []
        for k, rate in enumerate(rates):
            for n in range(a.frames):
                psdu = to_dut(100, seq=10 * k + n + 1)
                cases.append((t, psdu, rate))
                t = sc.inject(t, psdu, rate) + 160.0
        res = sc.run(arena, t + 100.0, "range%s_%g" % (tag, dist))
        out = {}
        for t0, psdu, rate in cases:
            b = next(x for x in res.ref if x.c0 == sc.clk(t0))
            end_there = heard_clock(b.c0, dist) + 2 * b.nominal
            got = any(p.kind == 1 and p.octets == psdu for p in res.host[0])
            ack = res.dac_after(0, end_there, within_us=60.0)
            heard = res.heard_from(0, ack) if ack is not None else None
            o = out.setdefault(rate, dict(got=0, acked=0, heard=0, gain=[]))
            o["got"] += got
            o["acked"] += ack is not None and ack.ok
            o["heard"] += heard is not None and heard.ok
            o["gain"].append(res.gain_at(0, end_there - 2 * US))
        rows.append((dist, sc.level(0, a.power), out, res))
    return rows


def range_table(rows, a, rates, dig_gain):
    noise = chip(rows[0][3])[1]
    print("      %9s %10s %7s %8s %9s  %s" % ("distance", "level dBm", "S/N dB", "gain dB", "ADC rms", "   ".join(
        "%g Mb/s: host/ACK/heard" % r for r in rates)))
    for dist, level, out, res in rows:
        g = sorted(set(round(x) for o in out.values() for x in o["gain"]))
        cells = ["%d / %d / %d of %d" % (out[r]["got"], out[r]["acked"], out[r]["heard"], a.frames) for r in rates]
        print("      %7g m %10.1f %7.1f %8s %9.0f  %s" % (dist, level, level - noise, "-".join("%d" % x for x in g),
                                                         adc_rms(level, min(g), dig_gain), "   ".join("%-23s" % c for c in cells)))


def edge(rows, rate, frames):
    """(the last level before the first loss, the first level with a loss, the first level with nothing),
    each (metres, dBm) or None, going outwards."""
    last = first_loss = none = None
    for d, l, out, _ in rows:
        if out[rate]["got"] == frames and first_loss is None:
            last = (d, l)
        elif first_loss is None:
            first_loss = (d, l)
        if out[rate]["got"] == 0 and none is None:
            none = (d, l)
    return last, first_loss, none


def run_range(arena, rep, a):
    rows = range_rows(arena, a, a.dists, (6, 54), 0.0, "")
    for dist, _, _, res in rows:
        if res.unclean:
            clean_line(rep, res, "streams %g m" % dist)
    noise = chip(rows[0][3])[1]
    gmax = max(g for _, _, out, _ in rows for o in out.values() for g in o["gain"])
    print("      a 100-octet frame at %g dBm from the origin, %d at each rate; isotropic antennas, channel %d; the modem's receive "
          "gain: %s" % (a.power, a.frames, a.channel, ("fixed", "slow attack", "fast attack")[a.gain_mode]))
    range_table(rows, a, (6, 54), 0.0)
    ends = {}
    for r, need in ((6, -82.0), (54, -65.0)):
        last, first_loss, none = edge(rows, r, a.frames)
        ends[r] = last
        if last is None:
            rep.add(False, "range %g" % r, "frames are lost at the nearest distance tried")
            continue
        detail = "every frame reaches the host down to %.1f dBm (%g m)" % (last[1], last[0])
        if none is not None:
            detail += ", none at %.1f dBm (%g m)" % (none[1], none[0])
        detail += "; the standard asks for %g dBm" % need
        # the levels are this chip model's: within 3 dB of the standard's is not called either way
        rep.add(True if last[1] <= need else (None if last[1] <= need + 3.0 else False), "range %g" % r, detail)
    rep.add(None, "floor", "the modem gives a frame up when its smoothed power at the ADC falls to 150000 (%.0f rms; wlan_agc.vhd, "
            "wlan_rx_controller.vhd); at the chip's full gain (%.1f dB) a frame of %.1f dBm has that for its mean, %.1f dB over the "
            "noise (%.1f dBm in 20 MHz)" % (BURST_RMS, gmax, floor_dbm(gmax), floor_dbm(gmax) - noise, noise))
    # the same receiver at full gain with gain after the ADC: the level moves, the signal against the noise does not
    far = range_rows(arena, a, a.far, (6,), a.dig_gain, "_dig", gain_mode=0)
    print("      6 Mb/s with the gain fixed at full and %g dB more after the ADC (the signal against the noise is as before):" % a.dig_gain)
    range_table(far, a, (6,), a.dig_gain)
    last, first_loss, none = edge(far, 6, a.frames)
    if last is not None and ends[6] is not None:
        detail = "with %g dB after the ADC every 6 Mb/s frame reaches the host down to %.1f dBm (%g m, %.1f dB over the noise)" % (
            a.dig_gain, last[1], last[0], last[1] - noise)
        if first_loss is not None:
            detail += "; beyond that: " + ", ".join("%d of %d at %.1f dBm" % (out[6]["got"], a.frames, l)
                                                   for d, l, out, _ in far if d >= first_loss[0])
        detail += ".  The threshold, not the noise, ends the link without it: %.0f dB sooner" % (ends[6][1] - last[1])
        rep.add(None, "floor cause", detail)
    else:
        rep.add(None, "floor cause", "with %g dB after the ADC frames are lost at the nearest distance tried" % a.dig_gain)
    return rows


def run_pair(arena, rep, a):
    sc = Scenario(places=((1.0, 0.0), (1.0 + a.dist, 0.0)), channel=a.channel, gain_mode=a.gain_mode, rx_gain=a.gain)
    f = wifi_mac.data(DUT_MAC, DUT_MAC, DUT_MAC, bytes(range(80)), 44, seq=9)[:-4]
    sc.send(0, 300.0, 36, f, cookie=7)
    res = sc.run(arena, 1300.0, "pair", fed=a.fed)
    if a.verbose:
        print(res.timeline())
    sent = [b for b in res.dac[0] if b.ok and b.psdu[2:-4] == f[2:]]
    acks = [b for b in res.dac[1] if b.ok and b.frame.name == "ACK"]
    st = [p for p in res.host[0] if p.kind in (2, 3)]
    got = [p for p in res.host[1] if p.kind == 1 and p.octets[:-4] == f]
    detail = "two modems %g m apart: sent %d time(s); the other acknowledged %d time(s)" % (a.dist, len(sent), len(acks))
    if sent and acks:
        end_there = heard_clock(sent[0].c0 + TX_LATENCY, a.dist) + 2 * sent[0].nominal
        ack_back = heard_clock(acks[0].c0 + TX_LATENCY, a.dist)
        detail += ", on the air %.2f us after the frame at its antenna" % ((acks[0].c0 + TX_LATENCY - end_there) / US)
        detail += "; gains %.0f and %.0f dB" % (res.gain_at(1, end_there - 2 * US), res.gain_at(0, ack_back + 2 * acks[0].nominal - 2 * US))
    detail += "; the other's host got the frame: %s; sender's host told: %s" % (
        "yes" if got else "NO", ", ".join({2: "acknowledged", 3: "no acknowledgement"}[p.kind] for p in st) or "nothing")
    rep.add(len(sent) == 1 and len(acks) == 1 and bool(got) and len(st) == 1 and st[0].kind == 2, "pair", detail)
    heard = [h for h in res.heard if h.ok]
    rep.add(None, "overheard", "the reference's antenna, 1 m from the sender, decodes %d of the %d transmissions: %s" % (
        len(heard), len(res.heard), "; ".join("%s at %.1f dBm" % (h.frame.name, h.dbm) for h in heard)))
    clean_line(rep, res)
    fed_line(rep, res, "federated")
    return res


def same(b, f):
    """A transmission is the frame f (which has no FCS), retry bit apart."""
    return b.ok and b.psdu[:1] == f[:1] and b.psdu[2:-4] == f[2:] and (b.psdu[1] & ~0x08) == f[1]


def run_send(arena, rep, a):
    def scenario():
        sc = Scenario(places=((a.dist, 0.0),), ref_dbm=a.power, channel=a.channel, gain_mode=a.gain_mode, rx_gain=a.gain)
        bc = wifi_mac.data(BROADCAST, DUT_MAC, DUT_MAC, b"hello, everybody" * 3, 0, from_ds=True, seq=1)[:-4]
        uni = wifi_mac.data(TESTER, DUT_MAC, DUT_MAC, bytes(range(60)), 44, from_ds=True, seq=2)[:-4]
        uni2 = wifi_mac.data(TESTER, DUT_MAC, DUT_MAC, bytes(range(100, 172)), 44, from_ds=True, seq=3)[:-4]
        sc.send(0, 300.0, 12, bc, cookie=11)
        sc.send(0, 900.0, 24, uni, cookie=22)
        sc.send(0, 2600.0, 36, uni2, cookie=33)
        return sc, bc, uni, uni2
    # pass 1: nobody answers
    sc, bc, uni, uni2 = scenario()
    res = sc.run(arena, 3600.0, "send1")
    if a.verbose:
        print(res.timeline())
    mine = res.dac[0]
    b_bc = [b for b in mine if b.ok and b.psdu[:-4] == bc]
    rep.add(len(b_bc) == 1 and b_bc[0].frame.fcs_ok and b_bc[0].rate == 12, "broadcast",
            "sent %d time(s)%s" % (len(b_bc), (", at %g Mb/s, FCS right, on the air %.2f us after its host gave it" % (
                b_bc[0].rate, (b_bc[0].c0 + TX_LATENCY) / US - 300.0)) if b_bc else ""))
    tries = [b for b in mine if same(b, uni)]
    st = [p for p in res.host[0] if p.kind in (2, 3) and p.cookie == 22]
    detail = "%d transmission(s)" % len(tries)
    if tries:
        detail += ": " + ", then ".join("%g Mb/s%s" % (b.rate, " (retry bit)" if b.psdu[1] & 0x08 else "") for b in tries)
    detail += "; host told: %s" % (", ".join({2: "acknowledged", 3: "no acknowledgement"}[p.kind] for p in st) or "nothing")
    rep.add(len(tries) >= 2 and all(b.psdu[1] & 0x08 for b in tries[1:]) and not (tries[0].psdu[1] & 0x08)
            and len(st) == 1 and st[0].kind == 3, "no answer", detail)
    pairs = [(b, res.heard_from(0, b)) for b in mine if b.ok]
    good = [(b, h) for b, h in pairs if h is not None and h.ok and h.psdu == b.psdu]
    detail = "the reference's antenna, %g m away, decodes %d of the modem's %d transmissions as sent" % (a.dist, len(good), len(pairs))
    if good:
        off = max(abs(h.dbm - (res.tx_dbm(0, b) - friis_db(a.dist, sc.hz))) for b, h in good)
        full = [h.evm for b, h in good if b.nominal - b.n < 40]
        short = [h.evm for b, h in good if b.nominal - b.n >= 40]
        detail += ": %.1f to %.1f dBm (within %.1f dB of what the chip model puts out, less the path)" % (
            min(h.dbm for _, h in good), max(h.dbm for _, h in good), off)
        if full:
            detail += ", EVM %.0f to %.0f dB" % (max(full), min(full))
        if short:
            detail += " (%.0f dB for the %d that are a symbol short: silence is where their last symbol should be)" % (max(short), len(short))
    rep.add(len(good) == len(pairs) and bool(pairs), "on the air", detail)
    whole_frames(rep, res)
    clean_line(rep, res)
    # pass 2: the third frame acknowledged, 16 us after the reference's antenna has heard the end of it
    third = [b for b in mine if same(b, uni2)]
    if not third:
        rep.add(False, "answered", "the frame was not sent in the first pass")
        return res
    sc2, _, _, _ = scenario()
    end_there = third[0].c0 + TX_LATENCY + 2 * third[0].nominal                           # its end at the modem's antenna
    end_here = (heard_clock(third[0].c0 + TX_LATENCY, a.dist) + 2 * third[0].nominal) / US  # ... and at the reference's
    sc2.inject(end_here + 16.0, wifi_mac.ack(DUT_MAC), 24)
    back = heard_clock(sc2.clk(end_here + 16.0), a.dist)
    res2 = sc2.run(arena, 3600.0, "send2", fed=a.fed)
    if a.verbose:
        print(res2.timeline())
    tries2 = [b for b in res2.dac[0] if same(b, uni2)]
    st2 = [p for p in res2.host[0] if p.kind in (2, 3) and p.cookie == 33]
    rep.add(len(tries2) == 1 and len(st2) == 1 and st2[0].kind == 2, "answered",
            "acknowledged by the reference 16 us after it heard the frame end (%.2f us after the end at the modem's antenna): "
            "sent %d time(s); host told: %s" % ((back - end_there) / US, len(tries2),
                                               ", ".join({2: "acknowledged", 3: "no acknowledgement"}[p.kind] for p in st2) or "nothing"))
    clean_line(rep, res2)
    fed_line(rep, res2, "federated")
    return res2


def sc_level(a):
    """The level of the reference's transmissions at the modem's antenna, dBm."""
    return a.power - friis_db(a.dist, CHANNEL_HZ(a.channel))


def run_defer(arena, rep, a):
    f1 = wifi_mac.data(BROADCAST, DUT_MAC, DUT_MAC, b"\x11" * 40, 0, from_ds=True, seq=5)[:-4]
    f2 = wifi_mac.data(BROADCAST, DUT_MAC, DUT_MAC, b"\x22" * 40, 0, from_ds=True, seq=6)[:-4]
    f3 = wifi_mac.data(BROADCAST, DUT_MAC, DUT_MAC, b"\x33" * 40, 0, from_ds=True, seq=7)[:-4]
    busy = to_dut(400, seq=1, to=OTHER)                        # 6 Mb/s: over half a millisecond

    def scenario(level, name, three):
        """The busy frame at `level` dBm at the modem's antenna; frames handed over while it is on."""
        sc = Scenario(places=((a.dist, 0.0),), ref_dbm=level + friis_db(a.dist, CHANNEL_HZ(a.channel)), channel=a.channel,
                      gain_mode=a.gain_mode, rx_gain=a.gain)
        end = sc.inject(300.0, busy, 6)
        sc.send(0, 450.0, 24, f1, cookie=1)                    # while the air is busy
        if three:
            sc.send(0, 450.0, 24, f2, cookie=2)                # and a second behind it
            sc.send(0, end + 700.0, 24, f3, cookie=3)          # when it has long been idle
        res = sc.run(arena, end + (1100.0 if three else 300.0), name)
        if a.verbose:
            print(res.timeline())
        return sc, res, heard_clock(sc.clk(300.0), a.dist) + 2 * nominal_samples(6, len(busy)), end

    sc, res, end_there, end = scenario(sc_level(a), "defer", True)
    mine = [b for b in res.dac[0] if b.ok]
    b1 = [b for b in mine if b.psdu[:-4] == f1]
    b2 = [b for b in mine if b.psdu[:-4] == f2]
    b3 = [b for b in mine if b.psdu[:-4] == f3]
    if b1:
        gap = (b1[0].c0 + TX_LATENCY - end_there) / US
        rep.add(gap >= 34.0 - 0.9, "defer", "a frame handed over while the air was busy (%.1f dBm) is on the air %.2f us after the busy frame "
                "ends at the modem's antenna (its DAC %.2f us; DIFS is 34 us, and a backoff of 0 to 15 slots of 9 us follows it)" % (
                    sc_level(a), gap, (b1[0].c0 - end_there) / US))
    else:
        rep.add(False, "defer", "the frame was not sent")
    if b1 and b2:
        gap = (b2[0].c0 - (b1[0].c0 + 2 * b1[0].nominal)) / US
        rep.add(gap >= 34.0 - 0.9, "own next", "its next frame starts %.2f us after its own (DIFS and a backoff: 34 us at least)" % gap)
    if b3:
        rep.add(None, "idle access", "a frame handed over on idle air is on it %.2f us later" % (
            (b3[0].c0 + TX_LATENCY) / US - (end + 700.0)))
    clean_line(rep, res)
    # how weak a busy frame it still waits for
    noise = chip(res)[1]
    rows = []
    for level in a.cca:
        sc, res, end_there, end = scenario(level, "defer_%g" % level, False)
        b1 = [b for b in res.dac[0] if b.ok and b.psdu[:-4] == f1]
        rows.append((level, (b1[0].c0 + TX_LATENCY - end_there) / US if b1 else None))
        clean_line(rep, res, "streams %g dBm" % level)
    waited = [l for l, g in rows if g is not None and g > 0]
    detail = "; ".join("at %g dBm (%.0f dB over the noise) %s" % (
        l, l - noise, "not sent" if g is None else ("it waits: on the air %.1f us after the busy frame" % g if g > 0
                                                    else "it does not wait: on the air %.1f us before the busy frame ends" % -g)) for l, g in rows)
    ok = all(l in waited for l, g in rows if l >= -82.0)
    rep.add(ok, "carrier sense", detail + " (the standard's level for it is -82 dBm; -76 dBm at 2.4 GHz in its older editions)")
    return res


def run_hidden(arena, rep, a):
    # (no DS bits: the modems have one address between them, and each acknowledges a From DS frame whose
    # BSSID is that address, the other's broadcasts too)
    f0 = wifi_mac.data(BROADCAST, DUT_MAC, DUT_MAC, b"\x41" * 172, 0, seq=1)[:-4]
    f1 = wifi_mac.data(BROADCAST, DUT_MAC, DUT_MAC, b"\x42" * 172, 0, seq=2)[:-4]
    for d, name in ((a.hidden[0], "in reach"), (a.hidden[1], "hidden")):
        sc = Scenario(places=((-d, 0.0), (d, 0.0)), channel=a.channel, gain_mode=a.gain_mode, rx_gain=a.gain)
        sc.send(0, 300.0, 24, f0, cookie=1)
        sc.send(1, 340.0, 24, f1, cookie=2)                    # while the first is on the air
        res = sc.run(arena, 1000.0, "hidden_%g" % d, fed=a.fed and name == "hidden")
        if a.verbose:
            print(res.timeline())
        b0 = [b for b in res.dac[0] if b.ok and b.psdu[:-4] == f0]
        b1 = [b for b in res.dac[1] if b.ok and b.psdu[:-4] == f1]
        if not (b0 and b1):
            rep.add(False, name, "a station did not send its frame")
            continue
        between = res.tx_dbm(0, b0[0]) - friis_db(2 * d, sc.hz)
        start0_at1 = heard_clock(b0[0].c0 + TX_LATENCY, 2 * d)       # the first frame at the second station's antenna
        end0_at1 = start0_at1 + 2 * b0[0].nominal
        start1 = b1[0].c0 + TX_LATENCY
        whole = [h for h in res.heard if h.ok and h.frame.fcs_ok and h.psdu[:-4] in (f0, f1)]
        detail = "two modems %g m each side of the reference's station, %g m apart, hear each other at %.1f dBm (%.1f dB over the noise)" % (
            d, 2 * d, between, between - chip(res)[1])
        if start1 >= end0_at1:
            detail += ": the second waits, and is on the air %.1f us after the first ends at its antenna" % ((start1 - end0_at1) / US)
        else:
            detail += ": the second does not wait: on the air %.1f us after the first begins there, the two overlap for %.1f us" % (
                (start1 - start0_at1) / US, (end0_at1 - start1) / US)
        detail += "; the reference's antenna decodes %d of the 2 frames" % len(whole)
        if name == "in reach":
            rep.add(start1 >= end0_at1 and len(whole) == 2, name, detail)
        else:
            rep.add(None if between < -82.0 else start1 >= end0_at1, name, detail + " (under -82 dBm the standard asks for no carrier sense)")
        clean_line(rep, res, "streams " + name)
        fed_line(rep, res, "federated")
    return res


def run_cfo(arena, rep, a):
    tolerance = 25.0 if a.channel <= 14 else 20.0              # each station's, ppm: ERP-OFDM at 2.4 GHz, OFDM at 5 GHz
    rows = []
    for ppm in a.ppms:
        sc = Scenario(places=((a.dist, 0.0),), ref_dbm=a.power, channel=a.channel, ppm=[ppm], gain_mode=a.gain_mode, rx_gain=a.gain)
        t = 300.0
        cases = []
        for k, rate in enumerate((6, 54)):
            for n in range(2):
                psdu = to_dut(100, seq=10 * k + n + 1)
                cases.append((t, psdu, rate))
                t = sc.inject(t, psdu, rate) + 160.0
        res = sc.run(arena, t + 100.0, "cfo_%g" % ppm, fed=a.fed)
        got = {6: 0, 54: 0}
        seen, acks = [], 0
        for t0, psdu, rate in cases:
            b = next(x for x in res.ref if x.c0 == sc.clk(t0))
            end_there = heard_clock(b.c0, a.dist) + 2 * b.nominal
            got[rate] += any(p.kind == 1 and p.octets == psdu for p in res.host[0])
            ack = res.dac_after(0, end_there, within_us=60.0)
            heard = res.heard_from(0, ack) if ack is not None else None
            acks += ack is not None
            if heard is not None and heard.ok:
                seen.append(heard.cfo)
        rows.append((ppm, got, seen, acks))
        clean_line(rep, res, "streams %g ppm" % ppm)
        fed_line(rep, res, "federated %g ppm" % ppm)
    hz = CHANNEL_HZ(a.channel)
    print("      the modem's reference off by so much against the reference station's, %g m apart; 2 frames at each rate" % a.dist)
    print("      %8s %10s  %-14s %-14s %s" % ("ppm", "kHz", "6 Mb/s: host", "54 Mb/s: host", "its ACKs as the reference measures their carrier"))
    for ppm, got, seen, _ in rows:
        print("      %8g %10.1f  %-14s %-14s %s" % (ppm, ppm * hz / 1e9, "%d of 2" % got[6], "%d of 2" % got[54],
                                                    ("%d heard, %+.1f kHz" % (len(seen), sum(seen) / len(seen) / 1e3)) if seen else "none heard"))
    ok = all(got[6] == 2 and got[54] == 2 and len(seen) == acks == 4 for ppm, got, seen, acks in rows if abs(ppm) <= 2 * tolerance)
    beyond = [ppm for ppm, got, _, _ in rows if abs(ppm) > 2 * tolerance and (got[6] < 2 or got[54] < 2)]
    worst = max([abs(sum(seen) / len(seen) - ppm * hz / 1e6) for ppm, _, seen, _ in rows if seen], default=0.0)
    rep.add(ok, "carrier offset", "every frame reaches the host, and every ACK the reference, with the carriers up to %g ppm apart (two stations each %g ppm off, the "
            "standard's tolerance in this band)%s; the reference measures the modem's own carrier within %.1f kHz of where its error "
            "puts it" % (2 * tolerance, tolerance, "" if ok else ": NOT so", worst / 1e3)
            + ("; frames are lost at %s ppm" % ", ".join("%g" % p for p in beyond) if beyond else ""))
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=("ack", "send", "defer", "pair", "hidden", "range", "cfo", "all"))
    ap.add_argument("--src", default=os.environ.get("WIPHY_SRC"))
    ap.add_argument("--host-pkg", default=os.environ.get("WIPHY_HOST_PKG"))
    ap.add_argument("--nvc-build", default=os.environ.get("NB"))
    ap.add_argument("--work", required=True)
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--fed", action="store_true")
    ap.add_argument("--dist", type=float, default=10.0, help="metres between the two ends (ack, send, defer, pair, cfo)")
    ap.add_argument("--dists", type=float, nargs="+", default=[10.0, 30.0, 60.0, 80.0, 100.0, 105.0, 115.0, 130.0, 200.0], help="range: the distances")
    ap.add_argument("--far", type=float, nargs="+", default=[130.0, 200.0, 300.0, 400.0, 450.0, 500.0, 600.0],
                    help="range: the distances for the row with --dig-gain")
    ap.add_argument("--dig-gain", type=float, default=14.0, help="range: gain after the ADC for the second row of distances, dB")
    ap.add_argument("--frames", type=int, default=5, help="range: frames at each rate and distance")
    ap.add_argument("--cca", type=float, nargs="+", default=[-79.0, -83.0, -85.0], help="defer: levels of a busy frame to try, dBm at the modem")
    ap.add_argument("--hidden", type=float, nargs=2, default=[20.0, 60.0], help="hidden: metres each side of the origin, in reach and not")
    ap.add_argument("--ppms", type=float, nargs="+", default=[0.0, 25.0, 50.0, -50.0, 80.0], help="cfo: the modem's reference errors")
    ap.add_argument("--power", type=float, default=0.0, help="the reference station's transmit power, dBm")
    ap.add_argument("--channel", type=int, default=6)
    ap.add_argument("--gain-mode", type=int, default=2, choices=(0, 1, 2), help="the modems' receive gain: 0 fixed (--gain), 1 slow attack, 2 fast attack")
    ap.add_argument("--gain", type=float, default=73.0)
    ap.add_argument("-v", "--verbose", action="store_true", help="the timeline of every run")
    a = ap.parse_args()
    if not (a.src and a.host_pkg and a.nvc_build):
        raise SystemExit("needs --src, --host-pkg and --nvc-build (or WIPHY_SRC, WIPHY_HOST_PKG, NB)")
    arena = Arena(a)
    rep = Report()
    for name, fn in (("ack", run_ack), ("send", run_send), ("defer", run_defer), ("pair", run_pair), ("hidden", run_hidden),
                     ("range", run_range), ("cfo", run_cfo)):
        if a.what in (name, "all"):
            t0 = time.time()
            print("    " + name)
            fn(arena, rep, a)
            print("      (%s: %.0f s)" % (name, time.time() - t0))
    print("%d check(s) failed" % rep.failed if rep.failed else "all checks passed")
    return 1 if rep.failed else 0


if __name__ == "__main__":
    sys.exit(main())
