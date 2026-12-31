#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
linux_host.py -- Linux as the software of a device: the kernel's mac80211 with hostapd or wpa_supplicant, in simulated time.

The kernel is User Mode Linux (ARCH=um), a program.  In its "time-travel" mode the clock belongs to somebody at the other
end of a socket, the calendar: Linux asks to run at a time, does so when told, and its computing takes no time.  Its
radio is mac80211_hwsim on a virtio device whose other end is here too: each frame Linux sends comes out, with a place for
the acknowledgement, and frames go in.

  Linux       the calendar and the radio's other end, by themselves: run(until), frames, inject(), acknowledge()
  on_linux    a script for DeviceHost or StationHost (wifi_tester.py), in place of AccessPoint and Client

    linux_host.py build --source DIR       make the kernel's configuration and build it (linux 6.18), and the echo program
    linux_host.py try --kernel FILE        an access point for one simulated second, by itself
"""
import argparse
import array
import mmap
import os
import select
import socket
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import wifi_mac as mac          # noqa: E402

ACK, START, REQUEST, WAIT, GET, UPDATE, RUN, FREE_UNTIL, GET_TOD, BROADCAST = range(10)
CONFIG = """UML_TIME_TRAVEL_SUPPORT=y HOSTFS=y TMPFS=y DEVTMPFS=y VIRTIO_UML=y NET=y INET=y PACKET=y UNIX=y
NETDEVICES=y WIRELESS=y WLAN=y CFG80211=y CFG80211_REQUIRE_SIGNED_REGDB=n MAC80211=y MAC80211_HWSIM=y HIGH_RES_TIMERS=y
CRYPTO_CCM=y CRYPTO_AES=y RAID6_PQ_BENCHMARK=n SMP=n IPV6=n BLK_DEV_UBD=n SOUND=n EXT4_FS=n MODULES=n""".split()
TOD = 1798761600 * 10 ** 9                # the time of day when it boots, the same every run: 2027-01-01
# hwsim's messages (drivers/net/wireless/virtual/mac80211_hwsim.h)
CMD_FRAME, CMD_TX_INFO = 2, 3
A_RECEIVER, A_TRANSMITTER, A_FRAME, A_FLAGS, A_RX_RATE, A_SIGNAL, A_TX_INFO, A_COOKIE, A_FREQ = 1, 2, 3, 4, 5, 6, 7, 8, 19
NO_ACK, STAT_ACK = 2, 4
RATES = (1, 2, 5.5, 11) + mac.OFDM_RATES  # its rate numbers at 2.4 GHz


class Dead(Exception):
    pass


class Queue:
    def __init__(self):
        self.num, self.addr, self.next, self.used = 0, None, 0, 0


class Linux:
    """Times are nanoseconds of its clock, 0 when it boots."""

    def __init__(self, where, kernel, init, *args, memory="96M", radio="linux", hwsim=True):
        self.where, self.now, self.request, self.waiting = where, 0, None, False
        self.frames = []                 # sent and not yet fetched: (time, octets without FCS, Mb/s, tries, cookie, wants an ACK)
        self.address = bytes.fromhex("420000000000")        # of the first radio, in hwsim's messages
        self.regions, self.queues, self.req, self.call = [], [Queue(), Queue()], None, set()
        self.seq = self.runs = 0
        self.others = getattr(self, "others", {})           # more to listen to: socket -> what to do about it
        self.log = os.path.join(where, radio + ".console")
        names = [os.path.join(where, radio + x) for x in ("-time.sock", "-radio.sock")]
        self.listen = []
        for n in names:
            if os.path.exists(n):
                os.unlink(n)
            s = socket.socket(socket.AF_UNIX)
            s.bind(n)
            s.listen(1)
            self.listen.append(s)
        cmd = [kernel, "mem=" + memory, "root=/dev/root", "rootfstype=hostfs", "rootflags=/", "ro", "quiet", "init=" + init, "time-travel=ext:" + names[0],
               "mac80211_hwsim.radios=%d" % hwsim, "con=null", "con0=null,fd:1", "uml_dir=" + where, "umid=" + radio] + (["virtio_uml.device=%s:29" % names[1]] if hwsim else []) + list(args)
        self.child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=open(self.log, "w"), stderr=subprocess.STDOUT, start_new_session=True)
        self.clock = self.radio = None
        self.clock = self._accept(self.listen[0])

    def _accept(self, s):
        end = time.time() + 60
        while not select.select([s], [], [], 0.5)[0]:
            if self.child.poll() is not None or time.time() > end:
                raise Dead("Linux does not come up: see " + self.log)
        return s.accept()[0]

    # ------------------------------------------------------------------ messages
    def _read(self, s, n):
        b = b""
        while len(b) < n:
            x = s.recv(n - len(b))
            if not x:
                raise Dead("Linux has ended: see " + self.log)
            b += x
        return b

    def _tell(self, op, t=0, seq=None):
        if seq is None:
            self.seq += 1
            seq = self.seq
        self.clock.sendall(struct.pack("<IIQ", op, seq, t))

    def _clock(self):
        op, seq, t = struct.unpack("<IIQ", self._read(self.clock, 16))
        if op == ACK:
            return
        answer = 0
        if op == REQUEST:
            self.request = t
        elif op == WAIT:
            self.waiting = True
        elif op == GET:
            answer = self.now
        elif op == UPDATE:
            self.now = max(self.now, t)
        elif op == GET_TOD:
            answer = TOD
        self._tell(ACK, answer, seq)

    def _device(self):
        """A message of the virtio driver (vhost-user)"""
        head, anc, _, _ = self.radio.recvmsg(12, socket.CMSG_SPACE(32))
        if not head:
            raise Dead("Linux has ended: see " + self.log)
        fds = array.array("i")
        for level, kind, d in anc:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                fds.frombytes(d[:len(d) // 4 * 4])
        head += self._read(self.radio, 12 - len(head)) if len(head) < 12 else b""
        req, flags, size = struct.unpack("<III", head)
        p = self._read(self.radio, size)
        value = None
        if req == 1:                                      # features: version 1, protocol features
            value = 1 << 32 | 1 << 30
        elif req == 15:                                   # REPLY_ACK, SLAVE_REQ, INBAND_NOTIFICATIONS
            value = 1 << 3 | 1 << 5 | 1 << 14
        elif req == 5:                                    # memory
            for r in self.regions:
                r[2].close()
            n = struct.unpack_from("<I", p)[0]
            self.regions = []
            for i in range(n):
                guest, length, user, offset = struct.unpack_from("<QQQQ", p, 8 + 32 * i)
                self.regions.append((user, length, mmap.mmap(fds[i], length + offset), offset, guest))
                os.close(fds[i])
        elif req == 21:
            self.req = socket.socket(fileno=fds[0])
        elif req in (8, 9, 10, 18):
            i, n = struct.unpack_from("<II", p)
            q = self.queues[i]
            if req == 8:
                q.num = n
            elif req == 9:
                q.addr = struct.unpack_from("<QQQ", p, 8)     # descriptors, used, available
            elif req == 10:
                q.next = q.used = n
        elif req == 35:                                   # kick
            if struct.unpack_from("<I", p)[0] == 0:
                self._sent()
        if value is not None:
            self.radio.sendall(struct.pack("<IIIQ", req, 5, 8, value))
        elif flags & 8:
            self.radio.sendall(struct.pack("<IIIQ", req, 5, 8, 0))

    def _pump(self, done):
        """Listens to it until done()"""
        while not done():
            r = select.select([s for s in (self.clock, self.radio, None if self.radio else self.listen[1]) if s] + list(self.others), [], [], 60)[0]
            if not r:
                raise Dead("Linux is stuck at %.6f s: see %s" % (self.now / 1e9, self.log))
            for s in r:
                if s in self.others:
                    self.others[s]()
                    break                # (which may have changed what there is to listen to)
                elif s is self.listen[1]:
                    self.radio = s.accept()[0]
                elif s is self.radio:
                    self._device()
                else:
                    self._clock()

    # ------------------------------------------------------------------ the queues in its memory
    def _at(self, addr, n):
        for user, length, m, offset, guest in self.regions:
            if user <= addr and addr + n <= user + length:
                return m, addr - user + offset
        raise Dead("an address outside the memory of Linux: %x" % addr)

    def _get(self, addr, n):
        m, p = self._at(addr, n)
        return m[p:p + n]

    def _put(self, addr, b):
        m, p = self._at(addr, len(b))
        m[p:p + len(b)] = b

    def _next(self, q):
        """The next buffer it has made available -> (head, [(address, length)]), or None"""
        if not q.addr or struct.unpack("<H", self._get(q.addr[2] + 2, 2))[0] == q.next & 0xFFFF:
            return None
        head = i = struct.unpack("<H", self._get(q.addr[2] + 4 + 2 * (q.next % q.num), 2))[0]
        q.next += 1
        out = []
        while True:
            a, n, flags, i = struct.unpack("<QIHH", self._get(q.addr[0] + 16 * i, 16))
            out.append((a, n))
            if not flags & 1:
                return head, out

    def _give(self, q, head, n):
        self._put(q.addr[1] + 4 + 8 * (q.used % q.num), struct.pack("<II", head, n))
        q.used += 1
        self._put(q.addr[1] + 2, struct.pack("<H", q.used & 0xFFFF))

    def _interrupt(self, i):
        self.req.sendall(struct.pack("<IIIII", 4, 1 | 8, 8, i, 0))
        got = []

        def answered():
            if select.select([self.req], [], [], 0)[0]:
                got.append(self._read(self.req, 20))
            return bool(got)
        end = time.time() + 60
        while not answered():
            for s in select.select([self.clock, self.radio, self.req], [], [], 1)[0]:
                if s is self.clock:
                    self._clock()
                elif s is self.radio:
                    self._device()
            if time.time() > end:
                raise Dead("Linux does not take an interrupt")

    def _sent(self):
        q = self.queues[0]
        while True:
            b = self._next(q)
            if b is None:
                return
            x = b"".join(self._get(a, n) for a, n in b[1])
            self._give(q, b[0], 0)
            self.call.add(0)
            size = struct.unpack_from("<I", x)[0]
            cmd, p, at = x[16], 20, {}
            while p + 4 <= size:
                n, kind = struct.unpack_from("<HH", x, p)
                if n < 4:
                    break
                at[kind & 0x3FFF] = x[p + 4:p + n]
                p += (n + 3) & ~3
            if cmd == CMD_FRAME:
                idx, count = struct.unpack_from("<bB", at[A_TX_INFO])
                self.address = at[A_TRANSMITTER]
                flags = struct.unpack("<I", at[A_FLAGS])[0]
                self.frames.append((self.now, at[A_FRAME], RATES[idx] if 0 <= idx < 12 else 1, max(count, 1), (at[A_COOKIE], flags), not flags & NO_ACK))

    def _message(self, cmd, *attrs):
        b = b"".join(struct.pack("<HH", len(v) + 4, k) + v + bytes(-len(v) % 4) for k, v in attrs)
        b = struct.pack("<IHHII", 20 + len(b), 0x20, 1, 0, 0) + bytes([cmd, 1, 0, 0]) + b
        q = self.queues[1]
        buf = self._next(q)
        if buf is None:
            raise Dead("Linux has no buffer for a frame")
        self._put(buf[1][0][0], b)
        self._give(q, buf[0], len(b))
        self._interrupt(1)

    # ------------------------------------------------------------------ for the user
    def run(self, until):
        """Lets it run whatever it has asked for up to that time.  Stops early when it has sent something.  -> stopped early?"""
        self._pump(lambda: self.waiting)
        while not self.frames:
            for i in sorted(self.call):
                self.call.discard(i)
                self._interrupt(i)
            if self.request is None or self.request > until:
                self.now = max(self.now, until)
                return False
            self.now, self.request, self.waiting = max(self.now, self.request), None, False
            self.runs += 1
            self._tell(RUN, self.now)
            self._pump(lambda: self.waiting)
        return True

    def inject(self, octets, rate, dbm, mhz):
        """A frame from the air, without its FCS, now."""
        self._message(CMD_FRAME, (A_RECEIVER, self.address), (A_FRAME, octets), (A_RX_RATE, struct.pack("<I", RATES.index(rate))),
                      (A_SIGNAL, struct.pack("<i", int(round(dbm)))), (A_FREQ, struct.pack("<I", mhz)))

    def acknowledge(self, frame, good, tries=1):
        """What became of one of its frames, an entry of `frames`"""
        cookie, flags = frame[4]
        self._message(CMD_TX_INFO, (A_TRANSMITTER, self.address), (A_FLAGS, struct.pack("<I", flags | (STAT_ACK if good else 0))),
                      (A_SIGNAL, struct.pack("<i", -50)), (A_TX_INFO, struct.pack("<bB", self.index(frame[2]), tries) + b"\xff\x00" * 3), (A_COOKIE, cookie))

    @staticmethod
    def index(rate):
        return RATES.index(rate)

    def console(self):
        with open(self.log, errors="replace") as f:
            return f.read()

    def until(self, text, limit):
        """Runs until its console says that; what it sends meanwhile nobody hears, and it is told so."""
        end = self.now + limit
        while text not in self.console():
            if self.now >= end:
                raise Dead("Linux has not said %r in %.1f s of its time: see %s" % (text, limit / 1e9, self.log))
            self.run(min(end, self.now + 10 ** 5))
            for f in self.taken():
                self.acknowledge(f, not f[5])

    def taken(self):
        f, self.frames = self.frames, []
        return f

    def close(self):
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait()
        for s in self.listen + [self.clock, self.radio, self.req]:
            if s:
                s.close()


def on_linux(h, part, me, ssid, channel, beacon, wpa, kernel, tools=None, root=None):
    """h: the DeviceHost or StationHost.  Both clocks go together: Linux runs up to the time of the simulation, and the
    simulation goes on until Linux has something to do or a frame has come."""
    x = Linux(h.where, kernel, prepare(h.where, part, me, ssid, channel, beacon, wpa, os.path.dirname(os.path.abspath(kernel)) + (":" + tools if tools else ""), root))
    try:
        x.until(READY, 60 * 10 ** 9)
        if part == "client":             # it looks about after a while: the simulation begins with its first frame
            x.run(x.now + 10 ** 9)
        base, given = x.now - int(h.now * 1000), {}
        while True:
            while x.run(base + int(h.now * 1000)):
                for f in x.taken():
                    frame, rate = mac.finish(f[1]), max(f[2], 6)         # the rates of 802.11b as openwifi's driver has them
                    n = h.send(frame, int(rate) if rate in mac.OFDM_RATES else 6)
                    if f[5]:
                        given[n] = f
                    else:
                        x.acknowledge(f, False)
            while h.told:
                n, good = h.told.popleft()
                if n in given:
                    x.acknowledge(given.pop(n), good)
            if x.request is not None and x.request <= x.now:
                continue
            got = h.wait(min(h.now + 1e5, (x.request - base) / 1000 if x.request is not None else 1e12), True)
            if got and got[1].ok and got[1].type != mac.CTRL:
                while x.run(base + int(h.now * 1000)) and not x.frames:
                    pass
                x.inject(got[1].octets[:-4], got[0], -50, 2407 + 5 * channel)
    finally:
        x.close()


# ------------------------------------------------------------------------------------------------- what runs in it
READY = "LINUX-IS-READY"
INIT = """#!/bin/sh
export PATH=%(tools)s:/usr/sbin:/usr/bin:/sbin:/bin
mount -t proc none /proc; mount -t sysfs none /sys; mount -t tmpfs none /tmp; mount -t tmpfs none /run
ip link set lo up
ip link set wlan0 address %(me)s
%(what)s
echo %(ready)s
while :; do sleep 1000; done
"""
HOSTAPD = """interface=wlan0
driver=nl80211
ctrl_interface=/tmp/hostapd
ssid=%(ssid)s
hw_mode=g
channel=%(channel)d
beacon_int=%(beacon)d
supported_rates=60 90 120 180 240 360 480 540
basic_rates=60 120 240
%(wpa)s
"""


def dd_wrt(root):
    try:
        with open(os.path.join(root, "etc", "motd"), errors="replace") as f:
            return "DD-WRT" in f.read()
    except OSError:
        return False


def prepare(where, part, me, ssid, channel, beacon, wpa, tools, root=None):
    """Writes the scripts -> the path of init.  root: another system's files (a router's), whose hostapd or wpa_supplicant is
    to run; on this system's kernel, and the rest from here"""
    run, conf_dir, first = "", "/tmp", "cp %s/*.conf /tmp\n" % where
    if root:
        root = os.path.abspath(root)
        run = "chroot %s " % root
        first += "".join("mount --bind /%s %s/%s\n" % (d, root, d) for d in ("proc", "sys", "dev", "tmp"))
    more = os.environ.get("LINUX_HOST_DEBUG", "")       # -dd: all that hostapd or wpa_supplicant has to say
    if part == "ap":
        conf = HOSTAPD % dict(ssid=ssid, channel=channel, beacon=beacon, wpa="wpa=2\nwpa_key_mgmt=WPA-PSK\nrsn_pairwise=CCMP\nwpa_passphrase=" + wpa if wpa else "")
        name = "hostapd.conf"
        if root and dd_wrt(root):                         # its hostapd is not content with the channel's number
            conf += "frequency=%d\n" % (2407 + 5 * channel)
        what = first + run + "hostapd -t %s %s/%s &\nwhile ! iw dev wlan0 info | grep -q channel; do sleep 0.01; done\nwifi_echo wlan0 unicast &" % (more, conf_dir, name)
    else:
        conf = "ctrl_interface=/tmp/wpa\nnetwork={\n ssid=\"%s\"\n scan_freq=%d\n %s\n}\n" % (
            ssid, 2407 + 5 * channel, "psk=\"%s\"\n proto=RSN\n key_mgmt=WPA-PSK\n pairwise=CCMP\n group=CCMP" % wpa if wpa else "key_mgmt=NONE")
        name = "wpa_supplicant.conf"
        what = first + "ip link set wlan0 up\niw dev wlan0 set power_save off\nwifi_echo wlan0 all &\n(sleep 0.02; exec %swpa_supplicant -t %s -Dnl80211 -iwlan0 -c %s/%s) &" % (run, more, conf_dir, name)
    with open(os.path.join(where, name), "w") as f:
        f.write(conf)
    init = os.path.join(where, "init.sh")
    with open(init, "w") as f:
        f.write(INIT % dict(tools=tools, me=":".join("%02x" % b for b in me), what=what, ready=READY))
    os.chmod(init, 0o755)
    return init


def build(a):
    env = dict(os.environ, ARCH="um")

    def sh(*c, **k):
        subprocess.run(c, check=True, cwd=a.source, env=env, **k)
    part = os.path.join(a.source, "wifi_tester.config")
    with open(part, "w") as f:
        f.write("".join("CONFIG_%s\n" % c for c in CONFIG))
    sh("make", "-s", "defconfig")
    sh("scripts/kconfig/merge_config.sh", "-m", ".config", part, stdout=subprocess.DEVNULL)
    sh("make", "-s", "olddefconfig")
    with open(os.path.join(a.source, ".config")) as f:
        have = f.read().split("\n")
    lacks = [c for c in CONFIG if c.endswith("=y") and "CONFIG_" + c not in have]
    if lacks:
        raise SystemExit("the kernel does not take " + ", ".join(lacks))
    sh("make", "-s", "-j%d" % a.jobs)
    subprocess.run(["cc", "-O2", "-Wall", "-o", os.path.join(a.source, "wifi_echo"), os.path.join(HERE, "wifi_echo.c")], check=True)
    print(os.path.join(a.source, "linux"))


def alone(a):
    where = os.path.abspath(a.work)
    os.makedirs(where, exist_ok=True)
    tools = os.path.dirname(os.path.abspath(a.kernel)) + (":" + a.tools if a.tools else "")
    init = prepare(where, "ap", bytes.fromhex("020000000001"), "plugfest", 6, 15, "virtual plugfest", tools, a.root)
    t0 = time.time()
    x = Linux(where, a.kernel, init)
    try:
        x.until(READY, 20 * 10 ** 9)
        t1, start = time.time(), x.now
        print("up after %.3f s of its time, %.1f s of ours" % (start / 1e9, t1 - t0))
        sent = []
        while x.now < start + 10 ** 9:
            x.run(start + 10 ** 9)
            for f in x.taken():
                sent.append((f[0], mac.Frame(mac.finish(f[1]))))
                x.acknowledge(f, not f[5])
        b = [t for t, f in sent if f.type == mac.MGMT and f.subtype == mac.BEACON]
        print("%d frames in the next second, %d of them beacons, %.3f to %.3f ms apart; %.2f s of ours, %d runs" % (
            len(sent), len(b), min(q - p for p, q in zip(b, b[1:])) / 1e6, max(q - p for p, q in zip(b, b[1:])) / 1e6, time.time() - t1, x.runs))
        print(sent[-1][1])
    finally:
        x.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="do", required=True)
    q = s.add_parser("build")
    q.add_argument("--source", required=True)
    q.add_argument("--jobs", type=int, default=os.cpu_count())
    q = s.add_parser("try")
    q.add_argument("--kernel", required=True)
    q.add_argument("--tools", help="where hostapd, wpa_supplicant and iw are, if not in the usual places")
    q.add_argument("--root", help="another system's files, such as a router's: hostapd from there")
    q.add_argument("--work", required=True)
    a = p.parse_args()
    build(a) if a.do == "build" else alone(a)
