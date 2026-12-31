# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
wifi_tester.py -- the mind of the tester in the arena: what it sends, what it expects, what it says of a device.

  Station     the tester's radio in the simulation (wifi_station.cpp), to a script that reads from top to bottom:
              send a frame and learn when its ACK came, wait for a frame.  The simulation stands still meanwhile.
  DeviceHost  the same for the software of a device under test, where that is not part of the device
  StationHost the reference's own radio with such software: a device that ought to pass
  AccessPoint, Client     such software: enough of either to join, be joined and return what it is sent
  test_access_point, test_client     the tests for a device in either part
With wpa, a passphrase, the network is one of WPA2: the same tests under encryption, and those of the handshake and the
keys (../wifi_rsn.py).  With linux, the software of the device is Linux itself (linux_host.py).

It knows nothing of any device; wiphy/wiphy_tester.py puts one in front of it.  Times are microseconds of the
simulation.  Intervals, rate rules and limits are IEEE 802.11's for OFDM at 2.4 GHz, from recollection like
those of ../wifi_mac.py: an answer starts 16 us after the last symbol (SIFS 10, signal extension 6).
"""
import math
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import wifi_mac as mac          # noqa: E402
import wifi_phy as phy          # noqa: E402
import wifi_rsn as rsn          # noqa: E402

SIFS, SLOT, DIFS = 16.0, 9.0, 34.0
RATES = mac.OFDM_RATES
EVM_LIMIT = {6: -5, 9: -8, 12: -10, 18: -13, 24: -16, 36: -19, 48: -22, 54: -25}      # dB, transmitter constellation error
ETHERTYPE = 0x88B5                       # for local experiments
SSID = b"plugfest"
NOISE_DBM = -96.0                        # wifi_tester.vhd: kT x 20 MHz and 5 dB


def name(a):
    return ":".join("%02x" % x for x in a)


def airtime(rate, octets):
    return 20.0 + 4.0 * phy.data_symbol_count(rate, octets)


def nav(rate):
    """The duration of a frame that is acknowledged and not followed by more."""
    return int(SIFS + airtime(mac.ack_rate(rate), 14))


class Over(Exception):
    """The simulation has ended."""


class Rx:
    def __init__(self, t):
        self.start, self.end = float(t[0]), float(t[1])
        self.rate, self.dbm, self.cfo, self.evm, self.last = int(t[2]), float(t[3]), float(t[4]), float(t[5]), float(t[6])
        self.fcs_ok, self.answered = t[7] == "1", t[8] == "1"
        self.octets = b"" if t[9] == "-" else bytes.fromhex(t[9])
        self.frame = mac.Frame(self.octets)        # as it is without protection, once the tester has opened it
        self.sealed = False

    def __repr__(self):
        return "%10.2f  hears  %2d Mb/s %r%s [%.1f dBm, EVM %.0f dB, %+.1f kHz%s]" % (
            self.start, self.rate, self.frame, ", answered" if self.answered else "", self.dbm, self.evm, self.cfo / 1e3,
            "" if self.last > -6 else ", LAST SYMBOL %.0f dB" % self.last)


class Sent:
    """What became of a frame of the tester's.  gap: from its end to the ACK's start, None without one."""

    def __init__(self, t):
        self.start, self.end = float(t[1]), float(t[2])
        self.gap = float(t[3]) - self.end if float(t[3]) >= 0 else None
        self.id, self.ack_rate, self.slots = int(t[0]), int(t[4]), int(t[5])


class Done:
    """The end of a frame in one of the access classes: acknowledged (if it was to be) or given up, after so many tries."""

    def __init__(self, t):
        self.id, self.good, self.tries = int(t[0]), t[1] == "1", int(t[2])


class Link:
    """One end point of the simulation: a socket it connects to, and a script in a thread of its own."""

    def __init__(self, where, label, log):
        self.label = label
        path = os.path.join(where, label + ".sock")
        if os.path.exists(path):
            os.unlink(path)
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(path)
        self.listener.listen(1)
        self.log = open(log, "w")
        self.now = 0.0
        self.thread = self.error = None
        self.mistakes = ()               # of the software, for the tests of the tests

    def run(self, script, *args):
        def body():
            try:
                s, _ = self.listener.accept()
                self.io = s.makefile("rw", newline="\n")
                self.io.readline()
                script(self, *args)
                self.put("stop")
            except (Over, BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                self.error = traceback.format_exc()
                try:
                    self.put("stop")
                except OSError:
                    pass
        self.thread = threading.Thread(target=body, daemon=True)
        self.thread.start()

    def put(self, line):
        self.io.write(line + "\n")
        self.io.flush()

    def step(self, until):
        """Let the simulation go on until something happens, or until that time -> the event's words."""
        self.put("go %.3f" % max(until, self.now + 0.05))
        l = self.io.readline()
        if not l:
            raise Over()
        t = l.split()
        if t[0] in ("timer", "host-rx"):
            self.now = float(t[1])
        elif t[0] == "rx":
            self.now = float(t[2])
        return t

    def note(self, what):
        self.log.write(str(what) + "\n")
        self.log.flush()


class Station(Link):
    def __init__(self, where, me, dbm=0.0, log=None, verbose=False, label="tester"):
        super().__init__(where, label, log or os.path.join(where, "tester.log"))
        self.me, self.dbm, self.verbose = me, dbm, verbose
        self.pending, self.heard, self.bad = deque(), [], []
        self.ids = self.seq = 0
        self.gaps = []                   # from its frames' ends to their ACKs
        self.flight = 0.0                # there and back through the air, us: taken off the time of an answer
        self.picks, self.patience = False, 10000.0       # its software chooses the rates itself; repeats a message after, us
        self.keys = self.peer = None     # WPA2, once the handshake is over
        self.numbers, self.wrong, self.opened = {}, [], 0     # the device's packet numbers; what was wrong with its protection

    def begin(self):
        self.put("set me " + self.me.hex())
        self.put("set dbm %.2f" % self.dbm)

    def note(self, what):
        super().note(what)
        if self.verbose:
            print("      " + str(what))

    def _event(self, until):
        t = self.step(until)
        if t[0] == "rx":
            r = Rx(t[1:])
            if self.keys and r.fcs_ok and r.frame.type == mac.DATA and r.frame.addr2 == self.peer:
                self.open(r)
            self.heard.append(r)
            self.note(r)
            return r
        if t[0] == "sent":
            return Sent(t[1:])
        if t[0] == "done":
            return Done(t[1:])
        if t[0] == "bad":
            self.bad.append((float(t[1]), float(t[2])))
            self.note("%10.2f  hears  a preamble at %s dBm, then no SIGNAL" % (float(t[1]), t[2]))
        return None

    def open(self, r):
        """Takes the protection off a frame of the device, and judges it."""
        f = r.frame
        if not f.flags & mac.PROTECTED:
            if rsn.Message.of(f.body) is None:
                self.wrong.append("data in the clear")
            return
        try:
            pn, kid = rsn.ccmp_number(r.octets)
            group = bool(f.addr1[0] & 1)
            if group and kid not in self.keys.group or not group and kid:
                raise rsn.Refused("key id %d in a frame to %s" % (kid, "all" if group else "one"))
            r.frame = mac.Frame(rsn.ccmp_open(self.keys.group[kid][0] if group else self.keys.tk, r.octets))
        except rsn.Refused as e:
            self.wrong.append(str(e) + (" in a retry" if f.flags & mac.RETRY else ""))
            self.note("            not to be opened: %s" % e)
            return
        r.sealed = True
        self.opened += 1
        last = self.numbers.get((group, kid), (0, None, None))
        this = pn, f.seq, f.body
        if f.flags & mac.RETRY and last[1] == f.seq:
            if this != last:
                self.wrong.append("a retry encrypted anew")
        elif pn <= last[0]:
            self.wrong.append("packet number %d after %d" % (pn, last[0]))
        self.numbers[group, kid] = this

    def seal(self, frame):
        return self.keys.seal(frame) if self.keys else frame

    def send(self, frame, rate, at=None, ack=True):
        """-> Sent.  at: that time; None: when the rules of the channel allow."""
        self.ids += 1
        self.put("tx %d %s %d %d %s" % (self.ids, "dcf" if at is None else "%.3f" % at, rate, ack, bytes(frame).hex()))
        while True:
            e = self._event(self.now + 1e5)
            if isinstance(e, Sent):
                self.note("%10.2f  sends  %2d Mb/s %r; %s" % (e.start, rate, mac.Frame(frame), "not to be acknowledged" if not ack else
                          "no ACK" if e.gap is None else "ACK at %d Mb/s after %.2f us" % (e.ack_rate, e.gap)))
                self.now = max(self.now, e.end)
                if e.gap is not None:
                    self.gaps.append(e.gap)
                return e
            if e is not None:
                self.pending.append(e)

    def persist(self, make, rate, tries=3):
        """Send make(retry) until it is acknowledged -> the last Sent, tries taken."""
        for n in range(1, tries + 1):
            s = Station.send(self, make(n > 1), rate)
            if s.gap is not None:
                break
        return s, n

    def wait(self, want, within):
        """The next frame for which want(rx) holds, or None after `within` us."""
        end = self.now + within
        while True:
            while self.pending:
                r = self.pending.popleft()
                if want(r):
                    return r
            if self.now >= end:
                return None
            e = self._event(end)
            if isinstance(e, Rx):
                self.pending.append(e)

    def sleep(self, us):
        self.wait(lambda r: False, us)

    def next_seq(self):
        self.seq = (self.seq + 1) & 0xFFF
        return self.seq


class Report:
    def __init__(self):
        self.failed, self.lines = 0, []

    def add(self, ok, step, detail):
        self.failed += ok is False
        self.lines.append("%-4s  %-12s %s" % ("PASS" if ok else "FAIL" if ok is False else "NOTE", step, detail))
        print("    " + self.lines[-1])
        sys.stdout.flush()
        return ok


# ---------------------------------------------------------------------------------------------- a device's software
class DeviceHost(Link):
    def __init__(self, where, me, name="device"):
        super().__init__(where, name, os.path.join(where, name + ".log"))
        self.me, self.where = me, where
        self.told = deque()              # (what send() gave, acknowledged?)
        self.seq = self.cookie = 0
        self.status = {}
        self.last, self.twice = {}, 0    # by sender: the number of its last frame; repeats dropped

    def send(self, frame, rate, keys=None):
        if keys:
            frame = keys.seal(frame)
        self.cookie += 1
        self.note("%10.2f  gives the device %r at %d Mb/s, cookie %d" % (self.now, mac.Frame(frame), rate, self.cookie))
        self.put("host-tx %d %d %s" % (rate, self.cookie, bytes(frame[:-4]).hex()))
        return self.cookie

    def next_seq(self):
        self.seq = (self.seq + 1) & 0xFFF
        return self.seq

    def wait(self, until, eager=False):
        """-> (rate, frame) or None at that time; eager: also when the device has told what became of a frame"""
        while self.now < until:
            t = self.step(until)
            if t[0] != "host-rx":
                return None
            if t[2] == "1":
                f = mac.Frame(b"" if t[4] == "-" else bytes.fromhex(t[4]))
                if f.ok and f.type != mac.CTRL:         # a repeat of what is here already goes no further, as in any station
                    if f.flags & mac.RETRY and self.last.get(f.addr2) == f.seq:
                        self.twice += 1
                        self.note("%10.2f  gets again, drops %r" % (self.now, f))
                        continue
                    self.last[f.addr2] = f.seq
                self.note("%10.2f  gets %r" % (self.now, f))
                return int(t[3]), f
            self.status[int(t[3])] = t[2] == "2"
            self.told.append((int(t[3]), t[2] == "2"))
            self.note("%10.2f  is told: cookie %s %s" % (self.now, t[3], "acknowledged" if t[2] == "2" else "not acknowledged"))
            if eager:
                return None
        return None


class StationHost(Station):
    """A Station that takes the software of a DeviceHost: the reference as the device under test."""

    def __init__(self, where, me, dbm=0.0, ppm=0.0, fault=None):
        super().__init__(where, me, dbm, os.path.join(where, "device.log"), label="device")
        self.ppm, self.fault, self.begun, self.where = ppm, fault, False, where
        self.told, self.count = deque(), 0
        self.mistakes = (fault,) if fault else ()

    def start(self):
        if not self.begun:
            self.begun = True
            self.begin()
            self.put("set ppm %.3f" % self.ppm)
            if self.fault:
                self.put("set fault " + self.fault)

    def send(self, frame, rate, keys=None):
        self.start()

        def make(again):
            f = frame if self.fault == "same" else retry(frame, again)
            return keys.seal(f) if keys else f
        self.count += 1
        if frame[4] & 1:
            super().send(make(False), rate, ack=False)
        else:
            self.told.append((self.count, self.persist(make, rate, 1 if self.fault == "once" else 4)[0].gap is not None))
        return self.count

    def wait(self, until, eager=False):
        self.start()
        r = super().wait(lambda r: r.fcs_ok, until - self.now) if until > self.now else None
        return (r.rate, r.frame) if r else None


def returned(payload):
    """What the tests' payload asks for -> list of payloads to send back.  "B<n>": n frames; else itself."""
    p = payload[8:]
    if p[:1] == b"B":
        return [payload[:8] + b"b%c" % i + p[2:] for i in range(p[1])]
    return [payload]


AGAIN = 3000.0                           # us until an access point repeats a message of the handshake


def capability(wpa):
    return mac.CAP_ESS | mac.CAP_SHORT_SLOT | (mac.CAP_PRIVACY if wpa else 0)


class Member:
    """A station at the access point, and its handshake."""

    def __init__(self, h, addr, wpa, asked):
        self.ends = self.due = None
        if wpa:
            self.ends = rsn.Authenticator(rsn.psk(wpa, SSID), h.me, addr, mac.element(rsn.E_RSN, asked or b""), h.gtk, group_pn=h.group_pn, faults=h.mistakes)

    @property
    def keys(self):
        return self.ends.keys if self.ends else None

    @property
    def ready(self):
        return self.ends is None or self.ends.keys is not None


def opened(h, f, keys, wpa):
    """A data frame as the software behind the radio sees it, or None: refused"""
    if not wpa:
        return f
    if not f.flags & mac.PROTECTED:
        if rsn.Message.of(f.body) is not None or "clear" in h.mistakes:
            return f
        h.note("            drops it: in the clear")
        return None
    try:
        if keys is None:
            raise rsn.Refused("no keys yet")
        return mac.Frame(keys.open(f.octets))
    except rsn.Refused as e:
        h.note("            drops it: %s" % e)
        return None


def AccessPoint(h, interval_tu, channel, wpa=None, then=None):
    """The software of an access point: beacons, answers probes, authenticates and associates anybody, returns data;
    passes on what is for all.  wpa: the passphrase of a WPA2 network."""
    next_beacon = 60.0
    joined = {}
    more, cap = rsn.RSNE if wpa else b"", capability(wpa)
    h.gtk, h.group_pn = rsn.Dice(b"group key" + h.me)(16), 0

    def message(who):
        m = joined[who]
        h.send(mac.data(who, h.me, h.me, m.ends.message(), nav(6), from_ds=True, seq=h.next_seq()), 6)
        m.due = h.now + AGAIN
    while True:
        if h.now >= next_beacon:
            h.send(mac.beacon(h.me, SSID, channel, int(h.now), interval_tu, h.next_seq(), capability=cap, more=more), 6)
            next_beacon += interval_tu * 1024.0
        for who, m in joined.items():
            if m.due is not None and not m.ready and h.now >= m.due:
                message(who)
        wake = min([next_beacon] + [m.due for m in joined.values() if m.due is not None and not m.ready])
        got = h.wait(wake) if h.now < wake else None
        if not got or not got[1].ok or got[1].type == mac.CTRL:
            continue
        rate, f = got
        if f.type == mac.MGMT and f.subtype == mac.PROBE_REQ and f.elements.get(mac.E_SSID) in (b"", SSID):
            h.send(mac.probe_response(h.me, f.addr2, SSID, channel, nav(6), int(h.now), interval_tu, h.next_seq(), capability=cap, more=more), 6)
        elif f.addr1 != h.me:
            continue
        elif f.type == mac.MGMT and f.subtype == mac.AUTH and f.fixed.get("transaction") == 1:
            h.send(mac.authentication(f.addr2, h.me, h.me, 2, nav(6), 0, h.next_seq()), 6)
        elif f.type == mac.MGMT and f.subtype == mac.ASSOC_REQ:
            joined[f.addr2] = Member(h, f.addr2, wpa, f.elements.get(rsn.E_RSN))
            h.send(mac.association_response(h.me, f.addr2, 1, nav(6), 0, h.next_seq(), capability=cap), 6)
            if wpa:
                message(f.addr2)
            elif then:                                    # as a Client's: goes on with then(h, station), and beacons no more
                return then(h, f.addr2)
        elif f.type == mac.DATA and f.subtype == mac.DATA_DATA and f.addr2 in joined:
            m = joined[f.addr2]
            f = opened(h, f, m.keys, wpa)
            if f is None:
                continue
            if wpa and rsn.Message.of(f.body) is not None:
                try:
                    if m.ends.take(f.body):
                        message(f.addr2)
                except rsn.Refused as e:
                    h.note("            refuses it: %s" % e)
            elif not m.ready and "clear" not in h.mistakes:
                continue
            elif f.addr3 == mac.BROADCAST:
                h.send(mac.data(mac.BROADCAST, f.addr2, h.me, f.body, 0, from_ds=True, seq=h.next_seq()), 6, m.keys)
            else:
                for p in returned(f.body):
                    h.send(mac.data(f.addr2, h.me, h.me, p, nav(rate), from_ds=True, seq=h.next_seq()), rate, m.keys)


def Client(h, then=None, wpa=None):
    """The software of a station: finds the network, joins, returns data; or goes on with then(h, bssid)."""
    bssid, state, again = None, "scan", 0.0
    ends = None
    more, cap = rsn.RSNE if wpa else b"", capability(wpa)
    while True:
        got = h.wait(again if state in ("probe", "auth", "assoc") else h.now + 1e5)
        if got is None:
            if state == "probe":
                h.send(mac.probe_request(h.me, SSID, h.next_seq()), 6)
            elif state == "auth":
                h.send(mac.authentication(bssid, h.me, bssid, 1, nav(6), 0, h.next_seq()), 6)
            elif state == "assoc":
                h.send(mac.association_request(bssid, h.me, SSID, nav(6), seq=h.next_seq(), capability=cap, more=more), 6)
            again = h.now + 1500.0
            continue
        rate, f = got
        if not f.ok or f.type == mac.CTRL:
            continue
        if state == "scan" and f.type == mac.MGMT and f.subtype == mac.BEACON and f.elements.get(mac.E_SSID) == SSID:
            bssid, state, again = f.addr3, "probe", h.now + 1.0
            if wpa:
                ends = rsn.Supplicant(rsn.psk(wpa, SSID), h.me, bssid, mac.element(rsn.E_RSN, f.elements.get(rsn.E_RSN, b"")), faults=h.mistakes)
        elif f.addr1 != h.me and not (state == "joined" and f.addr1 == mac.BROADCAST and f.type == mac.DATA and f.addr2 == bssid):
            continue
        elif state == "probe" and f.type == mac.MGMT and f.subtype == mac.PROBE_RESP:
            state, again = "auth", h.now + 60.0
        elif state == "auth" and f.type == mac.MGMT and f.subtype == mac.AUTH and f.fixed.get("status") == 0:
            state, again = "assoc", h.now + 60.0
        elif state == "assoc" and f.type == mac.MGMT and f.subtype == mac.ASSOC_RESP and f.fixed.get("status") == 0:
            state = "joined"
            if then:
                return then(h, bssid)
        elif state == "joined" and f.type == mac.DATA and f.subtype == mac.DATA_DATA:
            f = opened(h, f, ends and ends.keys, wpa)
            if f is None:
                continue
            if wpa and rsn.Message.of(f.body) is not None:
                try:
                    p = ends.take(f.body)
                    if p:                                 # (in the clear: the access point has not put the keys in place yet)
                        h.send(mac.data(bssid, h.me, bssid, p, nav(6), to_ds=True, seq=h.next_seq()), 6)
                except rsn.Refused as e:
                    h.note("            refuses it: %s" % e)
            elif ends and not ends.keys and "clear" not in h.mistakes:
                continue
            else:
                for p in returned(f.body):
                    h.send(mac.data(bssid, h.me, bssid, p, nav(rate), to_ds=True, seq=h.next_seq()), rate, ends and ends.keys)


# ---------------------------------------------------------------------------------------------- the tests
def is_frame(kind, sub, src=None, to=None):
    return lambda r: (r.fcs_ok and r.frame.type == kind and r.frame.subtype == sub and (src is None or r.frame.addr2 == src)
                      and (to is None or r.frame.addr1 == to))


def payload(n, size, head=b"E"):
    """n tells the answers apart"""
    return mac.llc_snap(ETHERTYPE, (head + struct.pack("<H", n) + bytes((7 * i + n) & 255 for i in range(size)))[:max(size, len(head) + 2)])


def gaps_line(gaps):
    return "%.2f to %.2f us" % (min(gaps), max(gaps))


def own_evm(evm, dbm):
    """EVM without what the tester's receiver adds -> (dB, the part taken off, dB).  Its noise is -96 dBm in 20 MHz, on
    52 of 64 lines; 1.69: the noise in its channel estimate and pilots (../rt/wifi_rt.py)."""
    floor = 1.69 * 10 ** ((NOISE_DBM - dbm) / 10) * 52 / 64
    return 10 * math.log10(max(10 ** (evm / 10) - floor, 1e-5)), 10 * math.log10(floor)


def data_tests(s, rep, dut, frame):
    """What is the same whichever part the device has.  frame(payload, retry=False, to=dut): a data frame to it."""
    back = is_frame(mac.DATA, mac.DATA_DATA, dut, s.me)
    n = 0
    rates, mute, lost, wrong, evm, hidden = {}, [], [], [], {}, []
    for rate in RATES:                                    # there and back at every rate
        n += 1
        p = payload(n, 80)
        r = s.send(frame(p), rate)
        if r.gap is None:
            mute.append(rate)
        else:
            rates[rate] = r.ack_rate
        a = s.wait(back, 1500)
        if a is None:
            lost.append(rate)
        else:
            own, floor = own_evm(a.evm, a.dbm)
            if floor < EVM_LIMIT[a.rate] - 3:
                evm[a.rate] = max(evm.get(a.rate, -99), own)
            else:
                hidden.append(a.rate)
            if a.frame.body != p or a.rate != rate and not s.picks:
                wrong.append(rate)
    rep.add(not mute, "ack", "data at %d of %d rates acknowledged%s" % (len(RATES) - len(mute), len(RATES), "; not at %s Mb/s" % ", ".join(map(str, mute)) if mute else ""))
    gaps = [g - s.flight for g in s.gaps]                 # the joining's among them
    if gaps:
        rep.add(all(abs(g - SIFS) <= 0.9 for g in gaps), "ack time", "%s after the frame; 16 within 0.9" % gaps_line(gaps))
    if rates:
        off = {k: v for k, v in rates.items() if v != mac.ack_rate(k)}
        rep.add(not off, "ack rate", "as the basic rates ask" if not off else ", ".join("%d for %d (%d)" % (v, k, mac.ack_rate(k)) for k, v in off.items()) + " Mb/s: sent for frame (due)")
    rep.add(not lost and not wrong, "echo", "%d of %d frames came back%s" % (len(RATES) - len(lost), len(RATES), "" if not wrong else "; changed at %s Mb/s" % wrong))
    if hidden:
        rep.add(None, "tx quality", "not judged at %s Mb/s: the tester's own noise hides it at this level" % ", ".join(map(str, hidden)))
    if evm:
        bad = [k for k, v in evm.items() if v > EVM_LIMIT[k]]
        rep.add(not bad, "tx quality", "EVM " + ", ".join("%d: %.0f" % kv for kv in sorted(evm.items())) + " dB (rate: value)" + ("; over the limit at %s" % bad if bad else ""))

    n += 1                                                # who is not to be answered
    r = s.send(frame(payload(n, 60), to=bytes.fromhex("0200000000aa")), 12)
    rep.add(r.gap is None, "not for it", "a frame for another address: %s" % ("no ACK" if r.gap is None else "ACK after %.1f us" % r.gap))
    f = bytearray(frame(payload(n, 60)))
    f[-1] ^= 0x10
    r = s.send(bytes(f), 12)
    rep.add(r.gap is None, "bad FCS", "%s" % ("no ACK" if r.gap is None else "ACK after %.1f us" % r.gap))

    rts = mac.finish(mac.header(mac.CTRL, mac.RTS, dut, s.me, duration=200))
    r = s.send(rts, 24, ack=False)
    c = s.wait(is_frame(mac.CTRL, mac.CTS, to=s.me), 80)
    rep.add(c is not None and abs(c.start - r.end - s.flight - SIFS) <= 0.9, "rts", "no CTS" if c is None else "CTS after %.2f us" % (c.start - r.end - s.flight))

    n += 1                                                # its retries
    s.put("set ack 0")
    p = payload(n, 80)
    s.send(frame(p), 24)
    copies, more = [], s.wait(back, 1500)
    while more:
        copies.append(more)
        more = s.wait(back, 10500)                        # (a window of 1023 slots, and the frame)
    s.put("set ack 1")
    if copies:
        flags = [bool(c.frame.flags & mac.RETRY) for c in copies]
        good = len(copies) >= 2 and not flags[0] and all(flags[1:]) and len(set(c.frame.seq for c in copies)) == 1
        rep.add(good, "retry", "left without an ACK it sends %d time(s) at %s Mb/s, retry bit %s, sequence %s" % (
            len(copies), ", ".join(str(c.rate) for c in copies), "".join("01"[f] for f in flags), sorted(set(c.frame.seq for c in copies))))
    else:
        rep.add(False, "retry", "nothing to be heard")

    n += 1                                                # its access to the channel, the tester quiet between
    count = 10
    s.send(frame(mac.llc_snap(ETHERTYPE, b"B" + bytes([count]) + bytes(60))), 24)
    waits, last = [], None
    got = 0
    while got < count:
        a = s.wait(lambda r: r.fcs_ok and r.frame.addr2 == dut, 2500)      # (its beacons come in between)
        if a is None:
            break
        got += back(a)
        if last is not None:
            waits.append(a.start - last)
        last = a.end if a.frame.addr1[0] & 1 else a.end + SIFS + airtime(mac.ack_rate(a.rate), 14) if a.answered else None
    if len(waits) >= 5:
        rep.add(min(waits) >= DIFS - 0.9, "difs", "between its frames %s after the ACK; 34 at least" % gaps_line(waits))
        slots = sorted(set(int(round((w - DIFS) / SLOT)) for w in waits))
        rep.add(len(slots) >= 3 and max(slots) <= 15 and min(slots) >= 0, "backoff", "%d gaps, in slots after DIFS: %s; 0 to 15 at random" % (len(waits), slots))
    else:
        rep.add(False, "difs", "%d of %d queued frames heard" % (got, count))

    # deferring: with a frame queued, a long one for somebody else starts right after an ACK.  Several tries: a device
    # may wait long enough by chance
    waits, blind = [], 0
    for _ in range(4):
        s.send(frame(mac.llc_snap(ETHERTYPE, b"B" + bytes([2]) + bytes(60))), 24)
        a = s.wait(back, 2500)
        if a and a.answered:
            t = a.end + SIFS + airtime(mac.ack_rate(a.rate), 14) + 2.0
            busy = s.send(mac.data(bytes.fromhex("0200000000aa"), s.me, dut, bytes(200), 0), 6, at=t, ack=False)
            b = s.wait(back, 2500)
            if b:
                waits.append(b.start - busy.end)
                # (a frame that went out meanwhile the tester could not hear, but no ACK came for it: this one is a retry)
                blind += bool(b.frame.flags & mac.RETRY)
        while s.wait(back, 1000):
            pass
    if waits:
        rep.add(min(waits) >= DIFS - 0.9 and not blind, "defer", "the channel busy with another's frame, its next starts %s after that; 34 at least%s" % (
            ", ".join("%.1f" % w for w in waits) + " us", "; %d of them retries: the first went out meanwhile" % blind if blind else ""))
    else:
        rep.add(False, "defer", "no queued frame heard")

    for size in range(100, 106):                          # every OFDM symbol there?  The tail bits' among them
        n += 1
        s.send(frame(payload(n, size)), 6)
        s.wait(back, 2000)
    acknowledgement(s, rep, dut, frame)
    mine = [r for r in s.heard if r.frame.addr2 == dut or (r.frame.type == mac.CTRL and r.frame.addr1 == s.me)]
    short = sorted(set((len(r.octets), r.rate) for r in mine if r.last < -6))
    rep.add(not short, "last symbol", "there in all %d frames" % len(mine) if not short else "missing in frames of %s" % ", ".join("%d octets at %d Mb/s" % x for x in short[:8]))


def acknowledgement(s, rep, dut, frame):
    """QoS data says itself how it is to be acknowledged.  (To a device that has not said it knows QoS: one that takes
    such frames has to read all of that field; one that does not acknowledge them at all is not judged.)"""
    plain = mac.Frame(frame(payload(0, 60)))

    def got(policy, tries=3):
        out = []
        for _ in range(tries):
            f = mac.data(dut, s.me, plain.addr3, payload(0, 60), nav(24) if policy == mac.NORMAL_ACK else 0, to_ds=bool(plain.flags & mac.TO_DS),
                         from_ds=bool(plain.flags & mac.FROM_DS), seq=s.next_seq(), tid=mac.VOICE_TID, policy=policy)
            out.append(s.send(s.seal(f), 24).gap)            # (it listens for an ACK, wanted or not)
            s.sleep(60)
        return out
    asked = got(mac.NORMAL_ACK)
    if all(g is None for g in asked):
        rep.add(None, "qos ack", "QoS data that asks for an ACK gets none: nothing to be said of the others")
        return
    rep.add(True, "qos ack", "QoS data that asks for an ACK: %d of 3 acknowledged" % sum(g is not None for g in asked))
    for policy, step, what in ((mac.NO_ACK, "no ack", "QoS data with No Ack"), (mac.BLOCK_ACK, "block ack", "QoS data left to a Block Ack")):
        g = [x for x in got(policy) if x is not None]
        rep.add(not g, step, "%s: %s" % (what, "none of 3 acknowledged" if not g else "%d of 3 acknowledged all the same" % len(g)))


def carrier(s, rep, dut, hz):
    c = [r.cfo / hz * 1e6 for r in s.heard if r.frame.addr2 == dut]
    if c:
        rep.add(max(map(abs, c)) <= 25, "carrier", "%+.1f to %+.1f ppm; 25 at most at 2.4 GHz" % (min(c), max(c)))



# ------------------------------------------------------------------------------------------------ the tests of WPA2
def says_wpa2(f):
    """What a frame's RSN element says -> right?, words"""
    e = f.elements.get(rsn.E_RSN)
    if e is None:
        return False, "no RSN element"
    try:
        version, group, pair, akm, _ = rsn.rsne_of(e)
    except rsn.Refused as x:
        return False, str(x)
    private = bool(f.fixed.get("capability", 0) & mac.CAP_PRIVACY)
    ok = version == 1 and rsn.CCMP in pair and rsn.AKM_PSK in akm
    return ok and private, "%s%s" % ("CCMP with a preshared key" if ok else "version %d, group %s, pairwise %s, keys %s" % (
        version, group.hex(), ",".join(x.hex() for x in pair), ",".join(x.hex() for x in akm)), "" if private else ", but no Privacy bit")


def hear(s, dut, number, within):
    """The next message of the handshake with that number -> its body, or None"""
    def want(r):
        try:
            m = rsn.Message.of(r.frame.body) if r.fcs_ok and r.frame.type == mac.DATA and r.frame.addr2 == dut and r.frame.addr1 == s.me else None
        except rsn.Refused:
            return False
        return m is not None and m.number == number
    r = s.wait(want, within)
    return r and r.frame.body


def tell(s, dut, body, to_ds):
    seq = s.next_seq()
    f = mac.data(dut, s.me, dut if to_ds else s.me, body, nav(6), to_ds=to_ds, from_ds=not to_ds, seq=seq)
    return s.persist(lambda again: retry(f, again), 6)[0]


def shake_station(s, rep, dut, wpa, ap_rsne, rejoin):
    """The tester joins with the handshake -> done?  rejoin(): authenticates and associates once more"""
    me = rsn.Supplicant(rsn.psk(wpa, SSID), s.me, dut, ap_rsne)
    stranger = rsn.Supplicant(rsn.psk(b"not the passphrase", SSID), s.me, dut, ap_rsne)
    first = hear(s, dut, 1, 10000)
    if not first:
        return rep.add(False, "handshake", "message 1 does not come")
    tell(s, dut, stranger.take(first), True)
    third = hear(s, dut, 3, 1500)
    rep.add(third is None, "passphrase", "an answer made with a wrong one is %s" % ("not taken" if third is None else "taken"))
    try:
        tell(s, dut, me.take(first), True)
        third = hear(s, dut, 3, 10000)
        if not third:                                     # one that takes no second answer to the same message: joining again starts anew
            rejoin()
            first = hear(s, dut, 1, 10000)
            if first:
                tell(s, dut, me.take(first), True)
                third = hear(s, dut, 3, 10000)
        if not third:
            return rep.add(False, "handshake", "message 3 does not come")
        me.take(third)                                    # and the fourth is not sent
        again = hear(s, dut, 3, s.patience)
        if not again:
            return rep.add(False, "handshake", "message 3 does not come again when the fourth is missing")
        tell(s, dut, me.take(again), True)
    except rsn.Refused as e:
        return rep.add(False, "handshake", str(e))
    s.keys, s.peer = me.keys, dut
    s.sleep(200)
    return rep.add(True, "handshake", "four messages, the third again when the fourth did not come")


def shake_access_point(s, rep, dut, wpa, rsne):
    """The tester is the access point -> its end of the handshake, or None"""
    me = rsn.Authenticator(rsn.psk(wpa, SSID), s.me, dut, rsne, rsn.Dice(b"group key" + s.me)(16))
    try:
        for _ in range(3):
            tell(s, dut, me.message(), False)
            second = hear(s, dut, 2, 4000)
            if second:
                break
        else:
            rep.add(False, "handshake", "message 2 does not come")
            return None
        me.take(second)
        kck, bad = me.k[0], None
        me.k = (bytes(16),) + me.k[1:]                    # one that does not know the passphrase
        bad = me.message()
        me.k = (kck,) + me.k[1:]
        tell(s, dut, bad, False)
        fourth = hear(s, dut, 4, 1500)
        rep.add(fourth is None, "passphrase", "a message 3 with a wrong MIC is %s" % ("not taken" if fourth is None else "taken"))
        for _ in range(3):
            tell(s, dut, me.message(), False)
            fourth = hear(s, dut, 4, 4000)
            if fourth:
                break
        else:
            rep.add(False, "handshake", "message 4 does not come")
            return None
        me.take(fourth)
    except rsn.Refused as e:
        rep.add(False, "handshake", str(e))
        return None
    s.keys, s.peer = me.keys, dut
    rep.add(True, "handshake", "four messages")
    s.sleep(100)
    return me


def protection(s, rep, dut, to_ds, ends):
    """What a device does with frames that it must not take, and with those for all; its own packet numbers over the run."""
    back = is_frame(mac.DATA, mac.DATA_DATA, dut)
    n = 200
    acks = False                                          # does it acknowledge data at all?  (if not, that is said elsewhere)

    def plain(again=False, everybody=False):
        nonlocal n
        n += 1
        p = payload(n, 60)
        to = mac.BROADCAST if everybody else dut
        return p, mac.data(to, s.me, dut if to_ds else s.me, p, 0 if everybody and not to_ds else nav(12), to_ds=to_ds, from_ds=not to_ds, seq=s.next_seq(), retry=again)

    def comes_back(p, f, ack=True):
        nonlocal acks
        acks |= s.send(f, 12, ack=ack).gap is not None
        return s.wait(lambda r: back(r) and r.frame.body == p, 2500)

    def renumbered(f):
        """The same under another sequence number: the MIC still holds."""
        h = bytearray(f[:-4])
        h[22:24] = struct.pack("<H", s.next_seq() << 4)
        return mac.finish(bytes(h))
    p, f = plain(True)
    r = comes_back(p, s.seal(f))
    rep.add(r is not None, "retry bit", "a frame first heard as a retry is %s" % ("opened" if r else "not opened"))
    p, f = plain()
    f = s.seal(f)
    first, second = comes_back(p, f), comes_back(p, renumbered(f))
    rep.add(first is not None and second is None, "replay", "a recorded frame sent again under a new sequence number is %s" % (
        "taken" if second else "not taken" if first else "not taken, nor was the first"))
    p, f = plain()
    f = bytearray(s.seal(f)[:-4])
    f[45] ^= 1                                            # in the payload, behind LLC: it would come back changed
    s.send(mac.finish(bytes(f)), 12)
    r = s.wait(back, 2500)
    rep.add(r is None, "changed", "a frame changed on the way, its FCS right, is %s" % ("taken" if r else "not taken"))
    p = payload(n + 100, 1500)                            # the longest packet of a usual network, and 16 octets on top of it
    f = s.seal(mac.data(dut, s.me, dut if to_ds else s.me, p, nav(24), to_ds=to_ds, from_ds=not to_ds, seq=s.next_seq()))
    e = s.send(f, 24)
    r = s.wait(lambda r: back(r) and r.frame.body == p, 4000)
    rep.add(r is not None and (e.gap is not None or not acks), "full size", "a packet of 1500 octets, a frame of %d: %s, %s" % (
        len(f), "ACK" if e.gap is not None else "no ACK", "comes back" if r else "does not come back"))
    p, f = plain()
    r = comes_back(p, f)
    rep.add(r is None, "clear", "a frame without protection is %s" % ("taken" if r else "not taken"))
    p, f = plain(everybody=True)
    r = comes_back(p, s.seal(f), ack=to_ds)
    if to_ds:
        rep.add(r is not None and r.sealed and r.frame.addr1 == mac.BROADCAST, "group key", "a broadcast is %s" % ("passed on under it" if r and r.sealed else "not passed on"))
    else:
        rep.add(r is not None, "group key", "a broadcast under it is %s" % ("taken" if r else "not taken"))
        # the third message again, as when the fourth was lost: the keys it brings are in use, their numbers must go on
        ends.state = 3
        tell(s, dut, ends.message(), False)
        fourth = hear(s, dut, 4, 4000)
        had = len(s.wrong)
        p, f = plain()
        r = comes_back(p, s.seal(f))
        rep.add(r is not None and len(s.wrong) == had, "message 3", "again, late: %s; data after it %s" % ("answered" if fourth else "no answer", "come back" if r and len(s.wrong) == had else "come back, " + s.wrong[-1] if r else "do not come back"))
    p, f = plain()
    r = comes_back(p, s.seal(f))
    rep.add(r is not None, "still there", "after all that a good frame %s" % ("comes back" if r else "does not come back"))
    kinds = sorted(set(w.split(" after ")[0].rstrip("0123456789 ") if w.startswith("packet number") else w for w in s.wrong))
    rep.add(not s.wrong and s.opened > 0, "its frames", "%d protected, each opens, numbers rise, a retry is the same frame" % s.opened if not s.wrong else "%d opened, %d wrong: %s" % (
        s.opened, len(s.wrong), "; ".join(kinds)))


def test_access_point(s, rep, dut, hz, wpa=None):
    """The device is an access point; the tester joins it as a station."""
    more, cap = rsn.RSNE if wpa else b"", capability(wpa)
    s.begin()
    beacons = []
    while len(beacons) < 3:
        b = s.wait(is_frame(mac.MGMT, mac.BEACON, dut), 150000)
        if b is None:
            break
        beacons.append(b)
    if not rep.add(len(beacons) == 3, "beacon", "%d of 3 heard%s" % (len(beacons), "" if not beacons else ", %.1f dBm, EVM %.0f dB" % (beacons[0].dbm, beacons[0].evm))):
        return
    f = beacons[0].frame
    due = f.fixed["interval"] * 1.024
    steps = [(b.start - a.start) / 1e3 for a, b in zip(beacons, beacons[1:])]
    rep.add(all(abs(x - due) < 0.4 for x in steps) and f.elements.get(mac.E_SSID) == SSID, "beacon time",
            "every %s ms, says %.2f; ssid %r" % (", ".join("%.2f" % x for x in steps), due, f.elements.get(mac.E_SSID, b"").decode("latin1")))
    q = s.send(mac.probe_request(s.me, SSID, s.next_seq()), 6, ack=False)
    r = s.wait(is_frame(mac.MGMT, mac.PROBE_RESP, dut, s.me), 3000)
    rep.add(r is not None, "probe", "no answer" if r is None else "answered %.0f us after the request" % (r.start - q.end))
    if wpa:
        good, words = says_wpa2(f)
        if r is not None and good:
            good, words = says_wpa2(r.frame)
            words = "beacon and probe response: " + words if good else "probe response: " + words
        rep.add(good, "wpa2", words)

    def join():
        """-> for the authentication, for the association: (Sent, tries, answer)"""
        out = []
        for make, answer in ((lambda n: mac.authentication(dut, s.me, dut, 1, nav(6), 0, n), mac.AUTH),
                             (lambda n: mac.association_request(dut, s.me, SSID, nav(6), seq=n, capability=cap, more=more), mac.ASSOC_RESP)):
            seq = s.next_seq()
            out.append(s.persist(lambda again: retry(make(seq), again), 6) + (s.wait(is_frame(mac.MGMT, answer, dut, s.me), 3000),))
        return out
    (a, tries, r), second = join()
    rep.add(a.gap is not None and r is not None and r.frame.fixed.get("status") == 0, "authenticate",
            "%s; %s" % ("no ACK" if a.gap is None else "ACK (try %d)" % tries, "no answer" if r is None else "status %s" % r.frame.fixed.get("status")))
    a, tries, r = second
    if not rep.add(a.gap is not None and r is not None and r.frame.fixed.get("status") == 0, "associate",
                   "%s; %s" % ("no ACK" if a.gap is None else "ACK (try %d)" % tries, "no answer" if r is None else "status %s, id %d" % (
                       r.frame.fixed.get("status"), r.frame.fixed.get("aid", 0) & 0x3FFF))):
        return
    if wpa and not shake_station(s, rep, dut, wpa, mac.element(rsn.E_RSN, f.elements.get(rsn.E_RSN, b"")), join):
        return
    data_tests(s, rep, dut, lambda p, to=dut: s.seal(mac.data(to, s.me, to, p, nav(24), to_ds=True, seq=s.next_seq())))
    if wpa:
        protection(s, rep, dut, True, None)
    carrier(s, rep, dut, hz)


def test_client(s, rep, dut, hz, channel, interval_tu, wpa=None):
    """The device is a station; the tester is the access point it joins."""
    more, cap, asks = rsn.RSNE if wpa else b"", capability(wpa), None
    s.begin()
    me = s.me
    asked, state = [], "beacon"
    next_beacon, end = 200.0, 300000.0 if s.picks else 40000.0
    acks = {}
    while state != "joined" and s.now < end:
        if s.now >= next_beacon:
            s.send(mac.beacon(me, SSID, channel, int(s.now), interval_tu, s.next_seq(), capability=cap, more=more), 6, ack=False)
            next_beacon += interval_tu * 1024.0
            continue
        r = s.wait(lambda r: r.fcs_ok and r.frame.addr2 == dut and r.frame.type == mac.MGMT, next_beacon - s.now)
        if r is None:
            continue
        f, reply = r.frame, None
        if f.subtype == mac.PROBE_REQ:
            what = "probe"
            seq = s.next_seq()
            reply = mac.probe_response(me, dut, SSID, channel, nav(6), int(s.now), interval_tu, seq, capability=cap, more=more)
        elif f.subtype == mac.AUTH:
            what = "authenticate"
            reply = mac.authentication(dut, me, me, 2, nav(6), 0, s.next_seq())
        elif f.subtype == mac.ASSOC_REQ:
            what, asks = "associate", f
            reply = mac.association_response(me, dut, 1, nav(6), 0, s.next_seq(), capability=cap)
        if reply is None:
            continue
        asked.append(what)
        a, tries = s.persist(lambda again: retry(reply, again), 6)
        acks[what] = (a.gap, tries)
        if what == "associate" and a.gap is not None:
            state = "joined"
    for what in ("probe", "authenticate", "associate"):
        if what == "probe" and what not in asked and state == "joined" and s.picks:
            rep.add(None, what, "no request heard: it goes by the beacon, as it may")
        elif what not in asked:
            rep.add(False, what, "never asked for")
        else:
            gap, tries = acks[what]
            rep.add(gap is not None, what, "asked; the answer %s" % ("got no ACK in %d tries" % tries if gap is None else "acknowledged (try %d)" % tries))
    if state != "joined":
        return
    s.sleep(100)
    if wpa:
        if not rep.add(*(lambda ok, words: (ok, "wpa2", "association request: " + words))(*says_wpa2(asks))):
            return
        ends = shake_access_point(s, rep, dut, wpa, mac.element(rsn.E_RSN, asks.elements[rsn.E_RSN]))
        if not ends:
            return
    data_tests(s, rep, dut, lambda p, to=dut: s.seal(mac.data(to, me, me, p, nav(24), from_ds=True, seq=s.next_seq())))
    if wpa:
        protection(s, rep, dut, False, ends)
    carrier(s, rep, dut, hz)


def retry(frame, again):
    """The frame, with its Retry bit when it goes out again."""
    if not again:
        return frame
    f = bytearray(frame[:-4])
    f[1] |= mac.RETRY
    return bytes(f) + mac.fcs(f)


def run_tests(d, cmd, env, part, me, device, hz, channel=6, beacon=3, power=0.0, verbose=False, metres=0.0, wpa=None, linux=None, driver=None):
    """Runs the simulation `cmd` in d with the tester's script and the device's beside it.  device: a DeviceHost or
    StationHost.  wpa: a passphrase, for a WPA2 network.  linux: the arguments kernel and tools of
    linux_host.on_linux, for Linux in place of the device's script.  driver: a script with the arguments of on_linux for a Link
    "driver", if Linux is to be there, at the device's registers, and not where its frames come in.  -> the Report; `took`: simulated ms and seconds"""
    rep = Report()
    s = Station(d, me, power, verbose=verbose)
    s.flight = 2 * metres / 299.792458
    if linux:
        from linux_host import on_linux
        s.picks, s.patience = True, 130000.0
        beacon = max(beacon, 15) if part == "ap" else 100          # (15: the least hostapd takes; a station misses none in between)
        if driver:
            low = Link(d, "driver", os.path.join(d, "driver.log"))
            low.where = d
            device.run(lambda h: [h.wait(1e12) for _ in iter(int, 1)])      # nothing comes that way
        else:
            low = device
        low.run(driver or on_linux, part, device.me, SSID.decode(), channel, beacon, wpa and wpa.decode(), *linux)
    if part == "ap":
        if not linux:
            device.run(AccessPoint, beacon, channel, wpa)
        s.run(test_access_point, rep, device.me, hz, wpa)
    else:
        if not linux:
            device.run(Client, None, wpa)
        s.run(test_client, rep, device.me, hz, channel, beacon, wpa)
    t0 = time.time()
    r = subprocess.run(cmd, cwd=d, env=dict(env, WIFI_TESTER_DIR=d), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    with open(os.path.join(d, "nvc.log"), "w") as f:
        f.write(r.stdout)
    s.thread.join(5)
    device.thread.join(5)
    if driver:
        low.thread.join(5)
    trouble = [e[-1500:] for e in (s.error, device.error, driver and low.error) if e]
    trouble += [l for l in r.stdout.splitlines() if ("rror" in l or "atal" in l or "ailure" in l or "time is up" in l) and "End of Simulation" not in l][-10:]
    if r.returncode or trouble:
        raise SystemExit("%s: nvc ended with %d\n%s\n(%s/nvc.log)" % (part, r.returncode, "\n".join(trouble), d))
    rep.took = s.now / 1e3, time.time() - t0
    return rep
