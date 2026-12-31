#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
openwifi_tester.py -- openwifi before the Wi-Fi tester (../tester), over the air of the arena.

    openwifi_tester.py --hw DIR --rx DIR --work DIR [--nvc-build DIR] ap | client | both

    ap       openwifi as an access point: the tester finds it, joins, and tries it
    client   openwifi as a station: the tester is the access point it joins

What Linux's mac80211 does on the board is done by the scripts AccessPoint and Client of ../tester/wifi_tester.py.  Exit status
0 means that the tests ran to their end; --strict makes it 0 only when all pass.
"""
import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WIFI = os.path.dirname(HERE)
RF = os.path.dirname(WIFI)
TESTER_DIR = os.path.join(WIFI, "tester")
sys.path[:0] = [HERE, WIFI, TESTER_DIR]
import openwifi_build           # noqa: E402
import wifi_air_check           # noqa: E402
from openwifi_linux import on_driver    # noqa: E402
import wifi_tester as wt        # noqa: E402

wifi_air_check.TOP = "openwifi_tester"
wifi_air_check.SOURCES = [os.path.join(RF, "ad9361", "rf_spectrum_pkg.vhd"), os.path.join(RF, "ad9361", "ad9361_pkg.vhd"),
                          os.path.join(WIFI, "wifi_air_pkg.vhd"), os.path.join(WIFI, "rf_spec_antenna_wifi.vhd"),
                          os.path.join(TESTER_DIR, "wifi_tester.vhd"), os.path.join(WIFI, "wiphy", "wiphy_radio.vhd"),
                          os.path.join(HERE, "openwifi_station.vhd"), os.path.join(HERE, "openwifi_tester_tb.vhd")]
TESTER, DEVICE = bytes.fromhex("020000000002"), bytes.fromhex("020000000001")
STATION = os.path.join(TESTER_DIR, "libwifi_station.so")


def one(a, part):
    d = os.path.join(os.path.abspath(a.work), part + ("_wpa2" if a.wpa else "") + ("_linux" if a.linux else ""))
    os.makedirs(d, exist_ok=True)
    tool = wifi_air_check.Tool(a.nvc_build, a.work)
    tool.generate(d, dict(channel=str(a.channel), metres="%.3f" % a.metres, ppm="%.3f" % a.ppm, limit_us=str(int(a.limit * 1000))))
    libs = [os.path.join(tool.nb, "lib", "sv2vhdl", "libarena.so"), STATION, os.path.join(os.path.abspath(a.work), "build", "obj", "libopenwifi_device.so")]
    cmd = tool.nvc + ["-r", "--load=" + ",".join(libs), "resolved_openwifi_tester"]
    rep = wt.run_tests(d, cmd, tool.env, part, TESTER, wt.DeviceHost(d, DEVICE), 2407e6 + 5e6 * a.channel, a.channel, a.beacon, a.power, a.verbose, a.metres, a.wpa and a.wpa.encode(), a.linux and (a.linux, a.tools, a.root), on_driver if a.driver else None)
    print("    (%s: %.1f ms simulated in %.0f s; %s/tester.log, device.log)" % (part, *rep.took, d))
    print("    %s" % ("%d test(s) failed" % rep.failed if rep.failed else "all tests passed"))
    return rep.failed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("part", choices=("ap", "client", "both"))
    ap.add_argument("--hw", required=True, help="openwifi-hw")
    ap.add_argument("--rx", required=True, help="openofdm_rx")
    ap.add_argument("--nvc-build", default=os.environ.get("NB"))
    ap.add_argument("--work", required=True)
    ap.add_argument("--keep", action="store_true", help="do not build openwifi again")
    ap.add_argument("--metres", type=float, default=10.0)
    ap.add_argument("--ppm", type=float, default=0.0, help="openwifi's reference error")
    ap.add_argument("--power", type=float, default=0.0, help="the tester's transmit power, dBm")
    ap.add_argument("--channel", type=int, default=6)
    ap.add_argument("--beacon", type=int, default=3, help="beacon interval, units of 1.024 ms (100 is usual, and slow to simulate)")
    ap.add_argument("--limit", type=float, default=400.0, help="ms of simulated time at most")
    ap.add_argument("--wpa", metavar="PASSPHRASE", help="a WPA2 network with that passphrase, and the tests of it")
    ap.add_argument("--linux", metavar="KERNEL", help="Linux as the device's software: a kernel of linux_host.py build")
    ap.add_argument("--tools", help="with --linux: where hostapd, wpa_supplicant and iw are, if not in the usual places")
    ap.add_argument("--root", metavar="DIR", help="with --linux: another system's files, such as a router's; hostapd or wpa_supplicant from there")
    ap.add_argument("--driver", action="store_true", help="with --linux: openwifi's own driver in that kernel, one of openwifi_linux.py build")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    if not a.nvc_build:
        raise SystemExit("needs --nvc-build (or NB): an nvc with the arena")
    if not os.path.exists(STATION):
        raise SystemExit("no %s: run make in %s" % (STATION, TESTER_DIR))
    if not a.keep:
        openwifi_build.build_device(a.hw, a.rx, os.path.join(a.work, "build"))
    if a.part != "both":
        print("  openwifi as %s" % ("an access point" if a.part == "ap" else "a station"), flush=True)
        return 1 if one(a, a.part) and a.strict else 0
    me = [sys.executable, "-B", os.path.abspath(__file__)] + [x for x in sys.argv[1:] if x not in ("both", "--keep")] + ["--keep"]
    runs = [subprocess.Popen(me + [p], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True) for p in ("ap", "client")]
    bad = 0
    for r in runs:
        print(r.communicate()[0].rstrip(), flush=True)
        bad |= r.returncode
    return bad


if __name__ == "__main__":
    sys.exit(main())
