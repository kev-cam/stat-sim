// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// SPDX-FileCopyrightText: 2026 D. Kevin Cameron
// Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
//
// wifi_rt.cpp -- 802.11a/g baseband software joined to a spectral RF model at the subcarriers.
//
// A transmitter's software ends where its IFFT would start and a receiver's begins where its FFT would
// have ended: what goes between them is 64 lines a symbol, and the RF is one complex gain a line and noise
// (`spectral`).  For comparison the same software over samples (`sampled`): IFFT, guard interval, a tapped
// delay line, noise on every sample, FFT.
//
// The baseband is the one of ../wifi_phy.py (scrambler, K = 7 code, puncturing, interleaver, mapping, pilots;
// channel estimate from the long training symbols, pilot phase, max-log demapping, soft Viterbi), with the
// frame's timing known.  wifi_rt.py checks it against that file, bit for bit, and runs the timings.
#include "wifi_baseband.h"

// ---------------------------------------------------------------------------------------------- interface
extern "C" {

void rt_wide(int on) { g_wide = on; }

// largest code distance from state 0 to a state along its shortest way: what SOFT's bound rests on
int rt_spread(void)
{
    int d[64], most = 0;
    for (int i = 0; i < 64; i++)
        d[i] = i ? 1000 : 0;
    for (int go = 0; go < 64; go++)
        for (int s = 0; s < 64; s++)
            for (int b = 0; b < 2; b++) {
                const int c = T.code[b << 6 | s], to = b << 5 | s >> 1, v = d[s] + (c & 1) + (c >> 1);
                if (v < d[to])
                    d[to] = v;
            }
    for (int v : d)
        most = v > most ? v : most;
    return most;
}

int rt_transmit(const uint8_t *psdu, int octets, int mbps, int scr0, float *out)      // out [symbols][2][64]
{
    const Rate *r = rate_of(mbps);
    std::vector<uint8_t> w;
    std::vector<Lines> x(symbols_of(*r, octets) + 3);
    const int n = transmit(psdu, octets, *r, scr0, x.data(), w);
    memcpy(out, x.data(), n * sizeof(Lines));
    return n;
}

int rt_receive(const float *in, int count, uint8_t *psdu, float *evm)
{
    Work w;
    w.y.resize(count);
    memcpy(w.y.data(), in, count * sizeof(Lines));
    return receive(w.y.data(), count, psdu, evm, w);
}

// lines through both kinds of RF, the same path; h gets the path's line gains
void rt_channel(const float *in, int count, uint64_t seed, int taps, double gain, double noise, double floor, int over_samples,
                float *out, float *h)
{
    static const Plans pl;
    const Channel c = make_channel(seed, taps, gain, noise, floor);
    std::vector<Lines> x(count), y(count);
    memcpy(x.data(), in, count * sizeof(Lines));
    Noise rng(seed + 1);
    if (over_samples)
        sampled(x.data(), count, c, rng, y.data(), pl);
    else
        spectral(x.data(), count, c, rng, y.data());
    memcpy(out, y.data(), count * sizeof(Lines));
    memcpy(h, &c.h, sizeof(Lines));
}

// One sender, `listeners` stations hearing and decoding every frame, on `threads` threads (each frame is one
// step: nobody starts the next before all are done with this one).
// res: air time, wall time, then thread-seconds in transmit / RF / receive, frames lost, EVM (mean ratio),
//      longest single frame's wall time, thread-seconds of `receive` in the Viterbi decoder,
//      longest single `receive`
void rt_bench(int mbps, int octets, int frames, int listeners, int threads, int over_samples, int taps, double gain, double noise,
              double floor, uint64_t seed, double *res)
{
    static const Plans pl;
    const Rate &r = *rate_of(mbps);
    const int n = symbols_of(r, octets) + 3;
    std::vector<Work> w(listeners);
    std::vector<Channel> ch;
    std::vector<Noise> rng;
    for (int i = 0; i < listeners; i++) {
        w[i].y.resize(n);
        ch.push_back(make_channel(seed + 100 + i, taps, gain, noise, floor));
        rng.emplace_back(seed + 100000 + i);
    }
    Work tx;
    tx.x.resize(n);
    std::vector<uint8_t> psdu(octets);
    std::vector<std::vector<uint8_t>> got(listeners, std::vector<uint8_t>(4096));
    double t_tx = 0, t_rf = 0, t_rx = 0, evm = 0, longest = 0, reply = 0;
    long lost = 0;
    uint64_t z = seed;
    Clock::time_point start = Clock::now();
    for (int f = -2; f < frames; f++) {
        if (f == 0) {                                                   // two to warm up
            t_tx = t_rf = t_rx = evm = longest = reply = 0;
            lost = 0;
            for (Work &v : w)
                v.t_dec = 0;
            start = Clock::now();
        }
        const auto t0 = Clock::now();
        for (int i = 0; i < octets; i++) {
            z = z * 6364136223846793005ULL + 1442695040888963407ULL;
            psdu[i] = z >> 56;
        }
        transmit(psdu.data(), octets, r, (int)((z >> 40) % 127), tx.x.data(), tx.tx);
        t_tx += since(t0);
        #pragma omp parallel for num_threads(threads) if (threads > 1) reduction(+ : t_rf, t_rx, evm, lost) reduction(max : reply) schedule(static)
        for (int i = 0; i < listeners; i++) {
            const auto a = Clock::now();
            if (over_samples)
                sampled(tx.x.data(), n, ch[i], rng[i], w[i].y.data(), pl);
            else
                spectral(tx.x.data(), n, ch[i], rng[i], w[i].y.data());
            t_rf += since(a);
            const auto b = Clock::now();
            float e = 0;
            const int len = receive(w[i].y.data(), n, got[i].data(), &e, w[i]);
            lost += len != octets || memcmp(got[i].data(), psdu.data(), octets) != 0;
            evm += e;
            const double took = since(b);
            t_rx += took;
            reply = fmax(reply, took);
        }
        longest = fmax(longest, since(t0));
    }
    res[1] = since(start);
    res[0] = frames * (16e-6 + 4e-6 * (n - 2));                           // preamble 16 us, then SIGNAL and DATA
    res[2] = t_tx;
    res[3] = t_rf;
    res[4] = t_rx;
    res[5] = lost;
    res[6] = evm / ((double)frames * listeners);
    res[7] = longest;
    res[9] = reply;
    res[8] = 0;
    for (const Work &v : w)
        res[8] += v.t_dec;
}

// lines -> what the live receiver makes of them: 1 good, -1 lost, 0 unfinished
int rt_live_receive(const float *in, int count, uint8_t *psdu, int *octets)
{
    static thread_local Live v;
    v.reset();
    Lines y;
    int got = 0;
    for (int s = 0; s < count && !got; s++) {
        memcpy(&y, in + s * 2 * K, sizeof y);
        got = v.push(y);
    }
    *octets = got ? v.octets : 0;
    memcpy(psdu, v.psdu, sizeof v.psdu);
    return got;
}

uint32_t rt_fcs(const uint8_t *p, int n) { return ~FCS.run(~0u, p, n); }

static void pin(int cpu)
{
    cpu_set_t c;
    CPU_ZERO(&c);
    CPU_SET(cpu, &c);
    sched_setaffinity(0, sizeof c, &c);
}

typedef std::chrono::duration<double, std::micro> Micros;
static double now_us(void) { return Micros(Clock::now().time_since_epoch()).count(); }
static double wait_until(double t)
{
    double n;
    while ((n = now_us()) < t)
        _mm_pause();
    return n;
}

// What the machine itself does to a loop that only reads the clock: every pause over 1 us -> gap[], how many
int rt_pauses(int cpu, double seconds, double *gap, int most)
{
    int n = 0;
    std::thread([&] {
        pin(cpu);
        double a = now_us();
        const double end = a + 1e6 * seconds;
        while (a < end && n < most) {
            const double b = now_us();
            if (b - a > 1)
                gap[n++] = b - a;
            a = b;
        }
    }).join();
    return n;
}

// Two stations, a thread and a core each, against the wall clock.  A sends a frame; its symbols reach B as each has
// been on the air; B decodes, checks the FCS and has SIFS = 16 us from the frame's end to have its acknowledgement
// ready.  A receives that in the same way; the next frame follows 34 us (DIFS) after.
// Per frame: reply[] us from the end of the frame to the acknowledgement ready to send (-1: frame lost),
//            late[]  the most any symbol before the last was done after its arrival, us
//            acked[] 1: A decoded the acknowledgement
//            work[]  the longest B was at one symbol, us
void rt_live(int mbps, int octets, int frames, int cpu_a, int cpu_b, int taps, double gain, double noise, double floor, uint64_t seed,
             double *reply, double *late, double *work, int *acked)
{
    struct alignas(64) Air {
        std::atomic<int> number{0};                                     // of the frame now described
        double start;
        int count;
        std::vector<Lines> x;
    } data, ack;
    data.x.resize(1400);
    ack.x.resize(16);
    const double SIFS = 16, DIFS = 34;
    const Channel ch = make_channel(seed, taps, gain, noise, floor);        // the same both ways
    const auto arrives = [](const Air &a, int s) { return a.start + (s < 2 ? 16 : 16 + 4 * (s - 1)); };       // the end of symbol s

    std::thread b([&] {
        pin(cpu_b);
        Live rx;
        Noise rng(seed + 1);
        std::vector<uint8_t> tmp;
        for (int f = 0; f < frames; f++) {
            while (data.number.load(std::memory_order_acquire) != f + 1)
                _mm_pause();
            rx.reset();
            int got = 0, s = 0;
            double behind = 0, longest = 0;
            for (; s < data.count && !got; s++) {
                const double due = arrives(data, s), t = wait_until(due);
                Lines y;
                spectral(&data.x[s], 1, ch, rng, &y);
                got = rx.push(y);
                const double e = now_us();
                longest = fmax(longest, e - t);
                if (!got)
                    behind = fmax(behind, e - due);
            }
            const double end = arrives(data, data.count - 1);
            if (got == 1) {
                uint8_t p[14] = {0xD4, 0, 0, 0};
                memcpy(p + 4, rx.psdu + 10, 6);                         // to whom the frame came from
                const uint32_t c = rt_fcs(p, 10);
                memcpy(p + 10, &c, 4);
                ack.count = transmit(p, 14, *rate_of(mbps >= 24 ? 24 : mbps >= 12 ? 12 : 6), f % 127, ack.x.data(), tmp);
                reply[f] = now_us() - end;
            } else {
                ack.count = 0;
                reply[f] = -1;
            }
            late[f] = behind;
            work[f] = longest;
            ack.start = end + SIFS;
            ack.number.store(f + 1, std::memory_order_release);
        }
    });
    std::thread a([&] {
        pin(cpu_a);
        Live rx;
        Noise rng(seed + 2);
        std::vector<uint8_t> p(octets), tmp;
        uint64_t z = seed;
        double free_at = now_us() + 1000;
        for (int f = 0; f < frames; f++) {
            for (uint8_t &v : p) {
                z = z * 6364136223846793005ULL + 1442695040888963407ULL;
                v = z >> 56;
            }
            const uint32_t c = rt_fcs(p.data(), octets - 4);
            memcpy(p.data() + octets - 4, &c, 4);
            data.count = transmit(p.data(), octets, *rate_of(mbps), f % 127, data.x.data(), tmp);
            data.start = fmax(free_at, now_us() + 1);
            const double end = arrives(data, data.count - 1);
            data.number.store(f + 1, std::memory_order_release);
            while (ack.number.load(std::memory_order_acquire) != f + 1)
                _mm_pause();
            int got = 0;
            rx.reset();
            for (int s = 0; s < ack.count && !got; s++) {
                wait_until(arrives(ack, s));
                Lines y;
                spectral(&ack.x[s], 1, ch, rng, &y);
                got = rx.push(y);
            }
            acked[f] = got == 1 && rx.octets == 14 && rx.psdu[0] == 0xD4 && !memcmp(rx.psdu + 4, p.data() + 10, 6);
            free_at = end + SIFS + 16 + 4 * 8 + DIFS;
        }
    });
    a.join();
    b.join();
}

}
