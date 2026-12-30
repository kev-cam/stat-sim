#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
chip.py -- a radio chip as a file of numbers, and real chips at the stations of the symbol-aligned arena.

A chip is chips/<name>.json: what its data sheet (or a measurement) says per band, single values, and the
model's own assumptions, each with its unit and where it is from.  Nothing about a chip is in the code: to
match a part, change its file.  Chip(file, settings) works out the constants the event model wants in one
control state; RadioArena puts a chip at each station, transmitter and receiver.

    chip.py export                 writes chips/ad9361.json from ../../ad9361/ad9361.py's tables
    chip.py check [--quick]        the model on the GPU against the file it came from, the older program
                                   (event for event) and the link budget
    chip.py curve [--lo HZ]        EVM against power at the receiver, and against transmit level
    chip.py bench                  real-time factor with a chip at every station
"""
import argparse
import ctypes
import json
import math
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
AD = os.path.join(HERE, "..", "..", "ad9361")
sys.path[:0] = [HERE, AD, os.path.join(AD, "gpu")]
import wifi_sym as ws           # noqa: E402

K, DF, T_SYM, LINE_F = ws.K, ws.DF, ws.T_SYM, ws.LINE_F
K_BOLTZ, T0 = 1.380649e-23, 290.0

# the records of ../../ad9361/gpu/ad9361_kernels.h
TX = np.dtype([("on", "i4"), ("amp", "f4"), ("ip3", "f4"), ("res_sigma", "f4"), ("pn_sigma", "f4"), ("pn_a", "f4"),
               ("pn_w", "f4"), ("leak_re", "f4"), ("leak_im", "f4"), ("noise_sigma", "f4"), ("h_re", "f4", K), ("h_im", "f4", K)], align=True)
RX = np.dtype([("on", "i4"), ("res_sigma", "f4"), ("pn_sigma", "f4"), ("pn_a", "f4"), ("pn_w", "f4"),
               ("noise_sigma", "f4"), ("iq_g", "f4"), ("iq_c", "f4"), ("iq_s", "f4"), ("iip3_max_dbm", "f4"),
               ("gmax_db", "f4"), ("iip3_ceil_dbm", "f4"), ("fs0_w", "f4")], align=True)
PAIR = np.dtype([("on", "i4"), ("eps", "f4"), ("dphi", "f8"), ("c_re", "f4", K), ("c_im", "f4", K)], align=True)
AGC = np.dtype([("mode", "i4"), ("manual_db", "f4"), ("gmax_db", "f4"), ("gmin_db", "f4"), ("detect", "f4"),
                ("target", "f4"), ("clip_step", "f4"), ("stronger", "f4"), ("lost", "f4"),
                ("settle_iterations", "i4"), ("lost_blocks", "i4")], align=True)

USED = np.array(ws.phy.USED_K) % K
DAC_FS, ADC_FS = 32768.0, 2048.0


def watts(dbm):
    return 1e-3 * 10.0 ** (dbm / 10.0)


def dbm(w):
    return 10.0 * np.log10(np.maximum(w, 1e-300) / 1e-3)


def lowpass(f, corner3, corner1):
    """Third-order Butterworth at corner3 and one real pole at corner1."""
    s = 1j * f / corner3
    return 1.0 / ((1 + s) * (1 + s + s * s)) / (1 + 1j * f / corner1)


# ---------------------------------------------------------------------------------------------- a chip
class Chip:
    """A chip in one control state.  source: a name in chips/, a path, or the dictionary itself.
    agc: 'fast_attack' or 'manual' (then rx_gain).  change: values of the file to override."""

    def __init__(self, source="ad9361", lo=2.437e9, bandwidth=18e6, ppm=0.0, tx_atten=0.0, agc="fast_attack",
                 rx_gain=None, leak_phase=0.0, change=None):
        if not isinstance(source, dict):
            with open(source if os.path.sep in source else os.path.join(HERE, "chips", source + ".json")) as fh:
                source = json.load(fh)
        self.data, self.change = source, dict(change or {})
        self.lo, self.bw, self.ppm, self.leak_phase = lo, bandwidth, ppm, leak_phase
        self.tx_atten = round(tx_atten / self["tx_atten_step"]) * self["tx_atten_step"]
        if agc not in ("fast_attack", "manual"):
            raise ValueError("agc is fast_attack or manual")
        self.agc = agc
        self.rx_gain = self["rx_gain_max"] if rx_gain is None else rx_gain
        for name in self.change:
            self.data_value(name)

    def data_value(self, name):
        for part in ("bands", "scalars", "model"):
            if name in self.data[part]:
                return part, self.data[part][name]["value"]
        raise KeyError("%s has no %s" % (self.data["name"], name))

    def __getitem__(self, name):
        """A value of the file at this carrier: linear in log f between its bands, held outside them."""
        part, v = self.data_value(name)
        if name in self.change:
            return self.change[name]
        if part == "bands":
            return float(np.interp(math.log10(self.lo), np.log10(self.data["band_hz"]), v))
        return v

    @property
    def offset_hz(self):
        """The carrier's error, on the synthesiser's grid."""
        step = self["lo_step"]
        return round(self.lo * (1.0 + self.ppm * 1e-6) / step) * step - self.lo

    def response(self, side, f):
        """The analog baseband filters at baseband frequency f."""
        half = self.bw / 2.0
        a, b = ("rx_bblpf_corner", "rx_tia_corner") if side == "rx" else ("tx_bblpf_corner", "tx_secondary_corner")
        return lowpass(f, self[a] * half, self[b] * half)

    # ---- levels
    def tx_tone_w(self, atten_db):
        """Output of a full-scale tone: (before compression, after it)."""
        pmax, ip3 = watts(self["tx_pmax"]), watts(self["tx_oip3"])
        p = pmax / (1.0 - 2.0 * pmax / ip3) * 10.0 ** (-atten_db / 10.0)
        return p, p / (1.0 + 2.0 * p / ip3)

    def tx_leak_w(self):
        """One part follows the attenuator and one does not, from the points at 0 and 40 dB."""
        p0 = self.tx_tone_w(0.0)[1] * 10.0 ** (self["tx_leak_0db"] / 10.0)
        p40 = self.tx_tone_w(40.0)[1] * 10.0 ** (self["tx_leak_40db"] / 10.0)
        la = (p0 - p40) / (1.0 - 1e-4)
        return la * 10.0 ** (-self.tx_atten / 10.0) + (p0 - la)

    def rx_full_scale_dbm(self, gain):
        return self["adc_fs_at_0db"] - gain

    def residual(self, side):
        """What the parts modelled one by one leave of the stated EVM, a power ratio."""
        explicit = math.radians(self["lo_pn_rms"]) ** 2
        if side == "rx":
            explicit += ((self["rx_quad_gain_err"] / 100.0) ** 2 + math.radians(self["rx_quad_phase_err"]) ** 2) / 4.0
        return max(10.0 ** (self[side + "_evm"] / 10.0) - explicit, 0.0)

    # ---- the event model's constants
    def records(self, tx_on=True, rx_on=True):
        """(TX, RX, own PAIR, AGC, [offset in lines, offset in turns a symbol])."""
        fs, off = ws.phy.FS, self.offset_hz
        a = math.exp(-2.0 * math.pi * self["pn_corner"] / fs)
        pn = math.radians(self["lo_pn_rms"])
        t = np.zeros((), TX)
        h, att = self.response("tx", LINE_F), 10.0 ** (-self.tx_atten / 10.0)
        leak = math.sqrt(self.tx_leak_w()) * np.exp(1j * self.leak_phase)
        t["on"], t["amp"], t["ip3"] = tx_on, math.sqrt(self.tx_tone_w(self.tx_atten)[0]), watts(self["tx_oip3"])
        t["res_sigma"], t["pn_sigma"], t["pn_a"], t["pn_w"] = math.sqrt(self.residual("tx") / 2), pn, a, pn * math.sqrt(1 - a * a)
        t["leak_re"], t["leak_im"], t["h_re"], t["h_im"] = leak.real, leak.imag, h.real, h.imag
        t["noise_sigma"] = math.sqrt(max(watts(self["tx_noise"]) * att, K_BOLTZ * T0) * fs / 2)
        x = np.zeros((), RX)
        q = math.radians(self["rx_quad_phase_err"])
        x["on"], x["res_sigma"], x["pn_sigma"], x["pn_a"], x["pn_w"] = rx_on, math.sqrt(self.residual("rx") / 2), pn, a, pn * math.sqrt(1 - a * a)
        x["noise_sigma"] = math.sqrt(K_BOLTZ * T0 * fs * 10.0 ** (self["rx_nf"] / 10.0) / 2)
        x["iq_g"], x["iq_c"], x["iq_s"] = 1.0 + self["rx_quad_gain_err"] / 100.0, math.cos(q), math.sin(q)
        x["iip3_max_dbm"], x["gmax_db"], x["iip3_ceil_dbm"] = self["rx_iip3"], self["rx_gain_max"], self["rx_iip3_ceiling"]
        x["fs0_w"] = watts(self["adc_fs_at_0db"])
        p = np.zeros((), PAIR)
        h = self.response("rx", LINE_F - off)
        p["on"], p["eps"], p["dphi"], p["c_re"], p["c_im"] = 1, -off / DF, -off * T_SYM, h.real, h.imag
        g = np.zeros((), AGC)
        g["mode"], g["manual_db"], g["gmax_db"], g["gmin_db"] = self.agc == "fast_attack", self.rx_gain, self["rx_gain_max"], self["rx_gain_min"]
        for k in ("detect", "target", "clip_step", "stronger", "lost", "settle_iterations", "lost_blocks"):
            g[k] = self["fast_" + k]
        return t, x, p, g, (off / DF, off * T_SYM)


class Heard:
    """codes [line][symbol][listener] in ADC units, gains [listener][symbol][quarter] in dB, power
    [symbol][listener] in W at the RX pins, sent [line][symbol][sender] at the TX pins, sqrt(W)."""

    def __init__(self, codes, gains, power, sent, seconds):
        self.codes, self.gains, self.power, self.sent, self.seconds = codes, gains, power, sent, seconds


class RadioArena(ws.Arena):
    """A chip at each station.  sends / listens: which of them do (all, if not given)."""

    def __init__(self, chips, max_symbols, seed=1, sends=None, listens=None):
        n = len(chips)
        super().__init__(n, max_symbols, seed=seed)
        rec = [c.records(sends is None or j in sends, listens is None or j in listens) for j, c in enumerate(chips)]
        parts = [np.array([r[k] for r in rec], d) for k, d in enumerate((TX, RX, PAIR, AGC))]
        lo = np.array([r[4] for r in rec], np.float64)
        sizes = np.array([d.itemsize for d in (TX, RX, PAIR, AGC)], np.int32)
        self._call(self.lib.ws_radios(ctypes.c_void_p(self.h), *[ws._p(p) for p in parts], ws._p(lo), ws._p(sizes)))

    def run(self, bins, first_symbol=0, codes=True, sent=False):
        """bins [line][symbol][sender]: data-port lines, full scale 2^15 (for a tone)."""
        ns = bins.shape[1]
        if bins.shape != (K, ns, self.n):
            raise ValueError("bins are %r, not [%d][symbols][%d]" % (bins.shape, K, self.n))
        b = np.ascontiguousarray(bins, np.complex64)
        y = np.empty_like(b) if codes else None
        x = np.empty_like(b) if sent else None
        gains, power, sec = np.empty((self.n, ns, 4), np.float32), np.empty((ns, self.n), np.float32), np.zeros(3)
        self._call(self.lib.ws_run_radios(ctypes.c_void_p(self.h), ctypes.c_int(ns), ctypes.c_uint64(first_symbol),
                                          ctypes.c_uint64(self.seed), ws._p(b), ws._p(x), ws._p(y), ws._p(gains), ws._p(power), ws._p(sec)))
        return Heard(y, gains, power, x, sec)


# ---------------------------------------------------------------------------------------------- measuring, as a bench would
def qam_lines(rng, ns, rms):
    """[line][symbol]: 64-QAM on the used lines, of this rms over the event."""
    lev = np.arange(-7, 8, 2)
    x = np.zeros((K, ns), complex)
    x[USED] = (rng.choice(lev, (len(USED), ns)) + 1j * rng.choice(lev, (len(USED), ns))) / math.sqrt(42.0 * len(USED)) * rms
    return x


def evm_db(got, want, common_phase=False):
    """Error against `want` [line][symbol] after the best single gain a line (and, if asked, the common
    phase of each symbol taken out, as a receiver's pilots do)."""
    g, w = got[USED], want[USED]
    if common_phase:
        h = (g * w.conj()).sum(axis=1, keepdims=True) / (np.abs(w) ** 2).sum(axis=1, keepdims=True)
        for _ in range(3):
            ph = np.exp(1j * np.angle((g * (h * w).conj()).sum(axis=0)))
            h = (g * (w * ph).conj()).sum(axis=1, keepdims=True) / (np.abs(w) ** 2).sum(axis=1, keepdims=True)
        w = w * ph
    h = (g * w.conj()).sum(axis=1, keepdims=True) / (np.abs(w) ** 2).sum(axis=1, keepdims=True)
    return 10 * math.log10((np.abs(g - h * w) ** 2).sum() / (np.abs(h * w) ** 2).sum())


def quiet(chip, *parts):
    """Overrides that take the random parts out, but for those named."""
    c = {"tx_noise": -400.0, "rx_nf": -300.0, "lo_pn_rms": 0.0, "tx_evm": -300.0, "rx_evm": -300.0, "tx_leak_0db": -300.0,
         "tx_leak_40db": -300.0, "rx_quad_gain_err": 0.0, "rx_quad_phase_err": 0.0}
    return {k: v for k, v in c.items() if k not in parts}


def bench_tx(chip, bins, seed=1):
    """bins [line][symbol] -> the lines at the TX pin."""
    a = RadioArena([chip, chip], bins.shape[1], seed=seed, sends=(0,), listens=())
    a.channel(ws.Paths(2, [1], [0], [1.0], [0.0]))
    b = np.zeros(bins.shape + (2,), complex)
    b[:, :, 0] = bins
    out = a.run(b, sent=True, codes=False).sent[:, :, 0].astype(complex)
    a.close()
    return out


def bench_rx(chip, lines, seed=1):
    """lines [line][symbol], sqrt(W), at the RX pin from an ideal generator -> (codes, gains)."""
    # the generator: a transmitter with nothing in it, its level put right by the path
    ideal = quiet(chip)
    ideal.update(tx_oip3=300.0, tx_bblpf_corner=1e6, tx_secondary_corner=1e6)
    gen = Chip(chip.data, lo=chip.lo, change=ideal)
    peak = np.abs(np.fft.ifft(lines, axis=0) * K).max() if np.abs(lines).max() > 0 else 1.0
    level = 0.9 / peak
    gain = 1.0 / (level * math.sqrt(gen.tx_tone_w(0.0)[0])) if np.abs(lines).max() > 0 else 1e-9
    a = RadioArena([gen, chip], lines.shape[1], seed=seed, sends=(0,), listens=(1,))
    a.channel(ws.Paths(2, [1], [0], [gain], [0.0]))
    b = np.zeros(lines.shape + (2,), complex)
    b[:, :, 0] = lines * level * DAC_FS
    h = a.run(b)
    a.close()
    return h.codes[:, :, 1].astype(complex), h.gains[1]


def tone(ns, *lines):
    x = np.zeros((K, ns), complex)
    for k, amp in lines:
        x[k % K] = amp
    return x


def power(x, k):
    return float((np.abs(x[k % K]) ** 2).mean())


def measure(lo, source="ad9361", bandwidth=18e6, ns=4000):
    """The model measured as a data sheet's authors would measure the part: {name of the file's value: result}."""
    rng = np.random.default_rng(17)
    lo = round(lo / 2.4) * 2.4                                         # a carrier on its synthesiser's grid: no drift
    chip = lambda change=None, **kw: Chip(source, lo=lo, bandwidth=bandwidth, change=change, **kw)      # noqa: E731
    c = chip()
    out = {}
    hw = lambda k: abs(c.response("tx", np.array([LINE_F[k % K]]))[0])      # the filter's part, to be taken off     # noqa: E731
    q = quiet(c)
    # transmitter
    out["tx_pmax"] = dbm(power(bench_tx(chip(q), tone(8, (3, 0.9999 * DAC_FS / hw(3)))), 3))
    a = DAC_FS * 10 ** (-20 / 20)
    x = bench_tx(chip(q), tone(8, (3, a / hw(3)), (5, a / hw(5))))
    p1, p3 = power(x, 3), power(x, 1)
    out["tx_oip3"] = dbm(p1) + (dbm(p1) - dbm(p3)) / 2
    d = qam_lines(rng, ns, DAC_FS * 10 ** (-20 / 20))
    out["tx_evm"] = evm_db(bench_tx(chip(), d), d)
    x = bench_tx(chip({"tx_leak_0db": -300.0, "tx_leak_40db": -300.0}), np.zeros((K, ns)))
    out["tx_noise"] = dbm((np.abs(x) ** 2).sum(axis=0).mean() / ws.phy.FS)
    for at in (0, 40):
        c2 = chip(quiet(c, "tx_leak_0db", "tx_leak_40db"), tx_atten=at)
        out["tx_leak_%ddb" % at] = dbm(power(bench_tx(c2, np.zeros((K, 8))), 0)) - dbm(c2.tx_tone_w(at)[1])
    # receiver
    gmax = c["rx_gain_max"]
    y, _ = bench_rx(chip(agc="manual", rx_gain=gmax), np.zeros((K, ns)))
    n_in = 10 * math.log10((np.abs(y) ** 2).sum(axis=0).mean() / ADC_FS ** 2) + c.rx_full_scale_dbm(gmax)
    out["rx_nf"] = n_in - dbm(K_BOLTZ * T0 * ws.phy.FS)
    # the intercept is some 50 dB over full scale, its products under a 12-bit converter's steps: measured on
    # a part made 35 dB worse, and put back
    fsd, worse = c.rx_full_scale_dbm(gmax), 35.0
    cw = chip(dict(q, rx_iip3=c["rx_iip3"] - worse), agc="manual", rx_gain=gmax)
    gr = [abs(c.response("rx", np.array([LINE_F[k]]))[0]) for k in (3, 5)]
    amp = [math.sqrt(watts(fsd - 13.0)) / g for g in gr]
    turn = np.exp(2j * np.pi * rng.random((2, ns)))                      # tones of random phase: the steps average out
    x = np.zeros((K, ns), complex)
    x[3], x[5] = amp[0] * turn[0], amp[1] * turn[1]
    y, _ = bench_rx(cw, x)
    pin = fsd - 13.0
    im3 = abs((y[1] * (turn[0] ** 2 * turn[1].conj()).conj()).mean()) ** 2
    p1 = abs((y[3] * turn[0].conj()).mean()) ** 2
    out["rx_iip3"] = pin + (dbm(p1) - dbm(im3)) / 2 + worse
    d = qam_lines(rng, ns, math.sqrt(watts(c.rx_full_scale_dbm(gmax - 40) - 15)))
    y, _ = bench_rx(chip(agc="manual", rx_gain=gmax - 40), d)
    out["rx_evm"] = evm_db(y, d)
    # the image of a tone; common to all symbols, so the noise averages out of it
    y, _ = bench_rx(chip(quiet(c, "rx_quad_gain_err", "rx_quad_phase_err"), agc="manual", rx_gain=gmax - 40),
                    tone(8, (3, math.sqrt(watts(c.rx_full_scale_dbm(gmax - 40) - 3)))))
    out["rx_image"] = dbm(power(y, -3)) - dbm(power(y, 3))
    return out


# ---------------------------------------------------------------------------------------------- checks
def sheet_check(say):
    for lo in (800e6, 2.4e9, 5.5e9):
        c = Chip(lo=lo)
        got = measure(lo)
        want = {k: c[k] for k in got if k != "rx_image"}
        want["rx_image"] = 10 * math.log10(((c["rx_quad_gain_err"] / 100) ** 2 + math.radians(c["rx_quad_phase_err"]) ** 2) / 4)
        # the model's residual error is white over all 64 lines and EVM counts the 52 in use: up to 0.9 dB low
        ok = all(-1.0 < got[k] - want[k] < 0.1 if k.endswith("_evm") else abs(got[k] - want[k]) < 0.3 for k in got)
        worst = max(got, key=lambda k: abs(got[k] - want[k]))
        for k in got:
            print("        %-12s %8.2f  file %8.2f  %+.2f" % (k, got[k], want[k], got[k] - want[k]))
        say(ok, "%.1f GHz: every figure of the chip's file, measured" % (lo / 1e9),
            "largest difference %.2f dB (%s)" % (abs(got[worst] - want[worst]), worst))


def link(args_like, distance, npk, seed, mod=None):
    """The AN-2597 link, drone to controller: (older program's scenario, bins, sent, the two chips, paths)."""
    import an2597_gpu as old
    a = args_like
    rng = np.random.default_rng(seed)
    parts, sent = old.link_scenario(a, distance, npk, rng, mod=mod)
    lam = ws.C0 / a.lo
    gain = 10 ** (2 * a.ant / 20) * lam / (4 * math.pi * distance) * np.exp(-2j * np.pi * ((distance / lam) % 1.0))
    return old, parts, sent, ws.Paths(2, [1], [0], [gain], [distance / ws.C0 if distance / ws.C0 < ws.GUARD else 0.0])


def link_args(seed=1):
    return argparse.Namespace(lo=2.437e9, fs=20e6, atten=0.0, ant=2.0, ppm=(1.0, -1.5), symbols=20, seed=seed, pa=0.0, lna=0.0,
                              lna_nf=None, agc="fast_attack")


def records_check(say):
    """The constants from the file against those the older program gets out of ad9361.py, field by field."""
    import ad9361
    import an2597_gpu as old
    worst, where = 0.0, ""
    for lo in (800e6, 1.7e9, 2.437e9, 5.18e9, 6e9):
        for att, agc, gain in ((0.0, "fast_attack", None), (13.25, "manual", 30.0)):
            r = ad9361.AD9361("x", seed=3)
            r.rx_lo = r.tx_lo = lo
            r.sample_rate, r.xo_ppm = 20e6, 2.0
            r.rx_rf_bandwidth = r.tx_rf_bandwidth = 18e6
            r.gain_control_mode_chan0, r.tx_hardwaregain_chan0 = agc, -att
            if gain is not None:
                r.rx_hardwaregain_chan0 = gain
                gain = r.rx_hardwaregain_chan0
            c = Chip(lo=lo, ppm=2.0, tx_atten=att, agc=agc, rx_gain=gain, leak_phase=float(r._tx_leak_phase[0]))
            assert abs(c.offset_hz - (r.tx_lo_actual - lo)) < 1e-3
            for mine, his in zip((*c.records()[:2], c.records()[3]), old.radio_records(r, 1, 1)):
                for f in mine.dtype.names:
                    if f == "manual_db" and agc != "manual":
                        continue
                    u, v = np.asarray(mine[f], float), np.asarray(his[f], float)
                    e = float(np.max(np.abs(u - v)) / max(np.max(np.abs(v)), 1e-30))
                    if e > worst:
                        worst, where = e, f
    say(worst < 2e-6, "the event model's constants, from the file and from ad9361.py", "%.0e %s" % (worst, where))


def event_check(say, program):
    """The same link, constants and random numbers through the older GPU program: event for event."""
    import tempfile
    a = link_args()
    for d in (3.0, 100.0):
        old, (txs, rxs, pairs, agcs, bins, t_sym), sent, paths = link(a, d, 8, 5)
        drone, ctrl = Chip(ppm=a.ppm[0]), Chip(ppm=a.ppm[1])
        # the older program puts both offsets, the path and the receiver's filter into one record of the pair
        h = paths.gains()[:, 0, 1] * ctrl.response("rx", LINE_F - ctrl.offset_hz)
        df = drone.offset_hz - ctrl.offset_hz
        pairs[1, 0]["eps"], pairs[1, 0]["dphi"], pairs[1, 0]["c_re"], pairs[1, 0]["c_im"] = df / DF, df * T_SYM, h.real, h.imag
        ph = np.angle(txs[0]["leak_re"] + 1j * txs[0]["leak_im"])
        drone.leak_phase = float(ph)
        old.HERE = program
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "s.bin")
            old.write_scenario(p, txs, rxs, pairs, agcs, bins, t_sym)
            _, gains, lines = old.run_gpu(p, 1, 1, 1)
        ar = RadioArena([drone, ctrl], bins.shape[1], seed=1, sends=(0,), listens=(1,))
        ar.channel(paths)
        got = ar.run(np.moveaxis(bins, 2, 0).transpose(0, 2, 1))
        ar.close()
        mine, his = got.codes[:, :, 1].T, lines[1]
        err = 20 * math.log10(np.sqrt((np.abs(mine - his) ** 2).mean() / (np.abs(his) ** 2).mean()))
        same = int((got.gains[1] != gains[1]).sum())
        say(same == 0 and err < -60, "%3.0f m: the older AD9361 program, event for event" % d,
            "%d of %d gains differ, lines %.0f dB apart" % (same, gains[1].size, err))


def budget_check(say, packets, nvc_log=None):
    """The link over distance: gain and EVM against the budget, and against nvc's run of the same link."""
    import re
    import an2597_link
    a = link_args()
    nvc = {}
    if nvc_log:
        for line in open(nvc_log):
            t = re.findall(r"-?\d+\.\d+e[+-]\d+|-?\d+(?:\.\d+)?|nan", line.replace("/", " ")) if "|" in line else []
            if len(t) == 4 + 4 * 4:
                v = list(map(float, t))
                nvc[v[0]] = (v[2], [v[4 + 4 * m + 2] for m in range(4)])
    worst = worst_n = 0.0
    for d in (1, 3, 10, 30, 100, 300):
        old, parts, sent, paths = link(a, float(d), packets * 4, 40 + d)
        bins = parts[4]
        paths.tau[:] = 0.0                                   # 300 m is past the guard interval; the budget knows no delay
        ar = RadioArena([Chip(ppm=a.ppm[0]), Chip(ppm=a.ppm[1])], bins.shape[1], seed=d, sends=(0,), listens=(1,))
        ar.channel(paths)
        got = ar.run(np.moveaxis(bins, 2, 0).transpose(0, 2, 1))
        ar.close()
        dem = old.demodulate(got.codes[:, :, 1].T, sent, a.symbols)
        prx, want = an2597_link.budget(a, d)
        plen, row = a.symbols + 6, []
        for m in old.MODS:
            f = [x for x, (mm, _) in zip(dem, sent) if mm == m]
            row.append(10 * math.log10(np.mean([x[0] for x in f if x])) if all(f) else float("nan"))
        gain = float(np.median([got.gains[1, i * plen + x[2], 0] for i, x in enumerate(dem) if x]))
        worst = max(worst, max(abs(v - want) for v in row))
        note = ""
        if d in nvc:
            e = float(np.mean(row) - np.mean(nvc[d][1]))
            worst_n = max(worst_n, abs(e))
            note = " | nvc gain %.1f EVM %s" % (nvc[d][0], " ".join("%6.1f" % v for v in nvc[d][1]))
            if abs(nvc[d][0] - gain) > 1.01:
                worst_n = 99.0
        print("        %4d m  %6.1f dBm  gain %.1f  budget %6.1f  EVM %s%s" % (d, prx, gain, want, " ".join("%6.1f" % v for v in row), note))
    say(worst < 1.0, "the link from 1 to 300 m against its budget, 4 modulations", "largest difference %.2f dB" % worst)
    if nvc_log:
        say(len(nvc) >= 6 and worst_n < 0.5, "the same link in nvc: gain within a step, EVM", "largest difference of the mean %.2f dB (%d distances)" % (worst_n, len(nvc)))


def check(program=None, nvc_log=None, packets=20):
    failed = 0

    def say(ok, what, detail=""):
        nonlocal failed
        failed += not ok
        print("  %s %-62s %s" % ("ok  " if ok else "FAIL", what, detail))
        sys.stdout.flush()

    with open(os.path.join(HERE, "chips", "ad9361.json")) as fh:
        say(json.load(fh) == export(), "chips/ad9361.json is what ad9361.py's tables say")
    records_check(say)
    if program:
        event_check(say, program)
    else:
        print("  not run: against the older program (needs --program, the directory of a built ad9361_gpu)")
    sheet_check(say)
    budget_check(say, packets, nvc_log)
    if not nvc_log:
        print("  not run: against nvc (needs --nvc-log, what ../../ad9361/an2597_nvc.py printed)")
    # a run cut into windows, gain control and all
    a = link_args()
    _, parts, _, paths = link(a, 30.0, 6, 9)
    b = np.moveaxis(parts[4], 2, 0).transpose(0, 2, 1)
    res = []
    for cuts in ((0, b.shape[1]), (0, 5, 61, b.shape[1])):
        ar = RadioArena([Chip(ppm=1.0), Chip(ppm=-1.5)], b.shape[1], sends=(0,), listens=(1,))
        ar.channel(paths)
        w = [ar.run(b[:, u:v], u) for u, v in zip(cuts, cuts[1:])]
        ar.close()
        res.append((np.concatenate([x.codes[:, :, 1] for x in w], axis=1), np.concatenate([x.gains[1] for x in w])))
    # (the matrix product may round otherwise in a window of another size, and tip a sample over a converter's step)
    err = 20 * math.log10(np.linalg.norm(res[0][0] - res[1][0]) / np.linalg.norm(res[0][0]) + 1e-20)
    say(err < -80 and np.array_equal(res[0][1], res[1][1]), "one window or three: the same gains, noise and codes", "%.0f dB" % err)
    # several senders at once, each with its own carrier error, through echoes: the series against a ramp a pair
    rng = np.random.default_rng(4)
    n, ns = 6, 12
    ppm = [0.0, 20.0, -20.0, 7.0, -3.0, 11.0]
    chips = [Chip(lo=5.5e9, ppm=p, agc="manual", rx_gain=8.5, change=dict(quiet(Chip(lo=5.5e9)), tx_oip3=300.0, rx_iip3=300.0,
             rx_iip3_ceiling=300.0)) for p in ppm]
    i, j = (np.repeat(v, 3) for v in np.nonzero(~np.eye(n, dtype=bool)))
    paths = ws.Paths(n, i, j, 0.3 * np.exp(2j * np.pi * rng.random(len(i))), rng.uniform(0, ws.GUARD, len(i)))
    ar = RadioArena(chips, ns)
    ar.channel(paths)
    bins = np.stack([qam_lines(rng, ns, DAC_FS / 10) for _ in range(n)], axis=2)
    got = ar.run(bins, 1000, sent=True)
    ar.close()
    h, off = paths.gains(), np.array([c.offset_hz for c in chips])
    want = np.zeros_like(got.codes, complex)
    for a_ in range(n):
        at = np.zeros((K, ns), complex)
        filt = chips[a_].response("rx", LINE_F - off[a_])
        for b_ in range(n):                          # path and filter first, then the difference of the two carriers
            y = np.fft.ifft(got.sent[:, :, b_] * (h[:, b_, a_] * filt)[:, None], axis=0) * K
            df = off[b_] - off[a_]
            at += y * np.exp(2j * np.pi * ((df * T_SYM * (1000 + np.arange(ns))[None, :] + df / DF * np.arange(K)[:, None] / K) % 1.0))
        want[:, :, a_] = np.fft.fft(at, axis=0) / K * ADC_FS * 10 ** (8.5 / 20) / math.sqrt(watts(chips[a_]["adc_fs_at_0db"]))
    err = 20 * math.log10(np.linalg.norm(got.codes - want) / np.linalg.norm(want))
    say(err < -60, "six senders up to 40 ppm apart at 5.5 GHz: against a ramp a pair", "%.0f dB (a 12-bit converter is in it)" % err)
    return failed


# ---------------------------------------------------------------------------------------------- curves and timing
def curve(lo, source="ad9361"):
    """EVM over the range of levels: what one would measure on a bench and lay over this."""
    rng = np.random.default_rng(2)
    ns = 1500
    print("receiver, %.3f GHz, 64-QAM on 52 lines, fast-attack gain; EVM with the common phase taken out" % (lo / 1e9))
    print("%10s %8s %8s" % ("Pin dBm", "gain dB", "EVM dB"))
    for p in range(-90, 11, 5):
        d = qam_lines(rng, ns, math.sqrt(watts(p)))
        y, g = bench_rx(Chip(source, lo=lo), d)
        print("%10d %8.1f %8.1f" % (p, float(np.median(g)), evm_db(y[:, 50:], d[:, 50:], True)))
    print("transmitter, 0 dB attenuation\n%10s %8s %8s" % ("dBFS rms", "Pout dBm", "EVM dB"))
    for p in range(-40, 1, 4):
        d = qam_lines(rng, ns, DAC_FS * 10 ** (p / 20))
        x = bench_tx(Chip(source, lo=lo), d)
        print("%10d %8.1f %8.1f" % (p, dbm((np.abs(x) ** 2).sum(axis=0).mean()), evm_db(x, d, True)))


def bench(stations, windows):
    rng = np.random.default_rng(3)
    print("%8s %7s %9s | %12s %12s" % ("stations", "symbols", "air ms", "on the card", "with copies"))
    for n in stations:
        pos = np.column_stack((rng.uniform(0, 4 * math.sqrt(n), (n, 2)), rng.uniform(1, 3, n)))
        paths = ws.free_space(pos, 2.437e9)
        for ns in windows:
            a = RadioArena([Chip(ppm=float(p)) for p in rng.uniform(-2, 2, n)], ns)
            a.channel(paths)
            b = np.stack([qam_lines(rng, ns, DAC_FS / 4) for _ in range(n)], axis=2).astype(np.complex64)
            a.run(b)
            t = [a.run(b).seconds for _ in range(5)]
            a.close()
            air = ns * T_SYM
            print("%8d %7d %9.2f | %11.3gx %11.3gx" % (n, ns, air * 1e3, air / min(x[1] for x in t), air / min(x.sum() for x in t)))
            sys.stdout.flush()


def export():
    """The tables of ../../ad9361/ad9361.py as a chip file."""
    import ad9361
    row = lambda v: dict(zip(("value", "unit", "status", "what"), v))     # noqa: E731
    return {"name": "AD9361", "about": "Written by chip.py export from ad9361/ad9361.py. status: ds data sheet text, rec from "
            "recollection and not checked, ez a manufacturer's forum reply, model this model's own assumption.",
            "band_hz": list(ad9361.BANDS),
            "bands": {k: dict(row(v), value=list(v[0])) for k, v in ad9361.SPEC.items()},
            "scalars": {k: row(v) for k, v in ad9361.SCALARS.items()},
            "model": {k: {"value": v, "status": "model"} for k, v in ad9361.MODEL.items()}}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("export")
    c = sub.add_parser("check")
    c.add_argument("--program", help="directory of a built ad9361_gpu")
    c.add_argument("--nvc-log", help="output of an2597_nvc.py for 1 3 10 30 100 300 m")
    c.add_argument("--packets", type=int, default=20)
    c = sub.add_parser("curve")
    c.add_argument("--lo", type=float, default=2.437e9)
    c.add_argument("--chip", default="ad9361")
    c = sub.add_parser("bench")
    c.add_argument("--stations", type=int, nargs="+", default=[2, 16, 64, 256])
    c.add_argument("--symbols", type=int, nargs="+", default=[64, 1024])
    o = ap.parse_args()
    if o.cmd == "export":
        os.makedirs(os.path.join(HERE, "chips"), exist_ok=True)
        with open(os.path.join(HERE, "chips", "ad9361.json"), "w") as fh:
            json.dump(export(), fh, indent=1)
            fh.write("\n")
        return 0
    if o.cmd == "curve":
        return curve(o.lo, o.chip)
    if o.cmd == "bench":
        return bench(o.stations, o.symbols)
    failed = check(o.program, o.nvc_log, o.packets)
    print("%d check(s) failed" % failed if failed else "all checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
