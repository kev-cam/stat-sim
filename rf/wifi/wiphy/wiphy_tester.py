#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
wiphy_tester.py -- bladeRF-wiphy's modem before the Wi-Fi tester (../tester), over the air of the arena.

    wiphy_tester.py --work DIR [--keep] ap | client | both

    ap       the modem as an access point: the tester finds it, joins, and tries it
    client   the modem as a station: the tester is the access point it joins

On the board the joining is done by Linux; here by the scripts AccessPoint and Client of ../tester/wifi_tester.py,
through the modem's packet interface.  A FAIL is the modem's (or theirs), not the bench's: exit status 0 means that
the tests ran to their end; --strict makes it 0 only when all pass.
"""
import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WIFI = os.path.dirname(HERE)
RF = os.path.dirname(WIFI)
TESTER_DIR = os.path.join(WIFI, "tester")
sys.path[:0] = [HERE, WIFI, TESTER_DIR]
import wiphy_arena              # noqa: E402
import wifi_tester as wt        # noqa: E402
from wiphy_pair import DUT_MAC, TESTER  # noqa: E402

wiphy_arena.TOP = "wiphy_tester"
wiphy_arena.SOURCES = [os.path.join(RF, "ad9361", "rf_spectrum_pkg.vhd"), os.path.join(RF, "ad9361", "ad9361_pkg.vhd"),
                       os.path.join(WIFI, "wifi_air_pkg.vhd"), os.path.join(WIFI, "rf_spec_antenna_wifi.vhd"),
                       os.path.join(TESTER_DIR, "wifi_tester.vhd"), os.path.join(HERE, "wiphy_radio.vhd"),
                       os.path.join(HERE, "wiphy_tester_tb.vhd")]
LIB = os.path.join(TESTER_DIR, "libwifi_station.so")


class Bench(wiphy_arena.Arena):
    def __init__(self, a):
        super().__init__(a)
        import wiphy_build
        b = wiphy_build.Build(a.src, self.nb, self.libs, std="2040")
        b.analyse("wlan", os.path.join(HERE, "wiphy_live_host.vhd"), relaxed=True)


def run(bench, a, part):
    d = os.path.join(bench.work, part + ("_wpa2" if a.wpa else "") + ("_linux" if a.linux else ""))
    os.makedirs(d, exist_ok=True)
    bench.generate(d, dict(channel=str(a.channel), metres="%.3f" % a.metres, ppm="%.3f" % a.ppm, RUN_CLOCKS=str(int(a.limit * 40000))))
    hz = wiphy_arena.CHANNEL_HZ(a.channel)
    cmd = bench.nvc + ["-r", "--ieee-warnings=off", "--load=%s,%s" % (os.path.join(bench.nb, "lib", "sv2vhdl", "libarena.so"), LIB), "resolved_" + wiphy_arena.TOP]
    rep = wt.run_tests(d, cmd, bench.env, part, TESTER, wt.DeviceHost(d, DUT_MAC), hz, a.channel, a.beacon, a.power, a.verbose, a.metres, a.wpa and a.wpa.encode(), a.linux and (a.linux, a.tools, a.root))
    print("    (%s: %.1f ms simulated in %.0f s; %s/tester.log, device.log)" % (part, *rep.took, d))
    return rep.failed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("part", choices=("ap", "client", "both"))
    ap.add_argument("--src", default=os.environ.get("WIPHY_SRC"))
    ap.add_argument("--host-pkg", default=os.environ.get("WIPHY_HOST_PKG"))
    ap.add_argument("--nvc-build", default=os.environ.get("NB"))
    ap.add_argument("--work", required=True)
    ap.add_argument("--keep", action="store_true", help="do not rebuild the modem's libraries")
    ap.add_argument("--metres", type=float, default=10.0)
    ap.add_argument("--ppm", type=float, default=0.0, help="the modem's reference error")
    ap.add_argument("--power", type=float, default=0.0, help="the tester's transmit power, dBm")
    ap.add_argument("--channel", type=int, default=6)
    ap.add_argument("--beacon", type=int, default=3, help="beacon interval, units of 1.024 ms (100 is usual, and slow to simulate)")
    ap.add_argument("--limit", type=float, default=400.0, help="ms of simulated time at most")
    ap.add_argument("--wpa", metavar="PASSPHRASE", help="a WPA2 network with that passphrase, and the tests of it")
    ap.add_argument("--linux", metavar="KERNEL", help="Linux as the device's software: a kernel of linux_host.py build")
    ap.add_argument("--tools", help="with --linux: where hostapd, wpa_supplicant and iw are, if not in the usual places")
    ap.add_argument("--root", metavar="DIR", help="with --linux: another system's files, such as a router's; hostapd or wpa_supplicant from there")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    if not (a.src and a.host_pkg and a.nvc_build):
        raise SystemExit("needs --src, --host-pkg and --nvc-build (or WIPHY_SRC, WIPHY_HOST_PKG, NB)")
    if not os.path.exists(LIB):
        raise SystemExit("no %s: run make in %s" % (LIB, TESTER_DIR))
    bench = Bench(a)
    failed = 0
    for part in ("ap", "client") if a.part == "both" else (a.part,):
        print("  the modem as %s" % ("an access point" if part == "ap" else "a station"))
        failed += run(bench, a, part)
    print("%d test(s) failed" % failed if failed else "all tests passed")
    return 1 if failed and a.strict else 0


if __name__ == "__main__":
    sys.exit(main())
