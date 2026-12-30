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
#include <fftw3.h>
#include <immintrin.h>
#include <omp.h>
#include <sched.h>

#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <thread>
#include <vector>

static const int K = 64, CP = 16;
struct alignas(32) Lines { float re[K], im[K]; };

// ---------------------------------------------------------------------------------------------- tables
struct Rate { int mbps, nbpsc, ncbps, ndbps, punct; int bits[4]; };      // punct: 0 1/2, 1 2/3, 2 3/4
static const Rate RATES[8] = {{6, 1, 48, 24, 0, {1, 1, 0, 1}}, {9, 1, 48, 36, 2, {1, 1, 1, 1}}, {12, 2, 96, 48, 0, {0, 1, 0, 1}},
                              {18, 2, 96, 72, 2, {0, 1, 1, 1}}, {24, 4, 192, 96, 0, {1, 0, 0, 1}}, {36, 4, 192, 144, 2, {1, 0, 1, 1}},
                              {48, 6, 288, 192, 1, {0, 0, 0, 1}}, {54, 6, 288, 216, 2, {0, 0, 1, 1}}};
static const int LTF[53] = {1, 1, -1, -1, 1, 1, -1, 1, -1, 1, 1, 1, 1, 1, 1, -1, -1, 1, 1, -1, 1, -1, 1, 1, 1, 1, 0,
                            1, -1, -1, 1, 1, -1, 1, -1, 1, -1, -1, -1, -1, -1, 1, 1, -1, -1, 1, -1, 1, -1, 1, 1, 1, 1};
static const float PV[4] = {1, 1, 1, -1};
static const float SC = 0.13867504905630729f;                             // 1 / sqrt(52)

static struct Tables {
    int data[48], pilot[4], used[52];
    float ltf[K], polarity[127], level[4][8], kmod[7];
    uint8_t scr[127], code[128];                                        // the scrambler from all ones; the coder's two bits
    uint8_t bits[256][8], run[127 + 256];                                // an octet's bits; the scrambler's sequence, long
    uint16_t source[8][288];                                            // carrier c's bit t: which coder output, [c * bits + t] -> [A 216 | B 216]
    uint16_t place[8][432];                                             // coder output (A, B in turn) -> [t * 48 + c], or 288: not sent
    alignas(32) int8_t ga[32], gb[32];
    alignas(32) int16_t sa[32], sb[32];                                 // Viterbi: signs of the two code bits, state 0 .. 31, even predecessor
    Tables()
    {
        int d = 0, p = 0, u = 0;
        memset(ltf, 0, sizeof ltf);
        for (int k = -26; k <= 26; k++) {
            if (!k)
                continue;
            const int at = (k + K) % K;
            ltf[at] = LTF[k + 26];
            used[u++] = at;
            if (k == -21 || k == -7 || k == 7 || k == 21)
                pilot[p++] = at;
            else
                data[d++] = at;
        }
        int s = 127;
        for (int i = 0; i < 127; i++) {
            const int b = ((s >> 6) ^ (s >> 3)) & 1;
            s = ((s << 1) | b) & 127;
            scr[i] = b;
            polarity[i] = 1.0f - 2.0f * b;
        }
        for (int w = 0; w < 128; w++) {                                 // bit 6 the newest .. bit 0 the oldest
            auto t = [&](int i) { return (w >> (6 - i)) & 1; };
            code[w] = (t(0) ^ t(2) ^ t(3) ^ t(5) ^ t(6)) | (t(0) ^ t(1) ^ t(2) ^ t(3) ^ t(6)) << 1;
        }
        for (int st = 0; st < 32; st++) {
            const int c = code[(st << 1) & 63];                        // newest bit 0, from predecessor 2 st
            sa[st] = (c & 1) ? 1 : -1;
            sb[st] = (c & 2) ? 1 : -1;
            ga[st] = sa[st];
            gb[st] = sb[st];
        }
        const float g1[2] = {-1, 1}, g2[4] = {-3, -1, 3, 1}, g3[8] = {-7, -5, -1, -3, 7, 5, 1, 3};
        memcpy(level[1], g1, sizeof g1);
        memcpy(level[2], g2, sizeof g2);
        memcpy(level[3], g3, sizeof g3);
        kmod[1] = 1; kmod[2] = 1 / sqrtf(2); kmod[4] = 1 / sqrtf(10); kmod[6] = 1 / sqrtf(42);
        for (int v = 0; v < 256; v++)
            for (int b = 0; b < 8; b++)
                bits[v][b] = v >> b & 1;
        for (int i = 0; i < 127 + 256; i++)
            run[i] = scr[i % 127];
        for (int q = 0; q < 8; q++) {
            const Rate &r = RATES[q];
            const int bp = r.nbpsc, n = r.ncbps, h = bp / 2 > 1 ? bp / 2 : 1;
            int k = 0;
            for (int j = 0; j < 2 * r.ndbps; j++) {
                const int step = j / 2, ab = j & 1, ph = r.punct == 2 ? step % 3 : r.punct == 1 ? step % 2 : 0;
                place[q][j] = 288;
                if ((ph == 1 && ab) || (ph == 2 && !ab))
                    continue;
                const int i = n / 16 * (k % 16) + k / 16, to = h * (i / h) + (i + n - 16 * i / n) % h;
                k++;
                place[q][j] = to % bp * 48 + to / bp;
                source[q][to] = ab * 216 + step;
            }
        }
    }
} T;

static const Rate *rate_of(int mbps)
{
    for (const Rate &r : RATES)
        if (r.mbps == mbps)
            return &r;
    return nullptr;
}
static int symbols_of(const Rate &r, int octets) { return (16 + 8 * octets + 6 + r.ndbps - 1) / r.ndbps; }

// ---------------------------------------------------------------------------------------------- transmitter
// one symbol: ndbps data bits at d (the six before them are there too) -> coder, puncturing, interleaver, mapping, pilots
static void make_symbol(const uint8_t *__restrict d, const Rate &r, int pilot_index, Lines &x)
{
    uint8_t c[432];                                                     // A's, then B's
    for (int i = 0; i < r.ndbps; i++) {
        c[i] = d[i] ^ d[i - 2] ^ d[i - 3] ^ d[i - 5] ^ d[i - 6];
        c[216 + i] = d[i] ^ d[i - 1] ^ d[i - 2] ^ d[i - 3] ^ d[i - 6];
    }
    const int bp = r.nbpsc, half = bp > 1 ? bp / 2 : 1;
    const uint16_t *from = T.source[&r - RATES];
    memset(&x, 0, sizeof x);
    const float s = T.kmod[bp] * SC;
    auto axis = [&](const uint16_t *f) {
        int i = 0;
        for (int t = 0; t < half; t++)
            i = i << 1 | c[f[t]];
        return T.level[half][i] * s;
    };
    for (int k = 0; k < 48; k++, from += bp) {
        x.re[T.data[k]] = axis(from);
        if (bp > 1)
            x.im[T.data[k]] = axis(from + half);
    }
    for (int p = 0; p < 4; p++)
        x.re[T.pilot[p]] = PV[p] * T.polarity[pilot_index % 127] * SC;
}

// psdu -> two long training symbols, SIGNAL, DATA: symbols_of() + 3 of them (the short field carries nothing
// a receiver with known timing uses).  scr0: where in its sequence the scrambler starts.
static int transmit(const uint8_t *psdu, int octets, const Rate &r, int scr0, Lines *x, std::vector<uint8_t> &w)
{
    for (int l = 0; l < 2; l++)
        for (int k = 0; k < K; k++) {
            x[l].re[k] = T.ltf[k] * SC;
            x[l].im[k] = 0;
        }
    uint8_t all[6 + 24] = {0}, *sig = all + 6;
    int parity = 0;
    for (int i = 0; i < 4; i++)
        sig[i] = r.bits[i];
    for (int i = 0; i < 12; i++)
        sig[5 + i] = octets >> i & 1;
    for (int i = 0; i < 17; i++)
        parity ^= sig[i];
    sig[17] = parity;
    make_symbol(sig, RATES[0], 0, x[2]);
    const int ns = symbols_of(r, octets), n = ns * r.ndbps, tail = 16 + 8 * octets;
    w.resize(6 + n + 32);
    uint8_t *d = w.data() + 6;
    memset(w.data(), 0, 6 + 16);
    for (int i = 0; i < octets; i++)
        memcpy(d + 16 + 8 * i, T.bits[psdu[i]], 8);
    for (int i = tail; i < n; i++)
        d[i] = 0;
    for (int i = 0, at = scr0 % 127; i < n; i += 127) {
        const int m = n - i < 127 ? n - i : 127;
        for (int k = 0; k < m; k++)
            d[i + k] ^= T.run[at + k];
    }
    memset(d + tail, 0, 6);
    for (int s = 0; s < ns; s++)
        make_symbol(d + s * r.ndbps, r, s + 1, x[3 + s]);
    return ns + 3;
}

// ---------------------------------------------------------------------------------------------- receiver
// 16-bit path metrics, kept as the reference for the one below
static void viterbi16(const int8_t *soft, int n, uint8_t *bits, std::vector<uint64_t> &dec)
{
    if ((int)dec.size() < n)
        dec.resize(n);
    alignas(32) int16_t m[64];
    for (int s = 0; s < 64; s++)
        m[s] = s ? -8000 : 0;
    const __m256i sa0 = _mm256_load_si256((const __m256i *)T.sa), sa1 = _mm256_load_si256((const __m256i *)(T.sa + 16));
    const __m256i sb0 = _mm256_load_si256((const __m256i *)T.sb), sb1 = _mm256_load_si256((const __m256i *)(T.sb + 16));
    __m256i v[4];
    for (int i = 0; i < 4; i++)
        v[i] = _mm256_load_si256((const __m256i *)(m + 16 * i));
    for (int t = 0; t < n; t++) {
        const __m256i a = _mm256_set1_epi16(soft[2 * t]), b = _mm256_set1_epi16(soft[2 * t + 1]);
        __m256i lo[2], hi[2], dl[2], dh[2];
        for (int h = 0; h < 2; h++) {                                  // both generators have the newest and the oldest bit:
            const __m256i bm = _mm256_add_epi16(_mm256_sign_epi16(a, h ? sa1 : sa0), _mm256_sign_epi16(b, h ? sb1 : sb0));
            const __m256i p = v[2 * h], q = v[2 * h + 1];              // the other three branches differ in sign only
            const __m256i even = _mm256_permute4x64_epi64(_mm256_packs_epi32(_mm256_srai_epi32(_mm256_slli_epi32(p, 16), 16),
                                                                            _mm256_srai_epi32(_mm256_slli_epi32(q, 16), 16)), 0xD8);
            const __m256i odd = _mm256_permute4x64_epi64(_mm256_packs_epi32(_mm256_srai_epi32(p, 16), _mm256_srai_epi32(q, 16)), 0xD8);
            const __m256i e0 = _mm256_add_epi16(even, bm), o0 = _mm256_sub_epi16(odd, bm);
            const __m256i e1 = _mm256_sub_epi16(even, bm), o1 = _mm256_add_epi16(odd, bm);
            lo[h] = _mm256_max_epi16(e0, o0);
            hi[h] = _mm256_max_epi16(e1, o1);
            dl[h] = _mm256_cmpgt_epi16(o0, e0);
            dh[h] = _mm256_cmpgt_epi16(o1, e1);
        }
        const uint32_t l = _mm256_movemask_epi8(_mm256_permute4x64_epi64(_mm256_packs_epi16(dl[0], dl[1]), 0xD8));
        const uint32_t u = _mm256_movemask_epi8(_mm256_permute4x64_epi64(_mm256_packs_epi16(dh[0], dh[1]), 0xD8));
        dec[t] = (uint64_t)u << 32 | l;
        v[0] = lo[0]; v[1] = lo[1]; v[2] = hi[0]; v[3] = hi[1];
        if ((t & 31) == 31) {
            const __m256i z = _mm256_set1_epi16((int16_t)_mm256_extract_epi16(v[0], 0));
            for (int i = 0; i < 4; i++)
                v[i] = _mm256_subs_epi16(v[i], z);
        }
    }
    for (int i = 0; i < 4; i++)
        _mm256_store_si256((__m256i *)(m + 16 * i), v[i]);
    int s = 0;
    for (int i = 1; i < 64; i++)
        if (m[i] > m[s])
            s = i;
    for (int t = n - 1; t >= 0; t--) {
        bits[t] = s >> 5;
        s = ((s << 1) & 63) | (int)(dec[t] >> s & 1);
    }
}

// The same with 8-bit costs, 64 states in two registers.  A branch costs |soft bit| for each bit it has the other way.
// Costs lie at most SOFT FAR apart, FAR the largest code distance from state 0 to a state on its shortest way
// (rt_spread), and rise by up to 2 SOFT a step: with the smallest taken off every second step they fit 8 bits.
// A step has to wait for the one before, so L stretches of a long frame go side by side; each starts WARM steps
// early, with all states alike, and looks TAIL steps past its end before it is traced back.
static const int SOFT = 21, FAR = 8, WARM = 64, TAIL = 128;
static_assert(SOFT * FAR + 2 * 2 * SOFT <= 255, "costs overflow");

// one step: in the two soft bits, u and v the costs of states 0 .. 31 and 32 .. 63 -> a bit a state, 1: from the odd predecessor
static inline uint64_t step(const int8_t *in, bool level, __m256i &u, __m256i &v)
{
    const __m256i ga = _mm256_load_si256((const __m256i *)T.ga), gb = _mm256_load_si256((const __m256i *)T.gb);
    const __m256i zero = _mm256_setzero_si256(), low = _mm256_set1_epi16(255);
    const __m256i a = _mm256_sign_epi8(_mm256_set1_epi8(in[0]), ga), b = _mm256_sign_epi8(_mm256_set1_epi8(in[1]), gb);
    const __m256i q = _mm256_add_epi8(_mm256_max_epi8(a, zero), _mm256_max_epi8(b, zero));      // of the branches with both bits inverted
    const __m256i p = _mm256_sub_epi8(q, _mm256_add_epi8(a, b));
    const __m256i even = _mm256_permute4x64_epi64(_mm256_packus_epi16(_mm256_and_si256(u, low), _mm256_and_si256(v, low)), 0xD8);
    const __m256i odd = _mm256_permute4x64_epi64(_mm256_packus_epi16(_mm256_srli_epi16(u, 8), _mm256_srli_epi16(v, 8)), 0xD8);
    const __m256i e0 = _mm256_adds_epu8(even, p), o0 = _mm256_adds_epu8(odd, q);
    const __m256i e1 = _mm256_adds_epu8(even, q), o1 = _mm256_adds_epu8(odd, p);
    u = _mm256_min_epu8(e0, o0);
    v = _mm256_min_epu8(e1, o1);
    const uint32_t lo = _mm256_movemask_epi8(_mm256_cmpeq_epi8(u, e0)), hi = _mm256_movemask_epi8(_mm256_cmpeq_epi8(v, e1));
    if (level) {                                                        // take the smallest off
        const __m256i w = _mm256_min_epu8(u, v);
        __m128i z = _mm_min_epu8(_mm256_castsi256_si128(w), _mm256_extracti128_si256(w, 1));
        z = _mm_minpos_epu16(_mm_min_epu8(z, _mm_srli_epi16(z, 8)));
        const __m256i m = _mm256_broadcastb_epi8(z);
        u = _mm256_sub_epi8(u, m);
        v = _mm256_sub_epi8(v, m);
    }
    return ~((uint64_t)hi << 32 | lo);
}

static inline void from_zero(__m256i &u, __m256i &v)                    // costs when the coder starts from state 0
{
    v = _mm256_set1_epi8((char)(SOFT * FAR));
    u = _mm256_insert_epi8(v, 0, 0);
}

static inline unsigned cheapest(__m256i u, __m256i v)
{
    alignas(32) uint8_t m[64];
    _mm256_store_si256((__m256i *)m, u);
    _mm256_store_si256((__m256i *)(m + 32), v);
    unsigned s = 0;
    for (int i = 1; i < 64; i++)
        if (m[i] < m[s])
            s = i;
    return s;
}

template <int L> static void viterbi_lanes(const int8_t *soft, int n, uint8_t *bits, std::vector<uint64_t> &dec)
{
    const int part = (n + L - 1) / L, len = L == 1 ? n : part + WARM + TAIL;
    if ((int)dec.size() < L * len)
        dec.resize(L * len);
    int from[L];
    __m256i u[L], v[L];
    for (int l = 0; l < L; l++) {
        const int f = l * part - WARM;
        from[l] = f < 0 ? 0 : f > n - len ? n - len : f;
        u[l] = v[l] = _mm256_setzero_si256();
    }
    from_zero(u[0], v[0]);
    uint64_t *keep = dec.data();
    for (int t = 0; t < len; t++)
        for (int l = 0; l < L; l++)
            keep[(size_t)t * L + l] = step(soft + 2 * (from[l] + t), t & 1, u[l], v[l]);
    unsigned s[L];
    for (int l = 0; l < L; l++)
        s[l] = cheapest(u[l], v[l]);
    int first[L];
    unsigned count[L];
    for (int l = 0; l < L; l++) {                                         // the steps of a stretch that are its own
        first[l] = l * part - from[l];
        count[l] = (l + 1) * part < n ? part : n - l * part;
    }
    for (int t = len - 1; t >= 0; t--)
        for (int l = 0; l < L; l++) {
            if ((unsigned)(t - first[l]) < count[l])
                bits[from[l] + t] = s[l] >> 5;
            s[l] = ((s[l] << 1) & 63) | (unsigned)(keep[(size_t)t * L + l] >> s[l] & 1);
        }
}

static void viterbi(const int8_t *soft, int n, uint8_t *bits, std::vector<uint64_t> &dec)
{
    if (n >= 8 * (WARM + TAIL))
        viterbi_lanes<4>(soft, n, bits, dec);
    else if (n >= 3 * (WARM + TAIL))
        viterbi_lanes<2>(soft, n, bits, dec);
    else
        viterbi_lanes<1>(soft, n, bits, dec);
}
static bool g_wide = false;                                             // decode with viterbi16 (for the comparison)

struct Estimate { float re[K], im[K], g[K]; };

static void equalise(const Lines &y, const Estimate &h, int pilot_index, float *re, float *im)
{
    float cr = 0, ci = 0;
    const float pol = T.polarity[pilot_index % 127];
    for (int p = 0; p < 4; p++) {                                       // the pilots' common phase
        const int k = T.pilot[p];
        const float v = PV[p] * pol;
        cr += v * (y.re[k] * h.re[k] + y.im[k] * h.im[k]);
        ci += v * (y.im[k] * h.re[k] - y.re[k] * h.im[k]);
    }
    const float a = 1.0f / sqrtf(cr * cr + ci * ci + 1e-30f);
    cr *= a;
    ci *= a;
    float zr[K], zi[K];
    for (int k = 0; k < K; k++) {
        const float r = y.re[k] * h.re[k] + y.im[k] * h.im[k], i = y.im[k] * h.re[k] - y.re[k] * h.im[k];
        zr[k] = (r * cr + i * ci) * h.g[k];
        zi[k] = (i * cr - r * ci) * h.g[k];
    }
    for (int c = 0; c < 48; c++) {
        re[c] = zr[T.data[c]];
        im[c] = zi[T.data[c]];
    }
}

// one axis of all 48 carriers, in units of half the constellation's spacing: soft bits by the piecewise-linear
// distances, bit t at o[48 t]; -> the squared distance to the nearest points
static float soft_axis(const float *__restrict v, const float *__restrict w, int bits, float top, float *__restrict o)
{
    float e = 0;
    if (bits == 1)
        for (int c = 0; c < 48; c++)
            o[c] = 4 * v[c] * w[c];
    else if (bits == 2)
        for (int c = 0; c < 48; c++) {
            const float a = fabsf(v[c]), s = (a > 2 ? 8 * (a - 1) : 4 * a) * w[c];
            o[c] = v[c] < 0 ? -s : s;
            o[48 + c] = 4 * (2 - a) * w[c];
        }
    else
        for (int c = 0; c < 48; c++) {
            const float a = fabsf(v[c]);
            const float s0 = a <= 2 ? 4 * a : 8 * (a - 1), s1 = a <= 6 ? 12 * (a - 2) : 16 * (a - 3), s = (a <= 4 ? s0 : s1) * w[c];
            const float m0 = 8 * (3 - a), m1 = a <= 6 ? 4 * (4 - a) : 8 * (5 - a);
            o[c] = v[c] < 0 ? -s : s;
            o[48 + c] = (a <= 2 ? m0 : m1) * w[c];
            o[96 + c] = 4 * (a <= 4 ? a - 2 : 6 - a) * w[c];
        }
    for (int c = 0; c < 48; c++) {
        float z = 2 * floorf(v[c] * 0.5f) + 1;
        z = z > top ? top : z;
        z = z < -top ? -top : z;
        e += (v[c] - z) * (v[c] - z);
    }
    return e;
}

// soft bits -> whole numbers up to `lim`, back in the coder's order with zeros where nothing was sent
static void collect(const float *__restrict b, const Rate &r, float lim, int8_t *__restrict o)
{
    alignas(32) int8_t q[288 + 32];
    for (int k = 0; k < r.ncbps; k++) {
        float v = b[k];
        v = v > lim ? lim : v;
        v = v < -lim ? -lim : v;
        q[k] = (int8_t)(int)(v + (v < 0 ? -0.5f : 0.5f));
    }
    q[288] = 0;
    const uint16_t *at = T.place[&r - RATES];
    for (int j = 0; j < 2 * r.ndbps; j++)
        o[j] = q[at[j]];
}

typedef std::chrono::steady_clock Clock;
static double since(Clock::time_point t) { return std::chrono::duration<double>(Clock::now() - t).count(); }

struct Work { double t_dec = 0; std::vector<uint8_t> tx, bits; std::vector<int8_t> soft; std::vector<uint64_t> dec; std::vector<Lines> x, y; };

// what a receiver does with each symbol, up to soft bits
struct Receiver {
    Estimate h;
    float weight[48], mean, lim, err;
    const Rate *r;
    int octets, symbols;

    // two long training symbols and SIGNAL -> is it a frame?
    bool open(const Lines *y, Work &w)
    {
        for (int k = 0; k < K; k++) {
            const float s = T.ltf[k] * 0.5f;                            // the lines' scale is in it: an equalised point is the constellation's
            h.re[k] = (y[0].re[k] + y[1].re[k]) * s;
            h.im[k] = (y[0].im[k] + y[1].im[k]) * s;
            const float p = h.re[k] * h.re[k] + h.im[k] * h.im[k];
            h.g[k] = p > 0 ? 1.0f / p : 0.0f;
        }
        float re[48], im[48];
        equalise(y[2], h, 0, re, im);
        int8_t s0[48];
        alignas(32) float b[288];
        uint8_t sig[24];
        lim = g_wide ? 127 : SOFT;
        err = mean = 0;
        for (int c = 0; c < 48; c++) {
            weight[c] = 1.0f / fmaxf(h.g[T.data[c]], 1e-30f);
            mean += weight[c] / 48;
        }
        for (int c = 0; c < 48; c++)
            b[c] = re[c] * weight[c] / mean * lim * 0.5f;
        collect(b, RATES[0], lim, s0);
        (g_wide ? viterbi16 : viterbi)(s0, 24, sig, w.dec);
        r = nullptr;
        for (const Rate &q : RATES)
            if (q.bits[0] == sig[0] && q.bits[1] == sig[1] && q.bits[2] == sig[2] && q.bits[3] == sig[3])
                r = &q;
        octets = 0;
        int parity = sig[4] << 1;
        for (int i = 0; i < 12; i++)
            octets |= sig[5 + i] << i;
        for (int i = 0; i < 18; i++)
            parity ^= sig[i];
        for (int i = 18; i < 24; i++)
            parity |= sig[i] << 1;
        if (!r || parity || !octets)
            return false;
        symbols = symbols_of(*r, octets);
        for (int c = 0; c < 48; c++)                                    // the carrier's power against the mean (the noise is the same on all)
            weight[c] *= lim * (g_wide ? 0.1f : 0.15f) / mean;          // the best of 0.05 .. 0.3 by frames lost
        return true;
    }

    // data symbol s -> 2 ndbps soft bits
    void soft(const Lines &y, int s, int8_t *o)
    {
        const int bp = r->nbpsc, half = bp > 1 ? bp / 2 : 1;
        const float km = T.kmod[bp], unit = 1.0f / km, top = (float)((1 << half) - 1);
        float re[48], im[48], u[48], v[48];
        alignas(32) float b[288];
        equalise(y, h, s + 1, re, im);
        for (int c = 0; c < 48; c++) {
            u[c] = re[c] * unit;
            v[c] = im[c] * unit;
        }
        err += soft_axis(u, weight, half, top, b) * km * km;
        if (bp > 1)
            err += soft_axis(v, weight, half, top, b + 48 * half) * km * km;
        else
            for (int c = 0; c < 48; c++)
                err += v[c] * v[c];
        collect(b, *r, lim, o);
    }
};

// where in its sequence the scrambler was, from the seven zeros SERVICE starts with; -1: nowhere
static int scrambler_at(const uint8_t *d)
{
    for (int s = 0; s < 127; s++) {
        int e = 0;
        for (int i = 0; i < 7; i++)
            e |= T.run[s + i] ^ d[i];
        if (!e)
            return s;
    }
    return -1;
}

static inline uint8_t octet_of(const uint8_t *d, int s)                 // eight decoded bits, the scrambler at s
{
    uint64_t v, m;
    memcpy(&v, d, 8);
    memcpy(&m, T.run + s, 8);
    return _pext_u64(v ^ m, 0x0101010101010101ULL);
}

// a whole frame -> octets of the PSDU, 0 if SIGNAL is not valid.  evm: error over reference power of the data points.
static int receive(const Lines *y, int count, uint8_t *psdu, float *evm, Work &w)
{
    Receiver q;
    if (!q.open(y, w) || q.symbols + 3 > count)
        return 0;
    const int nd = q.r->ndbps, n = q.symbols * nd;
    w.soft.resize(2 * n + 8);
    w.bits.resize(n);
    for (int s = 0; s < q.symbols; s++)
        q.soft(y[3 + s], s, w.soft.data() + 2 * nd * s);
    *evm = q.err / (48 * q.symbols);
    const auto t0 = Clock::now();
    (g_wide ? viterbi16 : viterbi)(w.soft.data(), n, w.bits.data(), w.dec);
    w.t_dec += since(t0);
    int s = scrambler_at(w.bits.data());
    if (s < 0)
        return 0;
    s = (s + 16) % 127;
    for (int i = 0; i < q.octets; i++, s = (s + 8) % 127)
        psdu[i] = octet_of(w.bits.data() + 16 + 8 * i, s);
    return q.octets;
}

// The frame check sequence, a few octets at a time.
static struct Crc {
    uint32_t t[256];
    Crc()
    {
        for (uint32_t i = 0; i < 256; i++) {
            uint32_t c = i;
            for (int k = 0; k < 8; k++)
                c = c >> 1 ^ (c & 1 ? 0xEDB88320u : 0);
            t[i] = c;
        }
    }
    uint32_t run(uint32_t c, const uint8_t *p, int n) const
    {
        while (n-- > 0)
            c = c >> 8 ^ t[(c ^ *p++) & 255];
        return c;
    }
} FCS;
static const uint32_t FCS_GOOD = 0xDEBB20E3u;                             // left when the FCS itself has gone through

// The live receiver: a symbol at a time, all that can be done with it done at once, so that after a frame's last
// symbol only that symbol is left.  Bits are settled CHUNK or more at a time, TAIL steps behind the newest.
struct Live {
    static const int CHUNK = 192, MOST = 4095 * 8 + 22 + 216;
    Receiver q;
    Work w;
    __m256i u, v;
    Lines head[3];
    int seen, steps, settled, octets, scr;                              // symbols, decoder steps, bits out, octets out, scrambler
    uint32_t crc;
    std::vector<uint64_t> keep;
    std::vector<uint8_t> bits;
    uint8_t psdu[4096];
    Live() : keep(MOST), bits(MOST + 8) { reset(); }
    void reset() { seen = 0; }

    void settle(int upto)
    {
        unsigned s = cheapest(u, v);
        int t = steps - 1;
        for (; t >= upto; t--)
            s = ((s << 1) & 63) | (unsigned)(keep[t] >> s & 1);
        for (; t >= settled; t--) {
            bits[t] = s >> 5;
            s = ((s << 1) & 63) | (unsigned)(keep[t] >> s & 1);
        }
        if (!settled)
            scr = scrambler_at(bits.data());
        settled = upto;
        if (scr < 0)
            return;
        const int from = octets;
        for (; octets < q.octets && 24 + 8 * octets <= settled; octets++)
            psdu[octets] = octet_of(bits.data() + 16 + 8 * octets, (scr + 16 + 8 * octets) % 127);
        crc = FCS.run(crc, psdu + from, octets - from);
    }

    // -> 0: more to come, 1: a frame with a good FCS is in psdu[0 .. octets), -1: a frame is lost
    int push(const Lines &y)
    {
        if (seen < 3) {
            head[seen++] = y;
            if (seen < 3)
                return 0;
            if (!q.open(head, w))
                return -1;
            from_zero(u, v);
            steps = settled = octets = 0;
            scr = -1;
            crc = ~0u;
            return 0;
        }
        const int nd = q.r->ndbps, s = seen++ - 3;
        int8_t soft[432];
        q.soft(y, s, soft);
        __m256i a = u, b = v;
        uint64_t *k = keep.data() + steps;
        for (int t = 0; t < nd; t++)                                    // ndbps is even
            k[t] = step(soft + 2 * t, t & 1, a, b);
        u = a;
        v = b;
        steps += nd;
        if (s + 1 == q.symbols) {
            settle(steps);
            return scr >= 0 && crc == FCS_GOOD ? 1 : -1;
        }
        if (steps - TAIL - settled >= CHUNK)
            settle(steps - TAIL);
        return 0;
    }
};

// ---------------------------------------------------------------------------------------------- noise
// eight xoshiro128+ generators side by side and Box-Muller, vectorised by the compiler
struct alignas(32) Noise {
    uint32_t s[4][8];
    explicit Noise(uint64_t seed)
    {
        for (auto &row : s)
            for (uint32_t &v : row) {
                seed += 0x9e3779b97f4a7c15ULL;
                uint64_t z = (seed ^ (seed >> 30)) * 0xbf58476d1ce4e5b9ULL;
                z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
                v = (uint32_t)(z >> 32) | 1;
            }
    }
    inline void next(uint32_t *o)
    {
        for (int i = 0; i < 8; i++) {
            o[i] = s[0][i] + s[3][i];
            const uint32_t t = s[1][i] << 9;
            s[2][i] ^= s[0][i];
            s[3][i] ^= s[1][i];
            s[1][i] ^= s[2][i];
            s[0][i] ^= s[3][i];
            s[2][i] ^= t;
            s[3][i] = s[3][i] << 11 | s[3][i] >> 21;
        }
    }
    // n (a multiple of 8) complex values of mean power 1
    inline void fill(float *__restrict re, float *__restrict im, int n)
    {
        alignas(32) uint32_t a[128], b[128];
        for (int i = 0; i < n; i += 8) {
            next(a + i);
            next(b + i);
        }
        #pragma GCC ivdep
        for (int i = 0; i < n; i++) {
            const float u = ((int32_t)(a[i] >> 8) + 0.5f) * 5.9604644775390625e-8f, v = (int32_t)(b[i] >> 8) * 3.7450704e-7f;
            const float m = sqrtf(-logf(u));
            re[i] = m * cosf(v);
            im[i] = m * sinf(v);
        }
    }
};

// ---------------------------------------------------------------------------------------------- the RF
struct Channel {
    Lines h;                                                            // spectral: the gain of each line, chips' filters and all
    int taps;                                                           // sampled: the same path as a tapped delay line
    float tr[CP], ti[CP];
    float noise, floor;                                                 // rms on a line, sqrt(W); EVM floor of the two radios, power ratio
};

static void spectral(const Lines *__restrict x, int n, const Channel &c, Noise &rng, Lines *__restrict y)
{
    for (int s = 0; s < n; s++) {
        alignas(32) float nr[K], ni[K];
        rng.fill(nr, ni, K);
        const float *hr = c.h.re, *hi = c.h.im;
        float p = 0;
        for (int k = 0; k < K; k++) {
            const float r = x[s].re[k] * hr[k] - x[s].im[k] * hi[k], i = x[s].re[k] * hi[k] + x[s].im[k] * hr[k];
            p += r * r + i * i;
            y[s].re[k] = r;
            y[s].im[k] = i;
        }
        const float g = sqrtf(c.noise * c.noise + c.floor * p * (1.0f / 52));
        for (int k = 0; k < K; k++) {
            y[s].re[k] += g * nr[k];
            y[s].im[k] += g * ni[k];
        }
    }
}

struct Plans {
    fftwf_plan inv, fwd;
    Plans()
    {
        alignas(32) fftwf_complex a[K], b[K];
        inv = fftwf_plan_dft_1d(K, a, b, FFTW_BACKWARD, FFTW_MEASURE);
        fwd = fftwf_plan_dft_1d(K, a, b, FFTW_FORWARD, FFTW_MEASURE);
    }
};

static void sampled(const Lines *x, int n, const Channel &c, Noise &rng, Lines *y, const Plans &pl)
{
    const int N = K + CP;
    alignas(32) float pr[CP + N + 8] = {0}, pi[CP + N + 8] = {0};          // the last CP samples of the symbol before, then this one
    for (int s = 0; s < n; s++) {
        alignas(32) fftwf_complex a[K], b[K];
        for (int k = 0; k < K; k++) {
            a[k][0] = x[s].re[k];
            a[k][1] = x[s].im[k];
        }
        fftwf_execute_dft(pl.inv, a, b);
        for (int q = 0; q < K; q++) {
            pr[2 * CP + q] = b[q][0];
            pi[2 * CP + q] = b[q][1];
        }
        for (int q = 0; q < CP; q++) {
            pr[CP + q] = pr[CP + K + q];
            pi[CP + q] = pi[CP + K + q];
        }
        alignas(32) float r[N], i[N], nr[N], ni[N];
        memset(r, 0, sizeof r);
        memset(i, 0, sizeof i);
        for (int t = 0; t < c.taps; t++) {
            const float gr = c.tr[t], gi = c.ti[t];
            const float *ur = pr + CP - t, *ui = pi + CP - t;
            for (int q = 0; q < N; q++) {
                r[q] += gr * ur[q] - gi * ui[q];
                i[q] += gr * ui[q] + gi * ur[q];
            }
        }
        float p = 0;
        for (int q = 0; q < N; q++)
            p += r[q] * r[q] + i[q] * i[q];
        rng.fill(nr, ni, N);
        const float g = sqrtf(K * (c.noise * c.noise + c.floor * p * (1.0f / 52 / N)));
        for (int q = 0; q < K; q++) {
            a[q][0] = r[CP + q] + g * nr[CP + q];
            a[q][1] = i[CP + q] + g * ni[CP + q];
        }
        fftwf_execute_dft(pl.fwd, a, b);
        for (int k = 0; k < K; k++) {
            y[s].re[k] = b[k][0] * (1.0f / K);
            y[s].im[k] = b[k][1] * (1.0f / K);
        }
        memcpy(pr, pr + N, CP * sizeof *pr);
        memcpy(pi, pi + N, CP * sizeof *pi);
    }
}

// A path of `taps` equal-spaced echoes (a sample apart, 3 dB a tap down) of total gain `loss_db`, and noise.
static Channel make_channel(uint64_t seed, int taps, double gain, double noise, double floor)
{
    Channel c;
    Noise g(seed);
    alignas(32) float a[CP], b[CP];
    g.fill(a, b, CP);
    c.taps = taps;
    double p = 0;
    for (int t = 0; t < taps; t++) {
        const double w = pow(10, -0.15 * t);
        c.tr[t] = a[t] * w;
        c.ti[t] = b[t] * w;
        p += c.tr[t] * (double)c.tr[t] + c.ti[t] * (double)c.ti[t];
    }
    for (int t = 0; t < taps; t++) {
        c.tr[t] *= sqrt(gain / p);
        c.ti[t] *= sqrt(gain / p);
    }
    for (int k = 0; k < K; k++) {
        double r = 0, i = 0;
        for (int t = 0; t < taps; t++) {
            const double w = -2 * M_PI * k * t / K;
            r += c.tr[t] * cos(w) - c.ti[t] * sin(w);
            i += c.tr[t] * sin(w) + c.ti[t] * cos(w);
        }
        c.h.re[k] = r;
        c.h.im[k] = i;
    }
    c.noise = noise;
    c.floor = floor;
    return c;
}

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
