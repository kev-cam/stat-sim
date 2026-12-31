#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
selftest.py -- the tests before a device that ought to pass: the tester's own radio with the same software a real
device is given.  Then the same device with one fault at a time, which the test for it has to find.  Both parts and
further faults again on a WPA2 network.

    selftest.py --work DIR [--jobs 8] [--metres 10] [--ppm 12]        (NB or --nvc-build: an nvc with the arena)
"""
import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WIFI = os.path.dirname(HERE)
RF = os.path.dirname(WIFI)
sys.path[:0] = [HERE, WIFI]
import wifi_air_check           # noqa: E402
import wifi_tester as wt        # noqa: E402

wifi_air_check.TOP = "wifi_selftest"
wifi_air_check.SOURCES = [os.path.join(RF, "ad9361", "rf_spectrum_pkg.vhd"), os.path.join(WIFI, "wifi_air_pkg.vhd"),
                          os.path.join(WIFI, "rf_spec_antenna_wifi.vhd"), os.path.join(HERE, "wifi_tester.vhd"),
                          os.path.join(HERE, "wifi_selftest_tb.vhd")]
TESTER, DEVICE = bytes.fromhex("020000000002"), bytes.fromhex("020000000001")
# fault -> the steps that must fail for it
FAULTS = {"sifs": {"ack time", "rts"}, "rate": {"ack rate"}, "anyone": {"not for it"}, "fcs": {"bad FCS"}, "difs": {"difs"},
          "slots": {"backoff"}, "short": {"last symbol"}, "deaf": {"defer"}, "once": {"retry"}, "same": {"retry"}, "policy": {"no ack", "block ack"}}
WPA = b"virtual plugfest"
# mistakes in the handshake and the keys: (part, fault) -> steps
WPA_FAULTS = {("ap", "badmic"): {"passphrase"}, ("client", "badmic"): {"passphrase"}, ("ap", "replay"): {"replay"}, ("client", "replay"): {"replay"},
              ("ap", "mic"): {"changed"}, ("ap", "clear"): {"clear"}, ("client", "clear"): {"clear"}, ("ap", "mute"): {"retry bit"},
              ("ap", "newpn"): {"its frames"}, ("client", "krack"): {"message 3", "its frames"}}


def one(a, part, fault, wpa):
    d = os.path.join(os.path.abspath(a.work), ("wpa_" if wpa else "") + part + ("_" + fault if fault else ""))
    os.makedirs(d, exist_ok=True)
    tool = wifi_air_check.Tool(a.nvc_build, a.work)
    tool.generate(d, dict(metres="%.3f" % a.metres))
    cmd = tool.nvc + ["-r", "--load=%s,%s" % (os.path.join(tool.nb, "lib", "sv2vhdl", "libarena.so"), os.path.join(HERE, "libwifi_station.so")),
                      "resolved_wifi_selftest"]
    return wt.run_tests(d, cmd, tool.env, part, TESTER, wt.StationHost(d, DEVICE, 0.0, a.ppm, fault), 2437e6, metres=a.metres, wpa=WPA if wpa else None)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--nvc-build", default=os.environ.get("NB"))
    ap.add_argument("--work", required=True)
    ap.add_argument("--metres", type=float, default=10.0)
    ap.add_argument("--ppm", type=float, default=12.0)
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--one", nargs=3, metavar=("PART", "FAULT", "NET"), help="a single run, FAULT or none, on a network that is open or wpa2")
    a = ap.parse_args()
    if a.one:
        part, fault = a.one[0], None if a.one[1] == "none" else a.one[1]
        wpa = a.one[2] == "wpa2"
        rep = one(a, part, fault, wpa)
        failed = {l.split("  ")[1].strip() for l in rep.lines if l.startswith("FAIL")}
        print("    (%.1f ms simulated in %.0f s)" % rep.took)
        if fault:
            print("%s: %s" % (fault, "found by: " + ", ".join(sorted(failed)) if failed else "NOT FOUND"))
        return 0 if ((WPA_FAULTS[part, fault] if wpa else FAULTS[fault]) <= failed if fault else not failed) else 1
    todo = [(p, "none", n) for n in ("open", "wpa2") for p in ("ap", "client")] + [("ap", f, "open") for f in FAULTS] + [(p, f, "wpa2") for p, f in WPA_FAULTS]
    base = [sys.executable, "-B", os.path.abspath(__file__), "--nvc-build", a.nvc_build, "--work", a.work, "--metres", str(a.metres), "--ppm", str(a.ppm)]
    bad, running = 0, []
    while todo or running:
        while todo and len(running) < a.jobs:
            t = todo.pop(0)
            running.append((t, subprocess.Popen(base + ["--one", *t], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)))
        (part, fault, net), p = running.pop(0)
        out = p.communicate()[0]
        bad += p.returncode != 0
        if fault == "none" or p.returncode:
            print("  the reference as %s, %s%s" % ("an access point" if part == "ap" else "a station", net, "" if fault == "none" else ", fault " + fault))
            print(out.rstrip())
        else:
            print("  ok   %s, %s: fault " % (net, part) + out.rstrip().splitlines()[-1])
        sys.stdout.flush()
    print("%d run(s) not as they should be" % bad if bad else "all as it should be")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
