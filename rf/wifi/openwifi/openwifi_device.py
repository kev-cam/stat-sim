#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
openwifi_device.py -- openwifi_device.cpp from Python: a Device takes and gives samples at 20 MS/s and a host's frames.

Air is a device's surroundings: what is put on it at a time reaches the device with a receiver's noise, and what the device sends
comes back as bursts, decoded by ../wifi_phy.py.  Times are us at the device's converters (the pins to the AD9361, whose filters
add some 0.7 us there and back: 32 taps at 40 MHz to receive, half-band filters both ways).
"""
import ctypes
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
import wifi_mac as mac          # noqa: E402
import wifi_phy as phy          # noqa: E402

BLOCK = {"rx_intf": 0, "openofdm_rx": 1, "xpu": 2, "openofdm_tx": 3, "tx_intf": 4}
STATES = ("idle", "prepare ack", "send ack", "send block ack", "wait own end", "wait ack signal", "receive ack")
QUIET = 60                      # samples of nothing that end a burst


class Received:
    def __init__(self, octets, meta):
        self.octets = octets    # the FCS among them, its last octet lost
        self.rate, self.ht, self.fcs_ok, self.dbm, self.at = int(meta[0]), bool(meta[1]), bool(meta[2]), int(meta[3]), meta[4]


class Done:
    def __init__(self, meta):
        self.id, self.acked, self.retries, self.slots, self.cw, self.at = int(meta[0]), bool(meta[1]), int(meta[2]), int(meta[3]), int(meta[4]), meta[5]


class Device:
    def __init__(self, library, me, mhz=2437, gain=40):
        os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(library))))        # its tables are there
        self.lib = ctypes.CDLL(library)
        self.lib.openwifi_new.restype = ctypes.c_void_p
        self.d = ctypes.c_void_p(self.lib.openwifi_new(bytes(me), mhz, gain))
        self.me = me

    def close(self):
        self.lib.openwifi_delete(self.d)

    def bssid(self, a):
        self.lib.openwifi_set_bssid(self.d, bytes(a))

    def write(self, block, reg, value):
        self.lib.openwifi_write(self.d, BLOCK[block], reg, ctypes.c_uint32(value))

    def send(self, frame, rate, ack=True, tries=7):
        """frame: without the FCS -> its number, 0 to 63"""
        n = self.lib.openwifi_send(self.d, bytes(frame), len(frame), rate, int(ack), tries)
        if n < 0:
            raise ValueError("a frame openwifi cannot send")
        return n

    def run(self, x):
        """12 bit samples in -> 16 bit samples out, the probe word of each (openwifi_device.cpp)"""
        i = np.empty((len(x), 2), np.int16)
        i[:, 0], i[:, 1] = np.clip(np.round(x.real), -2048, 2047), np.clip(np.round(x.imag), -2048, 2047)
        o, p = np.empty((len(x), 2), np.int16), np.empty(len(x), np.uint32)
        self.lib.openwifi_run(self.d, len(x), i.ctypes.data_as(ctypes.c_void_p), o.ctypes.data_as(ctypes.c_void_p), p.ctypes.data_as(ctypes.c_void_p))
        return o[:, 0] + 1j * o[:, 1], p

    def received(self):
        out, b, m = [], np.empty(4096, np.uint8), np.empty(6)
        while True:
            n = self.lib.openwifi_received(self.d, b.ctypes.data_as(ctypes.c_void_p), len(b), m.ctypes.data_as(ctypes.c_void_p))
            if n < 0:
                return out
            out.append(Received(b[:n].tobytes(), m))

    def done(self):
        out, m = [], np.empty(6)
        while self.lib.openwifi_done(self.d, m.ctypes.data_as(ctypes.c_void_p)):
            out.append(Done(m))
        return out


class Burst:
    """What the device sent: start and end in us; frame None if nobody could read it"""

    def __init__(self, start, x):
        self.start, self.x = start, x
        r = phy.decode(np.concatenate([np.zeros(100), x / 4096.0, np.zeros(200)]))
        self.rate, self.octets = r.rate, r.psdu
        self.end = start + (1e6 * phy.txtime(r.rate, r.length) if r.ok else len(x) / 20)
        self.frame = mac.Frame(r.psdu) if r.ok and mac.fcs_ok(r.psdu) else None
        self.evm_db = r.evm_db

    def __repr__(self):
        return "%.2f to %.2f us: %s" % (self.start, self.end, "%g Mb/s, %r" % (self.rate, self.frame) if self.frame else "not readable")


class Air:
    def __init__(self, device, noise=3.0, seed=1):
        self.dev, self.noise, self.rng = device, noise, np.random.default_rng(seed)
        self.n = 0              # samples gone by
        self.coming = []        # (first sample, samples) on their way to the device
        self.open = []          # pieces of the burst going on
        self.quiet = 0
        self.probe = []
        self.keep = False
        self.received, self.done = [], []

    @property
    def now(self):
        return self.n / 20

    def put(self, at, x):
        """Samples that start at `at` us (a whole sample is 0.05) -> when they end"""
        k = int(round(at * 20))
        if k < self.n:
            raise ValueError("%.2f us is gone by, it is %.2f" % (at, self.now))
        self.coming.append((k, x))
        return k / 20 + len(x) / 20

    def frame(self, at, octets, rate, level=300.0):
        """A frame that starts at `at` -> when it ends"""
        x = phy.encode(octets, rate).samples()
        self.put(at, x * (level / np.sqrt(np.mean(abs(x) ** 2))))
        return round(at * 20) / 20 + 1e6 * phy.txtime(rate, len(octets))

    def step(self, n=20):
        """-> the bursts that ended"""
        x = self.rng.normal(0, self.noise, n) + 1j * self.rng.normal(0, self.noise, n)
        rest = []
        for k, s in self.coming:
            a, b = max(k, self.n), min(k + len(s), self.n + n)
            if a < b:
                x[a - self.n:b - self.n] += s[a - k:b - k]
            if k + len(s) > self.n + n:
                rest.append((k, s))
        self.coming = rest
        o, p = self.dev.run(x)
        if self.keep:
            self.probe.append(p)
        out = []
        on = np.nonzero(o)[0]
        if len(on) or self.open:
            if not self.open:
                self.start = self.n + on[0]
                o = o[on[0]:]
                on = on - on[0]
            self.open.append(o)
            self.quiet = len(o) - 1 - on[-1] if len(on) else self.quiet + len(o)
            if self.quiet >= QUIET:
                y = np.concatenate(self.open)
                out.append(Burst(self.start / 20, y[:len(y) - self.quiet]))
                self.open = []
        self.n += n
        self.received += self.dev.received()
        self.done += self.dev.done()
        return out

    def until(self, us, most=None):
        """Runs to a time, or until so many bursts have ended -> the bursts"""
        out = []
        while self.now < us and (most is None or len(out) < most):
            out += self.step(max(1, min(20, int(round(us * 20)) - self.n)))
        return out
