#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPDX-FileCopyrightText: 2026 D. Kevin Cameron
# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
"""
wifi_sym.py -- the symbol-aligned Wi-Fi arena: many stations, linear between the antennas, on a GPU.

All stations keep one 4 us symbol clock.  While every path is shorter than the guard interval, a
path of delay tau is one complex gain on each line, exactly, and what a station receives on a line
is the sum over the senders of (gain of the pair on that line) x (line sent), plus noise.

    make                                   builds libwifi_sym.so
    wifi_sym.py check [--nvc-build DIR --work DIR]
                                           the checks; with an nvc build, against its Wi-Fi arena too
    wifi_sym.py bench [--stations N ...]   real-time factor, GPU against this machine's CPU

What a run may assume is checked, not trusted: a path longer than the guard interval is refused, and
so is a residual carrier error that would spill more than -40 dB of a line into the others.  Received
power comes back per symbol, so that a caller can see where a front end would have left its linear
range (`over`).
"""
import argparse
import ctypes
import math
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import wifi_phy as phy          # noqa: E402

K = phy.N_FFT
DF = phy.FS / K
T_SYM = phy.N_SYM / phy.FS
GUARD = phy.N_CP / phy.FS
C0 = 299792458.0
LINE_F = np.where(np.arange(K) < K // 2, np.arange(K), np.arange(K) - K) * DF
SPILL_LIMIT = 1e-4              # of a line's power into the others, from a residual carrier error
MAX_RESIDUAL = DF * math.sqrt(3.0 * SPILL_LIMIT) / math.pi          # spill ~ (pi e)^2 / 3, e in lines


def thermal(noise_figure_db=6.0):
    """The rms of the noise on a line, sqrt(W)."""
    return math.sqrt(1.380649e-23 * 290.0 * DF * 10 ** (noise_figure_db / 10))


# ---------------------------------------------------------------------------------------------- paths
class Paths:
    """Paths between n stations: listener, sender, complex gain at the carrier (its phase over the path
    included) and delay in seconds, one entry a path."""

    def __init__(self, n, listener, sender, gain, tau):
        self.n = n
        pair = np.asarray(listener, np.int64) * n + np.asarray(sender, np.int64)
        order = np.argsort(pair, kind="stable")
        self.pair = pair[order]
        self.gain = np.asarray(gain, np.complex128)[order]
        self.tau = np.asarray(tau, np.float64)[order]
        if len(pair) and (self.pair[0] < 0 or self.pair[-1] >= n * n):
            raise ValueError("a path names a station that is not there")
        if len(pair) and not (self.tau.min() >= 0.0 and self.tau.max() <= GUARD):
            raise ValueError("a path of %.0f ns: outside the guard interval (%.0f ns), one gain a line does not hold"
                             % (1e9 * (self.tau.max() if self.tau.max() > GUARD else self.tau.min()), 1e9 * GUARD))
        self.first = np.searchsorted(self.pair, np.arange(n * n + 1)).astype(np.int64)

    def gains(self):
        """H [line][sender][listener] in double, by numpy: the reference for the device's."""
        h = np.zeros((K, self.n * self.n), complex)
        for k in range(K):
            v = self.gain * np.exp(-2j * np.pi * ((LINE_F[k] * self.tau) % 1.0))
            h[k] = np.bincount(self.pair, v.real, self.n ** 2) + 1j * np.bincount(self.pair, v.imag, self.n ** 2)
        return h.reshape(K, self.n, self.n).transpose(0, 2, 1)


def free_space(pos, fc, walls=(), reflection=0.5):
    """Line of sight between all pairs of `pos` ([n][3], metres) and one bounce off each of `walls`
    ((axis, coordinate): an infinite plane), `reflection` its amplitude (negated: the phase turns)."""
    pos = np.asarray(pos, float)
    n = len(pos)
    i, j = np.nonzero(~np.eye(n, dtype=bool))
    parts = []
    for wall in (None,) + tuple(walls):
        src = pos.copy()
        a = 1.0
        if wall is not None:
            src[:, wall[0]] = 2 * wall[1] - src[:, wall[0]]
            a = -reflection
        d = np.sqrt(((pos[i] - src[j]) ** 2).sum(axis=1))
        if d.min() <= 0:
            raise ValueError("two stations in one place")
        parts.append((i, j, a * C0 / (4 * np.pi * d * fc) * np.exp(-2j * np.pi * ((fc * d / C0) % 1.0)), d / C0))
    return Paths(n, *[np.concatenate(p) for p in zip(*parts)])


# ---------------------------------------------------------------------------------------------- the arena
def turns(cfo_hz):
    """Carrier errors -> 64-bit fractions of a turn per symbol."""
    return np.array([int(round(f * T_SYM * 2.0 ** 64)) % (1 << 64) for f in cfo_hz], np.uint64)


class Window:
    """What a run gives: y [line][symbol][listener] or None, power (W), and against the sender each
    listener wants the squared error of the equalised lines and the squared lines sent, [symbol][listener]."""

    def __init__(self, y, power, err, ref, seconds):
        self.y, self.power, self.err, self.ref, self.seconds = y, power, err, ref, seconds

    def evm_db(self):
        """Per listener over the window; nan where it wanted nobody or nobody sent."""
        e, r = self.err.sum(axis=0, dtype=float), self.ref.sum(axis=0, dtype=float)
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(r > 0, 10 * np.log10(e / r), np.nan)

    def over(self, limit_w):
        """Which (symbol, listener) received more than a front end's linear range."""
        return self.power > limit_w


class Arena:
    """n stations on the GPU.  cfo_hz: what is left of each station's carrier error after correction.
    noise: the rms of the noise on a line, per listener or one for all, sqrt(W)."""

    def __init__(self, n, max_symbols, noise=0.0, cfo_hz=None, seed=1, library=None):
        self.lib = ctypes.CDLL(library or os.path.join(HERE, "libwifi_sym.so"))
        self.lib.ws_open.restype = ctypes.c_void_p
        self.lib.ws_error.restype = ctypes.c_char_p
        self.n, self.seed, self.h = n, seed, None
        self.noise = np.broadcast_to(np.asarray(noise, np.float32), (n,)).copy()
        cfo = np.zeros(n) if cfo_hz is None else np.asarray(cfo_hz, float)
        if cfo.shape != (n,):
            raise ValueError("one carrier error a station")
        if n > 1 and cfo.max() - cfo.min() > MAX_RESIDUAL:
            raise ValueError("carriers %.0f Hz apart: more than %.0f Hz spills over -40 dB of a line into the others"
                             % (cfo.max() - cfo.min(), MAX_RESIDUAL))
        self.turn = turns(cfo)
        self.h = self.lib.ws_open(ctypes.c_int(n), ctypes.c_int(max_symbols))
        if not self.h:
            raise RuntimeError(self.lib.ws_error().decode())

    def close(self):
        if self.h:
            self.lib.ws_close(ctypes.c_void_p(self.h))
            self.h = None

    __del__ = close

    def _call(self, rc):
        if rc:
            raise RuntimeError(self.lib.ws_error().decode())

    def channel(self, paths):
        """The paths from now on (stations moved, a gain changed): computed here, held until the next call."""
        if paths.n != self.n:
            raise ValueError("paths between %d stations, an arena of %d" % (paths.n, self.n))
        self._call(self.lib.ws_channel(ctypes.c_void_p(self.h), ctypes.c_double(DF), _p(paths.first), _p(paths.gain), _p(paths.tau)))

    def run(self, x, first_symbol=0, wanted=None, lines=True, again=None):
        """x: [line][symbol][sender], complex64, sqrt(W).  wanted: the sender each listener is after, -1
        for none.  lines=False brings back only the sums.  x=None, again=symbols: the last x once more."""
        ns = again if x is None else x.shape[1]
        if x is not None:
            if x.shape != (K, ns, self.n):
                raise ValueError("x is %r, not [%d][symbols][%d]" % (x.shape, K, self.n))
            x = np.ascontiguousarray(x, np.complex64)
        w = np.full(self.n, -1, np.int32) if wanted is None else np.array(wanted, np.int32)
        if w.shape != (self.n,) or w.max() >= self.n or (w == np.arange(self.n)).any():
            raise ValueError("wanted: another station, or -1, for each")
        y = np.empty((K, ns, self.n), np.complex64) if lines else None
        out = [np.empty((ns, self.n), np.float32) for _ in range(3)]
        seconds = np.zeros(3)
        self._call(self.lib.ws_run(ctypes.c_void_p(self.h), ctypes.c_int(ns), ctypes.c_uint64(first_symbol), _p(x), _p(self.turn),
                                   _p(self.noise), _p(w), ctypes.c_uint64(self.seed), _p(y), *[_p(o) for o in out], _p(seconds)))
        return Window(y, *out, seconds)


def _p(a):
    return None if a is None else a.ctypes.data_as(ctypes.c_void_p)


# ---------------------------------------------------------------------------------------------- frames as lines
def frame_lines(ppdu):
    """A PPDU's symbol periods as lines, [symbol][line]: two of short training, two of long training, then
    SIGNAL and DATA; unit mean power is sum |X|^2 = 1.  The long field has one guard interval of 32
    samples in front of its two symbols, so cut into 80-sample periods its first body is the training
    symbol 16 samples early."""
    early = phy.LTF_FREQ * np.exp(-2j * np.pi * np.arange(K) * 16 / K)
    return np.array([phy.STF_FREQ, phy.STF_FREQ, early, phy.LTF_FREQ] + ppdu.symbols) * phy.SCALE


def receive_lines(y, backoff=0):
    """Received lines of a frame [symbol][line] -> phy.Reception, by the reference receiver: the lines
    become the samples it takes (cyclic guard in front), with the timing known."""
    body = np.fft.ifft(y, axis=1) * K
    x = np.concatenate((body[:, -phy.N_CP:], body), axis=1).reshape(-1)
    level = math.sqrt(np.mean(np.abs(x[160:320]) ** 2))
    return phy.decode(np.concatenate((x / level, np.zeros(8))), start=0, cfo_hz=0.0)


# ---------------------------------------------------------------------------------------------- checks
def rel(got, want):
    return float(np.max(np.abs(got - want)) / np.max(np.abs(want)))


def random_scene(rng, n, ns, npath=3):
    i, j = np.nonzero(~np.eye(n, dtype=bool))
    i, j = np.repeat(i, npath), np.repeat(j, npath)
    g = (rng.standard_normal(len(i)) + 1j * rng.standard_normal(len(i))) * 10 ** rng.uniform(-3, 0, len(i))
    x = (rng.standard_normal((K, ns, n)) + 1j * rng.standard_normal((K, ns, n))).astype(np.complex64)
    return Paths(n, i, j, g, rng.uniform(0, GUARD, len(i))), x


def check(nvc_build=None, work=None):
    failed = 0

    def say(ok, what, detail=""):
        nonlocal failed
        failed += not ok
        print("  %s %-62s %s" % ("ok  " if ok else "FAIL", what, detail))
        sys.stdout.flush()

    rng = np.random.default_rng(5)

    # 1. the device against the same sum in double, carrier errors included, far into a run
    for n, ns, s0 in ((2, 1, 0), (7, 33, 12345), (65, 40, 3000000007), (300, 9, 1)):
        paths, x = random_scene(rng, n, ns)
        cfo = rng.uniform(-0.5, 0.5, n) * MAX_RESIDUAL
        a = Arena(n, ns + 3, cfo_hz=cfo)
        a.channel(paths)
        w = (np.arange(n) + 1) % n
        got = a.run(x, s0, wanted=w)
        t = turns(cfo)
        ph = np.array([[float((int(t[j]) * (s0 + s)) % (1 << 64)) / 2.0 ** 64 for j in range(n)] for s in range(ns)])
        ph = np.exp(2j * np.pi * ph)
        h = paths.gains()
        sent = x.astype(complex) * ph
        want = np.matmul(sent, h) * ph.conj()
        r = rel(got.y, want)
        p = rel(got.power, (np.abs(want) ** 2).sum(axis=0))
        hw = h[:, w, np.arange(n)][:, None, :]
        e = (np.abs(np.matmul(sent, h) / hw - sent[:, :, w]) ** 2).sum(axis=0)
        ev = float(np.max(np.abs(got.err - e) / np.maximum(e, 1e-30)))
        if n == 2:                                   # one sender: nothing but rounding is left of the error
            ev = float(got.err.max() / got.ref.max())
        say(r < 1e-6 and p < 3e-6 and ev < 1e-4, "%d stations, %d symbols from %d: against double" % (n, ns, s0),
            "lines %.0e (%.0f dB), power %.0e, error sums %.0e" % (r, 20 * math.log10(r), p, ev))
        a.close()

    # 2. one gain a line against the samples on the air: real frames, echoes, delays that are not whole samples
    fc = 5.18e9
    pos = np.array([[0, 0, 1], [11.3, 4.1, 2], [31.7, -8.2, 1.5], [77.0, 20.0, 1]])
    paths = free_space(pos, fc, walls=((1, 25.0), (0, -30.0)))
    n = len(pos)
    frames = [phy.encode(rng.integers(0, 256, 60, np.uint8), r) for r in (54, 24, 12, 6)]
    lines = [frame_lines(f) for f in frames]
    ns = max(len(v) for v in lines)
    x = np.zeros((K, ns, n), complex)
    for j, v in enumerate(lines):
        x[:, :len(v), j] = v.T * 10 ** (-j / 10)
    a = Arena(n, ns)
    a.channel(paths)
    got = a.run(x).y
    # the lines are the standard's own samples
    worst = 0.0
    for f, v in zip(frames, lines):
        body = np.fft.ifft(v, axis=1) * K
        air = np.concatenate((body[:, -phy.N_CP:], body), axis=1).reshape(-1)
        worst = max(worst, rel(air, f.samples(window=False)[:len(air)]))
    say(worst < 1e-12, "a frame's lines are the reference transmitter's samples", "%.0e" % worst)
    want = np.zeros((K, ns, n), complex)
    t = (np.arange(ns)[:, None] * phy.N_SYM + phy.N_CP + np.arange(K)[None, :]) / phy.FS      # each listener's transform windows
    for p, g, tau in zip(paths.pair, paths.gain, paths.tau):
        i, j = divmod(int(p), n)
        at = t - tau                                 # when what is heard now was sent, on a sender's continuous signal
        sym = np.floor(at / T_SYM + 1e-9).astype(int)
        since = at - sym * T_SYM - GUARD
        heard = np.zeros((ns, K), complex)
        ok = sym >= 0
        for k in range(K):
            heard[ok] += (x[k, :, j][sym[ok]]) * np.exp(2j * np.pi * LINE_F[k] * since[ok])
        want[:, :, i] += g * np.fft.fft(heard, axis=1).T / K
    r = rel(got, want)
    say(r < 1e-6, "against the continuous signals sampled at each antenna, 3 paths a pair", "%.0e (%.0f dB)" % (r, 20 * math.log10(r)))
    a.close()

    # 3. frames through noise and echoes into the reference receiver
    good, evms = 0, []
    for j, f in enumerate(frames):
        x1 = np.zeros((K, ns, n), complex)
        x1[:, :len(lines[j]), j] = lines[j].T * math.sqrt(0.05)
        a = Arena(n, ns, noise=thermal(), seed=11 + j)
        a.channel(paths)
        w = np.full(n, j)
        w[j] = -1
        res = a.run(x1, wanted=w)
        for i in range(n):
            if i != j:
                rx = receive_lines(res.y[:, :len(lines[j]), i].T)
                good += rx.ok and rx.psdu == f.psdu
                evms.append(res.evm_db()[i])
        a.close()
    say(good == n * (n - 1), "17 dBm frames at 54, 24, 12, 6 Mb/s decode at every station", "%d of %d, EVM %.1f to %.1f dB" % (good, n * (n - 1), min(evms), max(evms)))
    # and a frame sent over another one of the same strength does not
    x2 = np.zeros((K, ns, n), complex)
    x2[:, :len(lines[0]), 0] = lines[0].T
    x2[:, :len(lines[1]), 1] = lines[1].T * (np.abs(paths.gains()[1, 0, 2]) / np.abs(paths.gains()[1, 1, 2]))
    a = Arena(n, ns, noise=thermal())
    a.channel(paths)
    res = a.run(x2, wanted=[-1, -1, 0, -1])
    rx = receive_lines(res.y[:, :len(lines[0]), 2].T)
    say(not (rx.ok and rx.psdu == frames[0].psdu) and res.evm_db()[2] > -10, "two frames of one strength at once are lost", "EVM %.1f dB" % res.evm_db()[2])
    a.close()

    # 4. the noise: its size, independence, and that cutting a run into windows changes nothing
    n, ns = 40, 500
    paths, x = random_scene(rng, n, ns)
    sig = np.linspace(0.5, 2.0, n).astype(np.float32)
    a = Arena(n, ns, noise=sig, seed=99, cfo_hz=np.linspace(0, 100, n))
    a.channel(paths)
    z = a.run(np.zeros((K, ns, n), np.complex64)).y / sig
    m = z.size
    stats = dict(mean=abs(z.mean()) * math.sqrt(m), power=abs((np.abs(z) ** 2).mean() - 1) * math.sqrt(m),
                 circular=abs((z * z).mean()) * math.sqrt(m / 2), kurtosis=abs((np.abs(z) ** 4).mean() - 2) * math.sqrt(m / 20))
    for name, u, v in (("line", z[1:], z[:-1]), ("symbol", z[:, 1:], z[:, :-1]), ("station", z[:, :, 1:], z[:, :, :-1])):
        stats["next " + name] = abs((u * v.conj()).mean()) * math.sqrt(u.size)
    say(max(stats.values()) < 4.5, "noise: %d values, each statistic in standard errors" % m, ", ".join("%s %.1f" % kv for kv in stats.items()))
    whole = a.run(x, 70).y
    parts = np.concatenate([a.run(x[:, c:d], 70 + c).y for c, d in ((0, 1), (1, 200), (200, ns))], axis=1)
    r = rel(parts, whole)
    say(r < 1e-6, "one window or three: the same signal and the same noise", "%.0e" % r)
    a.close()

    # 5. what does not hold is refused
    def refused(f):
        try:
            f()
        except ValueError:
            return True
        return False
    say(refused(lambda: free_space([[0, 0, 0], [240.0, 0, 0]], fc)) and not refused(lambda: free_space([[0, 0, 0], [239.0, 0, 0]], fc)),
        "a path longer than the guard interval is refused")
    say(refused(lambda: Arena(2, 1, cfo_hz=[0, 1.01 * MAX_RESIDUAL])), "a carrier error over %.0f Hz is refused" % MAX_RESIDUAL)
    e = MAX_RESIDUAL / DF
    tone = np.exp(2j * np.pi * e * np.arange(K) / K)
    spill = 1 - abs(tone.mean()) ** 2
    say(0.9 < spill / SPILL_LIMIT < 1.1, "that error spills what it is said to", "%.1f dB" % (10 * math.log10(spill)))

    if nvc_build:
        check_nvc(nvc_build, work, say)
    else:
        print("  not run: against nvc's Wi-Fi arena (needs --nvc-build or NB)")
    return failed


def check_nvc(nvc_build, work, say):
    """The same frames sent through the VHDL arena (rf_air_wifi) by its ideal stations.  That arena takes
    a path's delay up to the listener's next sample, so here the delays are rounded up as well."""
    import wifi_air_check as air
    rng = np.random.default_rng(8)
    places = [(0.0, 0.0), (47.3, 0.0), (21.9, 88.1)]
    case = air.Case("symbol aligned", places, [], run_us=230.0)
    fc = air.channel_hz(6)
    frames = [phy.encode(rng.integers(0, 256, 40, np.uint8), r) for r in (54, 24, 12)]
    lines = [frame_lines(f) for f in frames]
    ns = max(map(len, lines))
    x = np.zeros((K, ns, 3), complex)
    c0 = 2000
    for j, v in enumerate(lines):
        amp = (0.1, 0.03, 0.2)[j]
        x[:, :len(v), j] = v.T * amp
        case.tx[j].append((c0, frames[j].samples(window=False)[:len(v) * phy.N_SYM] * amp))
    tool = air.Tool(nvc_build, work)
    d = os.path.join(tool.work, "symbol_aligned")
    case.files(d)
    tool.generate(d, case.generics())
    t0 = time.time()
    tool.sh(d, *tool.run_cmd()[len(tool.nvc):])
    took = time.time() - t0
    a = Arena(3, ns)
    paths = free_space([p + (0.0,) for p in places], fc)
    paths.tau = np.ceil(paths.tau * phy.FS) / phy.FS
    a.channel(paths)
    got = a.run(x).y
    a.close()
    worst = 0.0
    for i in range(3):
        heard, _ = air.heard(os.path.join(d, "a%d.rx" % i))
        y = np.array([[heard.get(c0 + 2 * (s * phy.N_SYM + phy.N_CP + q), 0) for q in range(K)] for s in range(ns)])
        worst = max(worst, rel(got[:, :, i], np.fft.fft(y, axis=1).T / K))
    say(worst < 1e-6, "against nvc's Wi-Fi arena: three frames at once, three stations", "%.0e (%.0f dB); nvc took %.1f s"
        % (worst, 20 * math.log10(worst), took))


# ---------------------------------------------------------------------------------------------- timing
def bench(stations, windows, repeat=5):
    """Air time / wall time.  Three ways to use the device, and the matrix product alone on the CPU
    (single precision, OpenBLAS; the best of one thread, its own threads on each line, and a line a thread
    on half or all of the logical processors)."""
    from concurrent.futures import ThreadPoolExecutor
    cores = os.cpu_count()
    print("%8s %7s %9s | %12s %12s %12s | %12s | %8s" % ("stations", "symbols", "air ms", "GPU resident", "GPU sums", "GPU all", "CPU product", "resident/CPU"))
    rng = np.random.default_rng(3)
    for n in stations:
        side = min(160.0, 4.0 * math.sqrt(n))
        pos = np.column_stack((rng.uniform(0, side, (n, 2)), rng.uniform(1, 3, n)))
        paths = free_space(pos, 5.18e9, walls=((0, 0.0), (1, 0.0)) if n <= 512 else ())
        for ns in windows:
            if K * 8 * (n * n + 2 * n * ns) > 11e9:
                print("%8d %7d  skipped: over 11 GB on the device" % (n, ns))
                continue
            x = np.empty((K, ns, n), np.complex64)
            x.real, x.imag = rng.standard_normal((2, K, ns, n), np.float32) * 0.01
            a = Arena(n, ns, noise=thermal())
            a.channel(paths)
            w = (np.arange(n) + 1) % n
            a.run(x, wanted=w)
            best = [min(sum(a.run(None, again=ns, wanted=w, lines=False).seconds) for _ in range(repeat)),
                    min(sum(a.run(x, wanted=w, lines=False).seconds) for _ in range(repeat)),
                    min(sum(a.run(x, wanted=w).seconds) for _ in range(repeat))]
            a.close()
            h = paths.gains().astype(np.complex64)
            y = np.empty_like(x)
            cpu = []
            for workers, own in ((1, 1), (1, cores // 2), (cores // 2, 1), (cores, 1)):
                blas_threads(own)
                with ThreadPoolExecutor(workers) as ex:
                    for _ in range(3):
                        t0 = time.perf_counter()
                        list(ex.map(lambda k: np.matmul(x[k], h[k], out=y[k]), range(K)))
                        cpu.append(time.perf_counter() - t0)
            air = ns * T_SYM
            f = [air / b for b in best]
            print("%8d %7d %9.2f | %11.3gx %11.3gx %11.3gx | %11.3gx | %8.1f" % (n, ns, air * 1e3, *f, air / min(cpu), min(cpu) / best[0]))
            sys.stdout.flush()


def blas_threads(count):
    """numpy's own OpenBLAS: how many threads it may use."""
    import glob
    for so in glob.glob(os.path.join(os.path.dirname(np.__file__), "..", "numpy.libs", "*openblas*")) + ["libopenblas.so.0", "libblas.so.3"]:
        try:
            lib = ctypes.CDLL(so)
        except OSError:
            continue
        for name in ("openblas_set_num_threads", "scipy_openblas_set_num_threads64_", "openblas_set_num_threads64_"):
            if hasattr(lib, name):
                getattr(lib, name)(ctypes.c_int(count))
                return
    raise SystemExit("cannot set the BLAS threads: the CPU column would not mean anything")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--nvc-build", default=os.environ.get("NB"))
    c.add_argument("--work", default="work_sym")
    b = sub.add_parser("bench")
    b.add_argument("--stations", type=int, nargs="+", default=[2, 16, 64, 256, 1024])
    b.add_argument("--symbols", type=int, nargs="+", default=[16, 256, 4096])
    o = ap.parse_args()
    if o.cmd == "bench":
        return bench(o.stations, o.symbols)
    failed = check(o.nvc_build, o.work)
    print("%d check(s) failed" % failed if failed else "all checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
