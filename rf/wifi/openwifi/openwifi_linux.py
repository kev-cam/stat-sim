#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
openwifi_linux.py -- openwifi's own Linux driver at the simulated openwifi.

The kernel is that of ../tester/linux_host.py with openwifi's driver in it (sdr, xpu, tx_intf, rx_intf, openofdm_tx, openofdm_rx)
and a board below that, openwifi_board.c: a register the driver reads or writes is one of the simulated blocks', what it hands to
the DMA goes to the transmitter, and the blocks' interrupts are its interrupts.  This file stands between the two.  Linux computes
in no time, but a register access takes the clocks of the bus, and an interrupt 2 us.

    openwifi_linux.py build --source DIR --openwifi DIR --adi DIR
        puts the driver and the board into an unpacked kernel (linux 6.18) and builds it.  --openwifi: a checkout of open-sdr/openwifi.
        --adi: a directory with files of Analog Devices' kernel (github.com/analogdevicesinc/linux, 2026_R1): drivers/iio/adc/ad9361.h,
        ad9361_regs.h and ad9361_private.h, drivers/iio/frequency/cf_axi_dds.h, include/linux/clk/clkscale.h
"""
import argparse
import os
import re
import shutil
import socket
import struct
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), os.path.join(os.path.dirname(HERE), "tester")]
import linux_host               # noqa: E402
import wifi_mac as mac          # noqa: E402
import wifi_tester as wt        # noqa: E402

WRITE, READ, SEND, EVENTS = 1, 2, 3, 4
BLOCK = [4, 3, 0, 1, 2]                   # in the order of their addresses -> openwifi_device.cpp's numbers
NAME = ["tx_intf", "openofdm_tx", "rx_intf", "openofdm_rx", "xpu"]


class Board(linux_host.Linux):
    """Linux with openwifi's driver.  h: the Link to the simulated blocks; it has the word whenever this runs.  If it has a method
    sends(key, frame), told(key, acknowledged) or gets(frame), it hears of the driver's frames; keys come again after 64."""

    def __init__(self, h, kernel, init, trace=False):
        path = os.path.join(h.where, "board.sock")
        if os.path.exists(path):
            os.unlink(path)
        self.h, self.trace, self.events, self.bus, self.wake, self.size, self.key, self.done = h, trace, [], None, None, 0, None, None
        self.gate = socket.socket(socket.AF_UNIX)
        self.gate.bind(path)
        self.gate.listen(2)
        self.others = {self.gate: self._come}
        super().__init__(h.where, kernel, init, "openwifi=" + path, "dtb=" + os.path.join(os.path.dirname(os.path.abspath(kernel)), "openwifi_board.dtb"), hwsim=False)

    def _come(self):
        s = self.gate.accept()[0]
        if self.bus is None:
            self.bus = s
            self.others[s] = self._board
        else:
            self.wake = s
            del self.others[self.gate]

    def _board(self):
        """What the kernel's board asks"""
        op, addr, value, n = struct.unpack("<IIII", self._read(self.bus, 16))
        octets = self._read(self.bus, n)
        a = v = 0
        back = b""
        if op in (WRITE, READ):
            block, reg = addr >> 16, (addr & 0xFFFF) >> 2
            if op == WRITE:
                if (block, reg) == (0, 17):                # of the frame to come: its octets, without the FCS
                    self.size = value & 0xFFF
                elif (block, reg) == (0, 8):               # its class and its place in the driver's ring
                    self.key = value >> 18 & 3, value >> 20 & 63
                self.h.put("w %x %x %x" % (BLOCK[block], reg, value))
            else:
                self.h.put("r %x %x" % (BLOCK[block], reg))
                t = self.h.said()
                v = int(t[2], 16)
                if (block, reg) == (0, 22):                # what became of one: which (all ones: no more), then whether
                    self.done = (v >> 17 & 3, v >> 5 & 63) if v != 0xFFFFFFFF else None
                elif (block, reg) == (0, 24) and self.done and hasattr(self.h, "told"):
                    self.h.told(self.done, bool(v & 1))
            if self.trace:
                self.h.note("%10.2f  %-5s %s %d %08x" % (self.h.now, "write" if op == WRITE else "read", NAME[block], reg, value if op == WRITE else v))
        elif op == SEND:
            self.h.put("t " + octets.hex())
            f = mac.Frame(mac.finish(octets[:self.size]))
            self.h.note("%10.2f  the driver sends %r" % (self.h.now, f))
            if hasattr(self.h, "sends"):
                self.h.sends(self.key, f)
            self.frames.append(octets)
        elif op == EVENTS and self.events:
            v, a, back = self.events.pop(0)
        self.bus.sendall(struct.pack("<IIII", op, a, v, len(back)) + back)

    def interrupt(self):
        """Wakes Linux; it will ask for the events once it runs"""
        self.wake.sendall(b"!")
        got = []
        self.others[self.wake] = lambda: got.append(self._read(self.wake, 1))
        self._pump(lambda: got)
        del self.others[self.wake]

    def close(self):
        super().close()
        for s in (self.gate, self.bus, self.wake):
            if s:
                s.close()


def on_driver(h, part, me, ssid, channel, beacon, wpa, kernel, tools=None, root=None):
    """A script for a wt.Link "driver".  Linux starts, probes the blocks and brings hostapd or wpa_supplicant up without regard to
    the time of the simulation, which goes on with each register read only.  From its first frame both clocks go together."""
    def said():
        l = h.io.readline()
        if not l:
            raise wt.Over()
        t = l.split()
        h.now = float(t[1])
        return t
    h.said = said
    said()
    init = linux_host.prepare(h.where, part, me, ssid, channel, beacon, wpa, os.path.dirname(os.path.abspath(kernel)) + (":" + tools if tools else ""), root)
    x = Board(h, kernel, init, bool(os.environ.get("OPENWIFI_TRACE")))
    try:
        limit = 60 * 10 ** 9
        if not x.run(limit):
            raise linux_host.Dead("the driver has sent nothing in a minute of its time: see " + x.log)
        base = x.now - int(h.now * 1000)
        while True:
            while x.run(base + int(h.now * 1000)):
                x.taken()
            ahead = (x.request - base) / 1000 if x.request is not None else h.now + 1e5
            if ahead <= h.now:
                continue
            h.put("go %.3f" % max(min(ahead, h.now + 1e5), h.now + 0.05))
            t = said()
            if t[0] == "rx":
                x.events.append((2, 0, bytes.fromhex(t[2])))
                o = x.events[-1][2]
                n = struct.unpack_from("<H", o, 12)[0]
                good = n and len(o) >= 16 + n and o[15 + n] & 0x80
                f = mac.Frame(mac.finish(o[16:12 + n]) if good else o[16:16 + n])         # (good: said in the last octet of the FCS)
                h.note("%10.2f  the driver gets %r, %d octets, %s" % (h.now, f, n, "good" if good else "FCS wrong"))
                if good and hasattr(h, "gets"):
                    h.gets(f)
            elif t[0] == "irq":
                x.events.append((1, int(t[2]), b""))
                while x.run(base + int(h.now * 1000)):
                    x.taken()
                x.interrupt()
    finally:
        x.close()


# ------------------------------------------------------------------------------------------------- the kernel
BLOCKS = ("tx_intf", "rx_intf", "openofdm_tx", "openofdm_rx", "xpu")
KCONFIG = """
config UML_OPENWIFI
	bool "openwifi's driver, its hardware at the end of a socket"
	select UML_IOMEM_EMULATION
	select UML_DMA_EMULATION
	select IRQ_DOMAIN
	select OF
	select DMADEVICES
	select DMA_ENGINE
	select SPI
	select IIO
"""
# hw_def.h defines these in each module: built into the kernel, each needs names of its own
SHARED = ["sdr_compatible_str", "dma_symbol_fifo_size_hw_queue", "tx_intf_fo_mapping", "rx_intf_fo_mapping"] + [b + "_compatible_str" for b in BLOCKS]
MAKEFILE = "ccflags-y += -DOPENWRT -w -I$(srctree)/arch/um/include/shared\n" + "".join(
    "CFLAGS_%s.o += %s\n" % (f, " ".join("-D%s=%s_%s" % (n, f.split("/")[0], n) for n in SHARED)) for f in ["openwifi_board"] + ["%s/%s" % (b, b) for b in BLOCKS]) + (
    "obj-$(CONFIG_UML_OPENWIFI) += openwifi_board.o %s sdr.o\n" % " ".join("%s/%s.o" % (b, b) for b in BLOCKS))


def build(a):
    source, drv = os.path.abspath(a.source), os.path.join(a.openwifi, "driver")
    wireless = os.path.join(source, "drivers", "net", "wireless")
    to = os.path.join(wireless, "openwifi")
    for b in BLOCKS:
        os.makedirs(os.path.join(to, b), exist_ok=True)
        shutil.copy(os.path.join(drv, b, b + ".c"), os.path.join(to, b))
    for f in ("sdr.c", "sdr.h", "hw_def.h", "sdrctl_intf.c", "sysfs_intf.c"):
        shutil.copy(os.path.join(drv, f), to)
    os.makedirs(os.path.join(wireless, "user_space"), exist_ok=True)
    shutil.copytree(os.path.join(a.openwifi, "user_space", "sdrctl_src"), os.path.join(wireless, "user_space", "sdrctl_src"), dirs_exist_ok=True)
    shutil.copy(os.path.join(HERE, "openwifi_board.c"), to)
    for d, names in (("drivers/iio/adc", ("ad9361.h", "ad9361_regs.h", "ad9361_private.h")), ("drivers/iio/frequency", ("cf_axi_dds.h",)), ("include/linux/clk", ("clkscale.h",))):
        for f in names:
            shutil.copy(os.path.join(a.adi, f), os.path.join(source, d))

    def edit(path, change):
        with open(path) as f:
            s = f.read()
        with open(path, "w") as f:
            f.write(change(s))
    # all that is changed in the driver: since linux 6.16 these attributes are const
    edit(os.path.join(to, "sysfs_intf.c"), lambda s: re.sub(r"(?<!const )struct bin_attribute \*", "const struct bin_attribute *", s))
    git = subprocess.run(["git", "-c", "safe.directory=*", "-C", a.openwifi, "rev-parse", "--short=7", "HEAD"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True).stdout.strip()
    for f, text in (("git_rev.h", "#define GIT_REV 0x%s\n" % (git or "0")), ("pre_def.h", "#define USE_NEW_RX_INTERRUPT 1\n"), ("Makefile", MAKEFILE)):
        with open(os.path.join(to, f), "w") as g:
            g.write(text)
    edit(os.path.join(wireless, "Makefile"), lambda s: s if "openwifi/" in s else s + "obj-$(CONFIG_UML_OPENWIFI) += openwifi/\n")
    edit(os.path.join(source, "arch", "um", "drivers", "Kconfig"), lambda s: s if "UML_OPENWIFI" in s else s + KCONFIG)
    linux_host.CONFIG.extend(["UML_OPENWIFI=y", "NL80211_TESTMODE=y"])
    linux_host.build(a)
    subprocess.run([os.path.join(source, "scripts", "dtc", "dtc"), "-q", "-I", "dts", "-O", "dtb", "-o", os.path.join(source, "openwifi_board.dtb"),
                    os.path.join(HERE, "openwifi_board.dts")], check=True)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="what", required=True)
    q = s.add_parser("build")
    q.add_argument("--source", required=True)
    q.add_argument("--openwifi", required=True)
    q.add_argument("--adi", required=True)
    q.add_argument("--jobs", type=int, default=os.cpu_count())
    build(p.parse_args())


if __name__ == "__main__":
    main()
