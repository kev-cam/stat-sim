#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
wifi_rsn.py -- WPA2 with a passphrase (RSN: CCMP and the preshared key), on the frames of wifi_mac.py.

  RSNE, rsne_of           the element by which a network and a station say what they do
  psk, ptk                the passphrase -> the pairwise master key -> the keys of one association
  Keys                    the keys in use: seal() a frame, open() one; packet numbers, replays
  Authenticator, Supplicant     the two ends of the 4-way handshake: messages in, messages out, no radio and no clock

    wifi_rsn.py check     the test vectors of the standard, and an exchange recorded from Linux (rsn_linux.txt)

It follows IEEE Std 802.11-2012: 8.4.2.27 (RSNE), 11.4.3 (CCMP), 11.6 (keys and handshake), Annex M (vectors).  Only the
standard library is used; the AES is plain and slow, and not for use where secrets matter.  Nonces and group keys come from
a seed, so that a run is the same every time: right for a simulation, wrong for a network.
"""
import hashlib
import hmac
import os
import struct
import sys

import wifi_mac as mac

ETH_EAPOL = 0x888E
E_RSN = 48
CCMP, AKM_PSK = b"\x00\x0f\xac\x04", b"\x00\x0f\xac\x02"
RSNE = mac.element(E_RSN, struct.pack("<H", 1) + CCMP + struct.pack("<H", 1) + CCMP + struct.pack("<H", 1) + AKM_PSK + struct.pack("<H", 0))
# key information
VERSION_AES, PAIRWISE, INSTALL, KEY_ACK, KEY_MIC, SECURE, ERROR, REQUEST, ENCRYPTED = 2, 1 << 3, 1 << 6, 1 << 7, 1 << 8, 1 << 9, 1 << 10, 1 << 11, 1 << 12


class Refused(Exception):
    """A frame or message that is not to be taken, and why."""


# ------------------------------------------------------------------------------------------------- AES-128
def _tables():
    p = q = 1
    box = [0] * 256
    while True:
        p ^= (p << 1) & 255 ^ (0x1B if p & 128 else 0)           # p times 3, q divided by 3
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 255
        if q & 128:
            q ^= 9
        r = q | q << 8
        box[p] = (q ^ r >> 7 ^ r >> 6 ^ r >> 5 ^ r >> 4) & 255 ^ 0x63
        if p == 1:
            break
    box[0] = 0x63
    return box


SBOX = _tables()
UNBOX = [0] * 256
for _i, _v in enumerate(SBOX):
    UNBOX[_v] = _i


def _x2(a):
    return (a << 1) & 255 ^ (0x1B if a & 128 else 0)


T = [_x2(s) << 24 | s << 16 | s << 8 | _x2(s) ^ s for s in SBOX]


class Aes:
    def __init__(self, key):
        assert len(key) == 16
        w, rc = list(struct.unpack(">4I", key)), 1
        for i in range(4, 44):
            t = w[-1]
            if i % 4 == 0:
                t = (t << 8 | t >> 24) & 0xFFFFFFFF
                t = SBOX[t >> 24] << 24 | SBOX[t >> 16 & 255] << 16 | SBOX[t >> 8 & 255] << 8 | SBOX[t & 255]
                t ^= rc << 24
                rc = _x2(rc)
            w.append(w[-4] ^ t)
        self.w = w

    def encrypt(self, block):
        w = self.w
        a = [x ^ k for x, k in zip(struct.unpack(">4I", block), w)]
        for r in range(4, 40, 4):
            a = [T[a[i] >> 24] ^ self._r(T[a[(i + 1) & 3] >> 16 & 255], 8) ^ self._r(T[a[(i + 2) & 3] >> 8 & 255], 16)
                 ^ self._r(T[a[(i + 3) & 3] & 255], 24) ^ w[r + i] for i in range(4)]
        return struct.pack(">4I", *[(SBOX[a[i] >> 24] << 24 | SBOX[a[(i + 1) & 3] >> 16 & 255] << 16 | SBOX[a[(i + 2) & 3] >> 8 & 255] << 8
                                     | SBOX[a[(i + 3) & 3] & 255]) ^ w[40 + i] for i in range(4)])

    @staticmethod
    def _r(x, n):
        return (x >> n | x << 32 - n) & 0xFFFFFFFF

    def decrypt(self, block):
        """Only the key wrap needs it."""
        def mul(a, b):
            r = 0
            while b:
                if b & 1:
                    r ^= a
                a, b = _x2(a), b >> 1
            return r
        rk = [struct.pack(">4I", *self.w[4 * r:4 * r + 4]) for r in range(11)]
        s = [a ^ b for a, b in zip(block, rk[10])]
        for r in range(9, -1, -1):
            s = [UNBOX[s[(i - 4 * (i % 4)) % 16]] ^ rk[r][i] for i in range(16)]
            if r:
                s = [mul(s[c], m0) ^ mul(s[c // 4 * 4 + (c + 1) % 4], m1) ^ mul(s[c // 4 * 4 + (c + 2) % 4], m2) ^ mul(s[c // 4 * 4 + (c + 3) % 4], m3)
                     for c in range(16) for m0, m1, m2, m3 in ((14, 11, 13, 9),)]
        return bytes(s)


def wrap(kek, data):
    """The AES key wrap of RFC 3394."""
    aes, a, r = Aes(kek), b"\xa6" * 8, [data[i:i + 8] for i in range(0, len(data), 8)]
    for j in range(6):
        for i in range(len(r)):
            b = aes.encrypt(a + r[i])
            a, r[i] = struct.pack(">Q", struct.unpack(">Q", b[:8])[0] ^ (len(r) * j + i + 1)), b[8:]
    return a + b"".join(r)


def unwrap(kek, data):
    if len(data) < 24 or len(data) % 8:
        raise Refused("wrapped key data of %d octets" % len(data))
    aes, a, r = Aes(kek), data[:8], [data[i:i + 8] for i in range(8, len(data), 8)]
    for j in range(5, -1, -1):
        for i in range(len(r) - 1, -1, -1):
            b = aes.decrypt(struct.pack(">Q", struct.unpack(">Q", a)[0] ^ (len(r) * j + i + 1)) + r[i])
            a, r[i] = b[:8], b[8:]
    if a != b"\xa6" * 8:
        raise Refused("the key data do not unwrap")
    return b"".join(r)


def _ccm(aes, nonce, aad, text, sealing):
    """CCM with M = 8 and L = 2 -> the text turned over, the MIC of the plain text"""
    def pad(x):
        return x + bytes(-len(x) % 16)

    def xor(a, b):
        return (int.from_bytes(a, "big") ^ int.from_bytes(b, "big")).to_bytes(len(a), "big")
    keys = [aes.encrypt(b"\x01" + nonce + struct.pack(">H", i)) for i in range(1 + (len(text) + 15) // 16)]
    turned = xor(text, b"".join(keys[1:])[:len(text)]) if text else b""
    plain = text if sealing else turned
    x = aes.encrypt(b"\x59" + nonce + struct.pack(">H", len(text)))
    blocks = pad(struct.pack(">H", len(aad)) + aad) + pad(plain)
    for i in range(0, len(blocks), 16):
        x = aes.encrypt(xor(x, blocks[i:i + 16]))
    return turned, xor(x[:8], keys[0][:8])


# ------------------------------------------------------------------------------------------------- CCMP
def header_length(frame):
    return 24 + (6 if frame[1] & 3 == 3 else 0) + (2 if frame[0] & 0x80 else 0)


def _aad_nonce(frame, pn, muted=True):
    n = header_length(frame)
    qos, four = bool(frame[0] & 0x80), frame[1] & 3 == 3
    tid = frame[n - 2] & 15 if qos else 0
    flags = frame[1] & (0xFF ^ (mac.RETRY | mac.PWR_MGT | mac.MORE_DATA | (mac.ORDER if qos else 0)) if muted else 0xFF) | mac.PROTECTED
    aad = bytes([frame[0] & 0x8F, flags]) + frame[4:22] + bytes([frame[22] & 15, 0])
    aad += (frame[24:30] if four else b"") + (bytes([tid, 0]) if qos else b"")
    return aad, bytes([tid]) + frame[10:16] + pn.to_bytes(6, "big")


def ccmp_seal(key, frame, pn, key_id=0, muted=True):
    """A data frame, with its FCS, under a key.  muted: False is the mistake of counting the Retry bit into the MIC."""
    n = header_length(frame)
    h = bytearray(frame[:n])
    h[1] |= mac.PROTECTED
    aad, nonce = _aad_nonce(h, pn, muted)
    body, mic = _ccm(Aes(key), nonce, aad, frame[n:-4], True)
    p = pn.to_bytes(6, "little")
    return mac.finish(bytes(h), p[:2] + bytes([0, 0x20 | key_id << 6]) + p[2:] + body + mic)


def ccmp_number(frame):
    """-> packet number, key id of a protected frame"""
    n = header_length(frame)
    c = frame[n:n + 8]
    if len(frame) < n + 8 + 8 + 4 or not c[3] & 0x20:
        raise Refused("no CCMP header")
    return int.from_bytes(c[:2] + c[4:], "little"), c[3] >> 6


def ccmp_open(key, frame, muted=True):
    """-> the frame as it was before, its Protected bit cleared, with an FCS"""
    n = header_length(frame)
    pn, _ = ccmp_number(frame)
    aad, nonce = _aad_nonce(frame, pn, muted)
    body, mic = _ccm(Aes(key), nonce, aad, frame[n + 8:-12], False)
    if not hmac.compare_digest(mic, frame[-12:-4]):
        raise Refused("wrong MIC")
    h = bytearray(frame[:n])
    h[1] &= 0xFF ^ mac.PROTECTED
    return mac.finish(bytes(h), body)


class Keys:
    """The keys of one association, at one end of it.  faults: names of mistakes, for the tests of the tests."""

    def __init__(self, tk, faults=()):
        self.tk, self.faults = tk, faults
        self.pn, self.seen = 0, {}               # the last packet number sent; received, by priority
        self.group = {}                          # by key id: [key, last number]
        self.group_id, self.group_pn = None, 0   # the one it sends with, an access point
        self.last = {}                           # by receiver: (sequence control, sealed): a retry is the same again

    def seal(self, frame):
        """A frame that is a retry (same sequence number, Retry bit) keeps its packet number."""
        to = frame[4:10]
        if frame[1] & mac.RETRY and "newpn" not in self.faults and self.last.get(to, (0,))[0] == frame[22:24]:
            h = bytearray(self.last[to][1][:-4])
            h[1] |= mac.RETRY
            return mac.finish(bytes(h))
        if to[0] & 1:
            self.group_pn += 1
            out = ccmp_seal(self.group[self.group_id][0], frame, self.group_pn, self.group_id)
        else:
            self.pn += 1
            out = ccmp_seal(self.tk, frame, self.pn, 0, "mute" not in self.faults)
        self.last[to] = frame[22:24], out
        return out

    def open(self, frame):
        """-> the plain frame, or Refused"""
        pn, kid = ccmp_number(frame)
        if frame[4] & 1:
            if kid not in self.group:
                raise Refused("group key %d is not known" % kid)
            key, seen = self.group[kid]
        else:
            if kid:
                raise Refused("pairwise frame with key id %d" % kid)
            who = frame[header_length(frame) - 2] & 15 if frame[0] & 0x80 else 0
            key, seen = self.tk, self.seen.get(who, 0)
        if pn <= seen and "replay" not in self.faults:
            raise Refused("replay: packet number %d after %d" % (pn, seen))
        try:
            out = ccmp_open(key, frame, "mute" not in self.faults)
        except Refused:
            if "mic" not in self.faults:
                raise
            n = header_length(frame)
            _, nonce = _aad_nonce(frame, pn)
            out = mac.finish(frame[:1] + bytes([frame[1] & 0xBF]) + frame[2:n], _ccm(Aes(key), nonce, b"", frame[n + 8:-12], False)[0])
        if frame[4] & 1:
            self.group[kid][1] = pn
        else:
            self.seen[who] = pn
        return out


# ------------------------------------------------------------------------------------------------- the keys' origin
def psk(passphrase, ssid):
    return hashlib.pbkdf2_hmac("sha1", passphrase, ssid, 4096, 32)


def prf(key, label, data, octets):
    out, i = b"", 0
    while len(out) < octets:
        out += hmac.new(key, label + b"\x00" + data + bytes([i]), hashlib.sha1).digest()
        i += 1
    return out[:octets]


def ptk(pmk, aa, spa, anonce, snonce):
    """-> KCK (for MICs), KEK (wraps the group key), TK"""
    k = prf(pmk, b"Pairwise key expansion", min(aa, spa) + max(aa, spa) + min(anonce, snonce) + max(anonce, snonce), 48)
    return k[:16], k[16:32], k[32:]


def rsne_of(octets):
    """The body of an RSNE -> version, group cipher, pairwise ciphers, key managements, capabilities"""
    try:
        def suites(p):
            n = struct.unpack_from("<H", octets, p)[0]
            return [octets[p + 2 + 4 * i:p + 6 + 4 * i] for i in range(n)], p + 2 + 4 * n
        pair, p = suites(6)
        akm, p = suites(p)
        return struct.unpack_from("<H", octets, 0)[0], octets[2:6], pair, akm, struct.unpack_from("<H", octets, p)[0] if len(octets) >= p + 2 else 0
    except struct.error:
        raise Refused("RSN element cut short: %s" % octets.hex())


def elements(octets):
    """Key data -> {element id, or b"OUI, type" of a key data encapsulation: contents}"""
    out, p = {}, 0
    while p + 2 <= len(octets) and not (octets[p] == 0xDD and octets[p + 1] == 0):
        e, n = octets[p], octets[p + 1]
        v = octets[p + 2:p + 2 + n]
        if e == 0xDD:
            out.setdefault(v[:4], v[4:])
        else:
            out.setdefault(e, octets[p:p + 2 + n])
        p += 2 + n
    return out


class Message:
    """An EAPOL-Key frame: the body of a data frame, LLC and all."""

    def __init__(self, info, counter, nonce=bytes(32), data=b"", length=0, rsc=bytes(8), version=2):
        self.info, self.counter, self.nonce, self.data, self.length, self.rsc, self.version = info, counter, nonce, data, length, rsc, version
        self.mic, self.raw = bytes(16), None

    def _eapol(self, mic):
        b = struct.pack(">BHHQ", 2, self.info, self.length, self.counter) + self.nonce + bytes(16) + self.rsc + bytes(8) + mic
        b += struct.pack(">H", len(self.data)) + self.data
        return struct.pack(">BBH", self.version, 3, len(b)) + b

    def body(self, kck=None):
        if kck:
            self.mic = hmac.new(kck, self._eapol(bytes(16)), hashlib.sha1).digest()[:16]
        return mac.llc_snap(ETH_EAPOL, self._eapol(self.mic))

    @classmethod
    def of(cls, body):
        """-> Message, or None if it is something else"""
        if body[:8] != mac.llc_snap(ETH_EAPOL, b""):
            return None
        e = body[8:]
        if len(e) < 99 or e[1] != 3 or e[4] != 2:
            return None
        n = struct.unpack_from(">H", e, 97)[0]
        if 99 + n > len(e) or struct.unpack_from(">H", e, 2)[0] != 95 + n:
            raise Refused("EAPOL-Key frame with wrong lengths")
        info, length, counter = struct.unpack_from(">HHQ", e, 5)
        m = cls(info, counter, e[17:49], e[99:99 + n], length, e[65:73], e[0])
        m.mic, m.raw = e[81:97], e[:81] + bytes(16) + e[97:99 + n]
        return m

    def good(self, kck):
        return hmac.compare_digest(hmac.new(kck, self.raw, hashlib.sha1).digest()[:16], self.mic)

    @property
    def number(self):
        """Which of the four"""
        if self.info & KEY_ACK:
            return 3 if self.info & KEY_MIC else 1
        return 4 if self.info & SECURE else 2


class Dice:
    """Nonces and keys from a seed."""

    def __init__(self, seed):
        self.seed, self.n = seed, 0

    def __call__(self, octets):
        self.n += 1
        return prf(self.seed, b"wifi_rsn", struct.pack(">I", self.n), octets)


M1 = VERSION_AES | PAIRWISE | KEY_ACK
M2 = VERSION_AES | PAIRWISE | KEY_MIC
M3 = VERSION_AES | PAIRWISE | KEY_ACK | KEY_MIC | INSTALL | SECURE | ENCRYPTED
M4 = VERSION_AES | PAIRWISE | KEY_MIC | SECURE


class Authenticator:
    """The access point's end for one station.  message(): what is to be sent now (once more, if there was no answer);
    take(body): an answer.  keys: set when the fourth message is here."""

    def __init__(self, pmk, me, station, rsne, gtk, group_id=1, group_pn=0, dice=None, own=RSNE, faults=()):
        self.pmk, self.me, self.station, self.rsne, self.own, self.faults = pmk, me, station, rsne, own, faults
        self.gtk, self.group_id, self.group_pn = gtk, group_id, group_pn
        self.anonce = (dice or Dice(me + station))(32)
        self.counter, self.open_ = 0, set()
        self.k = self.keys = None
        self.state = 1

    def message(self):
        self.counter += 1
        self.open_.add(self.counter)
        if self.state == 1:
            return Message(M1, self.counter, self.anonce, length=16).body()
        kde = b"\x00\x0f\xac\x01" + bytes([self.group_id, 0]) + self.gtk
        d = self.own + bytes([0xDD, len(kde)]) + kde
        if len(d) % 8:
            d += b"\xdd" + bytes(-(len(d) + 1) % 8)
        return Message(M3, self.counter, self.anonce, wrap(self.k[1], d), 16, self.group_pn.to_bytes(8, "little")).body(self.k[0])

    def take(self, body):
        """-> True if there is something to send now"""
        m = Message.of(body)
        if m is None:
            return False
        if m.info & KEY_ACK or not m.info & KEY_MIC or m.counter not in self.open_:
            raise Refused("message with counter %d, not an answer" % m.counter)
        if self.state == 1 and m.number == 2:
            k = ptk(self.pmk, self.me, self.station, self.anonce, m.nonce)
            if not m.good(k[0]) and "badmic" not in self.faults:
                raise Refused("message 2 with a wrong MIC: another passphrase")
            if elements(m.data).get(E_RSN) != self.rsne:
                raise Refused("message 2 with another RSN element than the association request")
            self.k, self.state, self.open_ = k, 3, set()
            return True
        if self.state == 3 and m.number == 4:
            if not m.good(self.k[0]):
                raise Refused("message 4 with a wrong MIC")
            self.keys = Keys(self.k[2], self.faults)
            self.keys.group = {self.group_id: [self.gtk, 0]}
            self.keys.group_id = self.group_id
            self.state = 5
        return False


class Supplicant:
    """The station's end.  take(body) -> what to answer, or None; keys: set with the third message."""

    def __init__(self, pmk, me, bssid, ap_rsne, dice=None, own=RSNE, faults=()):
        self.pmk, self.me, self.bssid, self.ap_rsne, self.own, self.faults = pmk, me, bssid, ap_rsne, own, faults
        self.dice = dice or Dice(me + bssid)
        self.seen, self.anonce, self.k, self.keys = 0, None, None, None

    def take(self, body):
        m = Message.of(body)
        if m is None:
            return None
        if not m.info & KEY_ACK:
            raise Refused("not a message of an access point")
        if m.counter <= self.seen:
            raise Refused("counter %d again" % m.counter)
        if m.number == 1:
            self.anonce, self.snonce = m.nonce, self.dice(32)
            self.k = ptk(self.pmk, self.bssid, self.me, self.anonce, self.snonce)
            return Message(M2, m.counter, self.snonce, self.own).body(self.k[0])
        if self.k is None or m.nonce != self.anonce:
            raise Refused("message 3 without its first")
        if not m.good(self.k[0]) and "badmic" not in self.faults:
            raise Refused("message 3 with a wrong MIC")
        self.seen = m.counter
        e = elements(unwrap(self.k[1], m.data))
        if e.get(E_RSN) != self.ap_rsne:
            raise Refused("message 3 with another RSN element than the beacon")
        g = e.get(b"\x00\x0f\xac\x01")
        if g is None:
            raise Refused("message 3 without a group key")
        if self.keys is None or self.keys.tk != self.k[2] or "krack" in self.faults:
            self.keys = Keys(self.k[2], self.faults)     # a third message that comes again must not start the numbers again
        if self.keys.group.get(g[0] & 3, [None])[0] != g[2:]:
            self.keys.group[g[0] & 3] = [g[2:], int.from_bytes(m.rsc[:6], "little")]
        return Message(M4, m.counter).body(self.k[0])


# ------------------------------------------------------------------------------------------------- checks
def check(verbose=True):
    failed = 0

    def say(ok, what, detail=""):
        nonlocal failed
        failed += 0 if ok else 1
        if verbose:
            print("  %s %-62s %s" % ("ok  " if ok else "FAIL", what, detail))

    def refused(f, *a):
        try:
            f(*a)
        except Refused as e:
            return str(e)
        return None
    h = bytes.fromhex
    aes = Aes(h("000102030405060708090a0b0c0d0e0f"))
    c = aes.encrypt(h("00112233445566778899aabbccddeeff"))
    say(c == h("69c4e0d86a7b0430d8cdb78070b4c55a") and aes.decrypt(c) == h("00112233445566778899aabbccddeeff"), "AES-128 (FIPS 197, C.1)")
    w = wrap(h("000102030405060708090A0B0C0D0E0F"), h("00112233445566778899AABBCCDDEEFF"))
    say(w == h("1FA68B0A8112B447AEF34BD8FB5A7B829D3E862371D2CFE5") and unwrap(aes_key(), w) == h("00112233445566778899AABBCCDDEEFF"), "AES key wrap (RFC 3394, 4.1)")
    say(refused(unwrap, aes_key(), w[:-1] + b"\0") is not None, "a spoilt one does not unwrap")
    # IEEE Std 802.11-2012, Annex M
    v = [(b"\x0b" * 20, b"Hi There", "bcd4c650b30b9684951829e0d75f9d54b862175ed9f00606e17d8da35402ffee75df78c3d31e0f889f012120c0862beb67753e7439ae242edb8373698356cf5a"),
         (b"Jefe", b"what do ya want for nothing?", "51f4de5b33f249adf81aeb713a3c20f4fe631446fabdfa58244759ae58ef9009a99abf4eac2ca5fa87e692c440eb40023e7babb206d61de7b92f41529092b8fc")]
    say(all(prf(k, b"prefix", d, 64) == h(x) for k, d, x in v), "PRF (M.3.2, cases 1 and 2)")
    v = [(b"password", b"IEEE", "f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e"),
         (b"ThisIsAPassword", b"ThisIsASSID", "0dc0d6eb90555ed6419756b9a15ec3e3209b63df707dd508d14581f8982721af"),
         (b"a" * 32, b"Z" * 32, "becb93866bb8c3832cb777c2f559807c8c59afcb6eae734885001300a981cc62")]
    say(all(psk(p, s) == h(x) for p, s, x in v), "passphrase to key (M.4.3, three cases)")
    k = ptk(psk(b"ThisIsAPassword", b"ThisIsASSID"), h("a0a1a1a3a4a5"), h("b0b1b2b3b4b5"), bytes(i & 255 for i in list(range(0xE0, 0xEA)) + list(range(0xF0, 0x106))),
            h("c0c1c2c3c4c5c6c7c8c9d0d1d2d3d4d5d6d7d8d9dadbdcdddedfe0e1e2e3e4e5"))
    say(k == (h("379f9852d0199236b94e407ce4c00ec8"), h("47c9edc01c2c6e5b4910caddfb3e51a7"), h("b2360c79e9710fdd58bea93deaf06599")), "pairwise keys (M.7.2, M.7.3)")
    tk = h("c97c1f67ce371185514a8a19f2bdd52f")
    plain = mac.finish(h("0808c32c0fd2e128a57c5030f1844408abaea5b8fcba8033"), h("f8ba1a55d02f85ae967bb62fb6cda8eb7e78a050"))
    sealed = ccmp_seal(tk, plain, 0xB5039776E70C)
    say(sealed[:-4] == h("0848c32c0fd2e128a57c5030f1844408abaea5b8fcba80330ce700207697 03b5f3d0a2fe9a3dbf2342a643e43246e80c3c04d01978 45ce0b16f97623"),
        "CCMP frame (M.6.4)", "%d octets" % len(sealed))
    say(ccmp_open(tk, sealed) == plain and ccmp_number(sealed) == (0xB5039776E70C, 0), "and back")
    linux(say)
    both(say, refused)
    return failed


def aes_key():
    return bytes(range(16))


def linux(say):
    """Frames of hostapd and wpa_supplicant 2.11 on Linux's mac80211, and the keys they say they made."""
    d = {}
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "rsn_linux.txt")) as f:
        for l in f:
            if l.strip() and l[0] != "#":
                n, x = l.split(None, 1)
                d[n] = bytes.fromhex(x)
    fr = {n: mac.Frame(mac.finish(x)) for n, x in d.items() if n[0] == "f"}
    ap, sta = fr["f_beacon"].addr2, fr["f_assoc"].addr2
    pmk = psk(d["passphrase"], d["ssid"])
    m = [Message.of(fr["f_m%d" % i].body) for i in (1, 2, 3, 4)]
    k = ptk(pmk, ap, sta, m[0].nonce, m[1].nonce)
    say(b"".join(k) == d["ptk"] and [x.number for x in m] == [1, 2, 3, 4] and all(x.good(k[0]) for x in m[1:]), "Linux: the four messages, their MICs, the pairwise keys")
    g = elements(unwrap(k[1], m[2].data))
    say(g[b"\x00\x0f\xac\x01"][2:] == d["gtk"] and g[E_RSN][2:] == fr["f_beacon"].elements[E_RSN], "Linux: the group key in message 3, the beacon's RSN element")
    r = rsne_of(fr["f_assoc"].elements[E_RSN])
    say(r[:4] == (1, CCMP, [CCMP], [AKM_PSK]), "Linux: what the station asks for", "capabilities %04x" % r[4])
    # our two ends of the handshake, each with the frames of Linux's other end
    s = Supplicant(pmk, sta, ap, g[E_RSN], own=mac.element(E_RSN, fr["f_assoc"].elements[E_RSN]))
    s.dice = lambda n: m[1].nonce
    m2, m4 = s.take(fr["f_m1"].body), s.take(fr["f_m3"].body)

    def like(mine, theirs):                      # but for the protocol version, 1 there and 2 here, and so the MIC
        a, b = Message.of(mine), Message.of(theirs)
        return (a.info, a.counter, a.nonce, a.data, a.length, a.rsc) == (b.info, b.counter, b.nonce, b.data, b.length, b.rsc)
    say(like(m2, fr["f_m2"].body) and like(m4, fr["f_m4"].body), "Linux: our station answers its access point as its station did")
    a = Authenticator(pmk, ap, sta, mac.element(E_RSN, fr["f_assoc"].elements[E_RSN]), d["gtk"], own=g[E_RSN])
    a.anonce = m[0].nonce
    ok = like(a.message(), fr["f_m1"].body) and a.take(fr["f_m2"].body)
    m3 = Message.of(a.message())
    ok = ok and elements(unwrap(k[1], m3.data)) == g and (m3.info, m3.counter) == (m[2].info, m[2].counter)
    a.take(fr["f_m4"].body)
    say(ok and a.keys is not None, "Linux: our access point takes its station")
    out = []
    for n in sorted(x for x in fr if x.startswith("f_data")):
        f = fr[n]
        keys = s.keys if f.flags & mac.FROM_DS else a.keys
        p = keys.open(f.octets)
        pn, kid = ccmp_number(f.octets)
        out.append(mac.Frame(p).body[6:8].hex())
        say(ccmp_seal(keys.group[kid][0] if f.addr1[0] & 1 else keys.tk, p, pn, kid) == f.octets, "Linux: %s opens, and sealed again is the same" % n[2:],
            "%s, %s" % (f.name, "group key" if f.addr1[0] & 1 else "pairwise key"))


def both(say, refused):
    ap, sta, pmk = bytes.fromhex("020000000001"), bytes.fromhex("020000000002"), psk(b"virtual plugfest", b"plugfest")
    a, s = Authenticator(pmk, ap, sta, RSNE, bytes(range(16, 32))), Supplicant(pmk, sta, ap, RSNE)
    a.message()                                  # the first is lost
    ok = a.take(s.take(a.message()))
    third = a.message()
    fourth = s.take(third)
    a.take(fourth)
    say(ok and a.keys.tk == s.keys.tk, "our two ends agree, the first message lost")
    w = Supplicant(psk(b"another passphrase", b"plugfest"), sta, ap, RSNE)
    a2 = Authenticator(pmk, ap, sta, RSNE, bytes(16))
    say(refused(a2.take, w.take(a2.message())) is not None and a2.state == 1, "another passphrase: refused at message 2")
    f = mac.data(ap, sta, ap, mac.llc_snap(0x0800, b"hello"), 44, to_ds=True, seq=9)
    x = s.keys.seal(f)
    again = bytearray(f[:-4])
    again[1] |= mac.RETRY
    y = s.keys.seal(mac.finish(bytes(again)))
    say(x[24:-4] == y[24:-4] and y[1] & mac.RETRY and mac.Frame(a.keys.open(y)).body == mac.Frame(f).body, "a retry is the same frame, and opens")
    say("replay" in (refused(a.keys.open, x) or ""), "the same packet number again: refused")
    spoilt = bytearray(s.keys.seal(f)[:-4])
    spoilt[40] ^= 1
    say("MIC" in (refused(a.keys.open, mac.finish(bytes(spoilt))) or ""), "a bit changed, the FCS right: refused")
    pn = s.keys.pn
    say(refused(s.take, third) is not None, "message 3, the very same again: refused")
    a.state = 3
    s.take(a.message())
    say(s.keys.pn == pn and s.keys.seen == {}, "message 3 with a new counter: answered, the packet numbers go on")
    b = mac.data(mac.BROADCAST, ap, ap, mac.llc_snap(0x0800, b"all"), 0, from_ds=True, seq=3)
    say(mac.Frame(s.keys.open(a.keys.seal(b))).body == mac.Frame(b).body, "a broadcast under the group key")
    q = mac.data(ap, sta, ap, bytes(1500), 44, to_ds=True, seq=10, tid=6)
    say(a.keys.open(s.keys.seal(q)) == q, "QoS data, 1500 octets")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "check":
        n = check()
        print("%d failed" % n if n else "all passed")
        sys.exit(1 if n else 0)
    print(__doc__)
