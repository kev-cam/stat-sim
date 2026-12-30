#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
wifi_air_check.py -- the Wi-Fi arena (rf_air_wifi, wifi_air_pkg.vhd) against free space, sample by sample.

Three to five ideal stations (tb_wifi_air.vhd) send streams of random samples that overlap in time,
from places whose paths differ; every sample each of them hears is compared with the sum of the
others' samples, each scaled by lambda / (4 pi d), turned by its carrier's phase over the path, moved
to the listener's channel and delayed by the path (it counts from the listener's next sampling
instant).  With --fed the same is run with a simulation per station, sharing the arena, which must
write the same files.

    wifi_air_check.py --nvc-build DIR (or NB) --work DIR [--fed] [-v]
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
RF = os.path.dirname(HERE)
SOURCES = [os.path.join(RF, "ad9361", "rf_spectrum_pkg.vhd"), os.path.join(HERE, "wifi_air_pkg.vhd"),
           os.path.join(HERE, "rf_spec_antenna_wifi.vhd"), os.path.join(HERE, "wifi_air_tester.vhd"),
           os.path.join(HERE, "tb_wifi_air.vhd")]
TOP = "wifi_air_check"
BAND = "wifi20_td"
C0 = 299792458.0
TS_FS = 50000000                                 # a sample, fs


def channel_hz(ch):
    return 2484e6 if ch == 14 else (2407e6 + 5e6 * ch if ch <= 13 else 5000e6 + 5e6 * ch)


class Tool:
    def __init__(self, nb, work):
        self.nb, self.work = nb, os.path.abspath(work)
        self.nvc = [os.path.join(nb, "bin", "nvc"), "--std=2040", "-H", "256m", "-L", os.path.join(nb, "lib")]
        with open(os.path.join(nb, "Makefile")) as fh:
            m = re.search(r"^abs_top_srcdir = (.*)$", fh.read(), re.M)
        self.sv = os.path.join(m.group(1), "lib", "sv2vhdl")
        self.env = dict(os.environ, NVC_NO_EVAL_ARENA="1")

    def sh(self, cwd, *cmd, env=None, nvc=True):
        full = (self.nvc if nvc else []) + list(cmd)
        r = subprocess.run(full, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                           env=dict(self.env, **(env or {})))
        if r.returncode != 0:
            raise SystemExit("%s\n%s\nfailed (rc %d) in %s" % (" ".join(full), r.stdout[-4000:], r.returncode, cwd))
        return r.stdout

    def generate(self, d, generics):
        shutil.rmtree(os.path.join(d, "gen"), ignore_errors=True)
        shutil.rmtree(os.path.join(d, "work"), ignore_errors=True)
        os.makedirs(os.path.join(d, "gen"))
        self.sh(d, "-a", *SOURCES)
        # NVC_JIT_THRESHOLD=0: nvc (42a95e2b2) may hang if it compiles a function to machine code while a design is elaborated
        self.sh(d, "-e", TOP, *["-g%s=%s" % kv for kv in generics.items()], env=dict(NVC_JIT_THRESHOLD="0"))
        self.sh(d, "-r", "--stop-time=1fs", "--load=" + os.path.join(self.nb, "lib", "sv2vhdl", "libresolver.so"), TOP,
                env=dict(NVC_RESOLVER_DIR=os.path.join(d, "gen"), NVC_RCMODE="none", SV2VHDL_FORWARD_GENERICS="1",
                         PYTHONPATH=self.sv))
        gen = sorted(f for f in os.listdir(os.path.join(d, "gen")) if f.endswith(".vhd"))
        wrapper = [f for f in gen if f.endswith("_wrapper.vhd")]
        self.sh(d, "-a", *[os.path.join("gen", f) for f in gen if f not in wrapper], os.path.join("gen", wrapper[0]),
                "-e", "resolved_" + TOP, env=dict(NVC_JIT_THRESHOLD="0"))

    def run_cmd(self):
        return self.nvc + ["-r", "--load=" + os.path.join(self.nb, "lib", "sv2vhdl", "libarena.so"), "resolved_" + TOP]


class Case:
    def __init__(self, name, places, sends, channels=None, run_us=400.0):
        """places: where the stations are (three to five).  sends: (station, first clock, number of
        samples, amplitude)."""
        self.name, self.places, self.run_us = name, places, run_us
        self.n = len(places)
        self.channels = channels or (6,) * self.n
        rng = np.random.default_rng(sum(map(ord, name)))
        self.tx = {k: [] for k in range(self.n)}
        for sta, c0, n, amp in sends:
            x = amp * (rng.standard_normal(n) + 1j * rng.standard_normal(n)) / math.sqrt(2.0)
            self.tx[sta].append((c0, x))

    def generics(self, only=-1):
        g = dict(n=str(self.n), only=str(only), run_time="%dns" % round(self.run_us * 1000))
        for k, (x, y) in enumerate(self.places):
            g["x%d" % k], g["y%d" % k], g["ch%d" % k] = "%.9f" % x, "%.9f" % y, str(self.channels[k])
        return g

    def files(self, d, only=-1):
        os.makedirs(d, exist_ok=True)
        for k in range(self.n):
            if only in (-1, k):
                with open(os.path.join(d, "a%d.tx" % k), "w") as f:
                    for c0, x in sorted(self.tx[k], key=lambda t: t[0]):
                        for n, v in enumerate(x):
                            f.write("%d %.17e %.17e\n" % (c0 + 2 * n, v.real, v.imag))
                rx = os.path.join(d, "a%d.rx" % k)
                if os.path.exists(rx):
                    os.remove(rx)

    def expected(self, i, slack=0):
        """What station i hears: clock -> sample.  slack: added to the whole samples of a path whose
        delay is within 2 fs of a sample (the simulator rounds it one way or the other)."""
        out = {}
        for k in range(self.n):
            if k == i:
                continue
            d = math.hypot(self.places[k][0] - self.places[i][0], self.places[k][1] - self.places[i][1])
            fk, fi = channel_hz(self.channels[k]), channel_hz(self.channels[i])
            delay_fs = d / C0 * 1e15
            whole = int(math.floor(delay_fs / TS_FS)) + 1
            if abs(delay_fs / TS_FS - round(delay_fs / TS_FS)) * TS_FS < 2.0:
                whole = int(round(delay_fs / TS_FS)) + slack
            g = C0 / (4.0 * math.pi * d * fk) * np.exp(-2j * math.pi * ((fk * d / C0) % 1.0))
            eps = (fk - fi) / 312.5e3                    # lines the sender is off the listener's carrier
            origin = None
            end = None
            for c0, x in sorted(self.tx[k], key=lambda t: t[0]):
                # a sender's blocks run on from its first sample until one of them is empty: a
                # transmission that starts less than a block after the run before it is part of that run
                if origin is None or c0 >= end + 128:
                    origin = c0
                end = origin + 128 * ((c0 + 2 * len(x) - origin + 127) // 128)
                for n, v in enumerate(x):
                    c = c0 + 2 * n
                    # 10 MHz or more off: outside the listener's grid
                    turn = np.exp(2j * math.pi * eps * (((c - origin) // 2) % 64) / 64.0) if abs(eps) < 32 else 0.0
                    out[c + 2 * whole] = out.get(c + 2 * whole, 0) + g * v * turn
        return out


def heard(path):
    out, remark = {}, ""
    for l in open(path):
        if l.startswith("#"):
            remark = l[1:].strip()
            continue
        t = l.split()
        out[int(t[0])] = complex(float(t[1]), float(t[2]))
    return out, remark


def compare(case, d, verbose):
    """Returns (worst error relative to the largest sample heard, samples compared, what is wrong)."""
    worst, count, wrong = 0.0, 0, []
    for i in range(case.n):
        got, remark = heard(os.path.join(d, "a%d.rx" % i))
        best = None
        for slack in (0, 1):
            want = case.expected(i, slack)
            top = max([abs(v) for v in want.values()], default=0.0)
            keys = set(k for k, v in want.items() if abs(v) > 0) | set(got)
            err = max([abs(got.get(k, 0) - want.get(k, 0)) for k in keys], default=0.0)
            rel = err / top if top else (0.0 if not got else 1.0)
            if best is None or rel < best[0]:
                best = (rel, len(keys), top)
        worst = max(worst, best[0])
        count += best[1]
        if verbose:
            print("        station %d: %d samples, largest %.3e sqrt(W), worst error %.1e of it; %s" % (i, best[1], best[2], best[0], remark))
        if not re.search(r"blocks without a stream 0, streams not closed 0", remark) or "late 0" not in remark:
            wrong.append("station %d: %s" % (i, remark))
    return worst, count, wrong


A = (0.0, 0.0)
CASES = [
    Case("one sender", (A, (7.3, 0.0), (0.0, 41.9)), [(0, 2000, 1000, 1e-2)]),
    Case("two that overlap", (A, (7.3, 0.0), (0.0, 41.9)), [(0, 2000, 1000, 1e-2), (1, 2874, 700, 2e-2)]),
    Case("three at once", (A, (7.3, 0.0), (3.1, 41.9)), [(0, 2000, 1000, 1e-2), (1, 2874, 700, 2e-2), (2, 2310, 900, 5e-3)]),
    Case("arriving together", ((-10.0, 0.0), (10.0, 0.0), A), [(0, 2000, 500, 1e-2), (1, 2000, 640, 1e-2)]),
    Case("one after another", (A, (7.3, 0.0), (0.0, 41.9)),
         [(0, 2000, 300, 1e-2), (0, 2000 + 2 * 320, 200, 1e-2), (0, 2000 + 2 * 640, 64, 1e-2), (0, 6000, 130, 1e-2), (1, 2100, 2500, 1e-2)]),
    Case("weak under strong", (A, (1.0, 0.0), (300.0, 0.0)), [(1, 2000, 1500, 1e-2), (2, 2400, 800, 1e-2)]),
    Case("a sample of path", (A, (14.9896229, 0.0), (0.0, 29.9792458)), [(0, 2000, 400, 1e-2), (1, 2200, 400, 1e-2)]),
    # two senders whose paths are 67 ps apart, either side of a sampling instant of the listener
    Case("a hair apart", ((14.98, 0.0), (0.0, 15.0), A), [(0, 2000, 704, 1e-2), (1, 2000, 704, 1e-2)]),
    # senders as far from the listener as each other: their events arrive in the same instant, and the
    # markers of the sums the arena makes of them can come out the same though the sums differ
    Case("fourth joins three", ((10.0, 0.0), (-10.0, 0.0), (0.0, 10.0), (0.0, -10.0), A),
         [(0, 2000, 640, 1e-2), (1, 2000, 640, 1e-2), (2, 2000, 640, 1e-2), (3, 2000 + 2 * 192, 400, 1e-2)]),
    Case("two start, one ends", ((10.0, 0.0), (-10.0, 0.0), (0.0, 10.0), A),
         [(0, 2000, 192, 1e-2), (1, 2000 + 2 * 192, 300, 1e-2), (2, 2000 + 2 * 192, 300, 1e-2)]),
    Case("neighbour channel", (A, (7.3, 0.0), (0.0, 41.9)), [(0, 2000, 1000, 1e-2), (1, 2874, 700, 2e-2)], channels=(6, 7, 6)),
    # the listener on channel 2 between senders on 1 and 3, which are 10 MHz from each other
    Case("between two", (A, (7.3, 0.0), (0.0, 41.9)), [(0, 2000, 1000, 1e-2), (1, 2874, 700, 2e-2)], channels=(1, 3, 2)),
    # a sender 25 MHz off, on the air throughout, takes nothing from what the listener's own channel carries
    Case("far channel", (A, (7.3, 0.0), (0.0, 41.9)), [(0, 2000, 1000, 1e-2), (1, 2400, 300, 1e-2)], channels=(11, 6, 6)),
]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--nvc-build", default=os.environ.get("NB"))
    ap.add_argument("--work", required=True)
    ap.add_argument("--fed", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    if not a.nvc_build:
        raise SystemExit("needs --nvc-build (or NB): an nvc build with the arena support")
    tool = Tool(a.nvc_build, a.work)
    failed = 0
    for case in CASES:
        d = os.path.join(tool.work, case.name.replace(" ", "_").replace(",", ""))
        case.files(d)
        tool.generate(d, case.generics())
        t0 = time.time()
        tool.sh(d, *tool.run_cmd()[len(tool.nvc):])
        took = time.time() - t0
        worst, count, wrong = compare(case, d, a.verbose)
        ok = worst < 1e-9 and not wrong
        line = "%-4s %-19s %d stations, %d samples heard, worst error %.1e of the largest (%.1f s)" % (
            "PASS" if ok else "FAIL", case.name, case.n, count, worst, took)
        if wrong:
            line += "; " + "; ".join(wrong)
        if a.fed:
            top = d + "_fed"
            shutil.rmtree(top, ignore_errors=True)
            sims = {}
            for k in range(case.n):
                sims["a%d" % k] = os.path.join(top, "a%d" % k)
                case.files(sims["a%d" % k], k)
                tool.generate(sims["a%d" % k], case.generics(k))
            fed = {"arenas": {"lab": {"vlan": "rf-lab"}}, "bands": {BAND: "lab"},
                   "simulations": [{"name": n, "cwd": sd, "gen": os.path.join(sd, "gen"), "cmd": tool.run_cmd()} for n, sd in sims.items()]}
            with open(os.path.join(top, "federation.json"), "w") as fh:
                json.dump(fed, fh, indent=1)
            t0 = time.time()
            tool.sh(top, sys.executable, os.path.join(tool.sv, "arena_ctl.py"), "run", "federation.json", "--logdir", os.path.join(top, "logs"), nvc=False)
            differ = [n for n, sd in sims.items() if open(os.path.join(sd, n + ".rx")).read() != open(os.path.join(d, n + ".rx")).read()]
            line += "; federated (%.1f s): %s" % (time.time() - t0, "the same files" if not differ else "DIFFERENT: " + ", ".join(differ))
            ok = ok and not differ
        print(line)
        sys.stdout.flush()
        failed += not ok
    print("%d case(s) failed" % failed if failed else "all cases passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
