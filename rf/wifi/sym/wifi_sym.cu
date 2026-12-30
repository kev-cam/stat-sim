// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// SPDX-FileCopyrightText: 2026 D. Kevin Cameron
// Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
//
// wifi_sym.cu -- the symbol-aligned Wi-Fi arena on a GPU: Y = H X + noise, line by line.
//
// Every station's signal in a symbol period is 64 lines (complex amplitudes, sqrt(W), FFT order).
// Between the antennas everything is linear, so what a station receives on a line is the sum over the
// senders of one complex gain times the line sent.  The lines do not depend on each other: a window of
// symbols is one matrix product per line, H (listeners x senders) by X (senders x symbols).
//
// Gains and phases are worked out in double and kept in single; a station's carrier error is a 64-bit
// fraction of a turn per symbol, so its phase is exact however late the symbol.  The noise of a value
// depends only on (seed, listener, symbol, line): a run cut into windows gives the same numbers.
//
// The interface is C, for wifi_sym.py (ctypes).  Array shapes, slowest index first:
//   X [line][symbol][sender]   Y [line][symbol][listener]   power, err, ref [symbol][listener]
//
// With radios (ws_radios, ws_run_radios) a chip stands at each end: its transmitter makes the lines that
// go into the product from data-port lines, its receiver makes data-port lines of what comes out, by the
// event model of ../../ad9361/gpu/ad9361_kernels.h, here with the arena's sum taken out of the receiver.
#include "../../ad9361/gpu/ad9361_kernels.h"
#include <cublas_v2.h>
#include <cuda_runtime.h>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

static const int K = 64;

struct Arena {
    int n, smax;
    cuFloatComplex *h, *x, *y;           // [K][n][n] (listener fastest), [K][smax][n], [K][smax][n]
    float *sigma, *power, *err, *ref;
    uint64_t *turn;
    int *wanted;
    cublasHandle_t blas;
    bool have_h;
    // the radios, if there are any
    RadioTx *rt;
    RadioRx *rr;
    Pair *own;                           // a receiver's own offset and baseband filter
    AgcCfg *agc;
    AgcState *state;                     // on the device, or in host_state where the host does the scan
    AgcCfg *host_cfg;
    RadioRx *host_rr;
    AgcState *host_state;
    float *host_stats, *host_gains;
    bool host_agc;
    double *lo;                          // [n][2]: carrier error in line spacings, and in turns per symbol
    int terms;                           // of the series for the senders' errors
    float *pre, *stats, *gains;          // [n][smax][64][2], [n][smax][NSB][2], [n][smax][NSB]
};

static char message[256] = "";
static bool bad(cudaError_t e, const char *what)
{
    if (e == cudaSuccess)
        return false;
    snprintf(message, sizeof message, "%s: %s", what, cudaGetErrorString(e));
    return true;
}
#define TRY(call) do { if (bad(call, #call)) return -1; } while (0)

// ---------------------------------------------------------------------------------------- on the device
static __device__ __forceinline__ cuFloatComplex mul(cuFloatComplex a, cuFloatComplex b)
{
    return make_cuFloatComplex(a.x * b.x - a.y * b.y, a.x * b.y + a.y * b.x);
}

// a thread is one station in one symbol, packed: a block is full however few the stations
#define EVENT(station, symbol) \
    const int64_t event_ = (int64_t)blockIdx.x * blockDim.x + threadIdx.x; \
    if (event_ >= (int64_t)n * ns) \
        return; \
    const int station = (int)(event_ % n), symbol = (int)(event_ / n);

// the phasor of a 64-bit fraction of a turn: the top 32 bits, as a signed fraction, are 1.5e-9 rad each
static __device__ __forceinline__ cuFloatComplex phasor(uint64_t turn)
{
    float s, c;
    sincospif(2.0f * (float)(int32_t)(turn >> 32) * 2.3283064365386963e-10f, &s, &c);
    return make_cuFloatComplex(c, s);
}

// H of a pair and line: the sum of its paths, gain exp(-j 2 pi (k df) tau); the carrier's own phase over
// the path is in the gain already
static __global__ void k_channel(int n, double df, const int64_t *first, const cuDoubleComplex *gain,
                                 const double *tau, cuFloatComplex *h)
{
    const int64_t pair = blockIdx.x;
    const int k = threadIdx.x;
    const double f = (k < K / 2 ? k : k - K) * df;
    double re = 0.0, im = 0.0;
    for (int64_t p = first[pair]; p < first[pair + 1]; p++) {
        double s, c, t = f * tau[p];
        sincospi(-2.0 * (t - floor(t)), &s, &c);
        re += gain[p].x * c - gain[p].y * s;
        im += gain[p].x * s + gain[p].y * c;
    }
    const int64_t i = pair / n, j = pair % n;           // listener, sender
    h[(int64_t)k * n * n + j * n + i] = make_cuFloatComplex((float)re, (float)im);
}

static __global__ void k_turn(int n, int ns, uint64_t s0, const uint64_t *turn, cuFloatComplex *x)
{
    EVENT(j, s)
    const cuFloatComplex p = phasor(turn[j] * (s0 + s));
    for (int k = 0; k < K; k++) {
        cuFloatComplex *v = &x[((int64_t)k * ns + s) * n + j];
        *v = mul(*v, p);
    }
}

// Philox 4x32-10 (Salmon et al., SC 2011)
static __device__ __forceinline__ void philox(uint32_t c[4], uint32_t k0, uint32_t k1)
{
    for (int r = 0; r < 10; r++) {
        const uint64_t a = (uint64_t)0xD2511F53u * c[0], b = (uint64_t)0xCD9E8D57u * c[2];
        const uint32_t n0 = (uint32_t)(b >> 32) ^ c[1] ^ k0, n2 = (uint32_t)(a >> 32) ^ c[3] ^ k1;
        c[1] = (uint32_t)b;
        c[3] = (uint32_t)a;
        c[0] = n0;
        c[2] = n2;
        k0 += 0x9E3779B9u;
        k1 += 0xBB67AE85u;
    }
}

// Per listener and symbol: noise, the listener's own carrier error taken out, the power received, and
// against the sender it wants: the squared error of the equalised lines and the squared lines sent.
static __global__ void k_receive(int n, int ns, uint64_t s0, uint64_t seed, const uint64_t *turn, const float *sigma,
                                 const int *wanted, const cuFloatComplex *h, const cuFloatComplex *x,
                                 cuFloatComplex *y, float *power, float *err, float *ref)
{
    EVENT(i, s)
    const uint64_t at = s0 + s;
    const cuFloatComplex back = phasor(0 - turn[i] * at);
    const int w = wanted[i];
    float pw = 0.0f, e = 0.0f, r = 0.0f;
    for (int k = 0; k < K; k++) {
        cuFloatComplex *out = &y[((int64_t)k * ns + s) * n + i];
        cuFloatComplex v = *out;
        if (sigma[i] > 0.0f) {
            uint32_t c[4] = {(uint32_t)at, (uint32_t)(at >> 32), (uint32_t)i, (uint32_t)k};
            philox(c, (uint32_t)seed, (uint32_t)(seed >> 32));
            const float m = sigma[i] * sqrtf(-logf(((float)(c[0] >> 8) + 0.5f) * 5.9604644775390625e-8f));
            float sn, cs;
            sincospif(2.0f * (float)(int32_t)c[1] * 2.3283064365386963e-10f, &sn, &cs);
            v.x += m * cs;
            v.y += m * sn;
        }
        pw += v.x * v.x + v.y * v.y;
        if (w >= 0) {
            // the sent line carries the sender's turn already, so the equaliser's phase is the carrier's
            const cuFloatComplex want = x[((int64_t)k * ns + s) * n + w];
            const float p = want.x * want.x + want.y * want.y;
            if (p > 0.0f) {
                const cuFloatComplex g = h[(int64_t)k * n * n + (int64_t)w * n + i];
                const float g2 = g.x * g.x + g.y * g.y;
                const cuFloatComplex q = mul(v, make_cuFloatComplex(g.x / g2, -g.y / g2));
                e += (q.x - want.x) * (q.x - want.x) + (q.y - want.y) * (q.y - want.y);
                r += p;
            }
        }
        *out = mul(v, back);
    }
    power[(int64_t)s * n + i] = pw;
    err[(int64_t)s * n + i] = e;
    ref[(int64_t)s * n + i] = r;
}

// ---- radios
static __global__ void k_radio_tx(int n, int ns, uint64_t s0, uint64_t seed, const RadioTx *rt, cuFloatComplex *x)
{
    EVENT(j, s)
    float in[2 * K], out[2 * K];
    const int64_t step = (int64_t)ns * n, at = (int64_t)s * n + j;
    for (int k = 0; k < K; k++) {
        in[2 * k] = x[k * step + at].x;
        in[2 * k + 1] = x[k * step + at].y;
    }
    tx_symbol(rt + j, in, out, rng_key(seed, j, 0, s0 + s));
    for (int k = 0; k < K; k++)
        x[k * step + at] = make_cuFloatComplex(out[2 * k], out[2 * k + 1]);
}

// Carrier errors.  A sender's error is a phase ramp over the event, exp(j 2 pi e u), u = -1/2 .. 1/2, e in
// line spacings, and it has to come after the path and the receiver's filter: put on before them it makes
// a step where the event wraps round, which they would smear over it (a radio's guard interval keeps the step
// out of the transform window).  One ramp a pair would cost a transform a pair; but the ramp is the short
// series sum_m (j 2 pi e)^m / m! u^m, whose first factor belongs to the sender and whose second to the
// sample: one matrix product a term, put together at the listener.
static __global__ void k_radio_term(int n, int ns, uint64_t s0, int m, const double *lo, cuFloatComplex *x)
{
    EVENT(j, s)
    cuFloatComplex f;
    if (m == 0) {                                       // the phase in the middle of the event
        const double t = lo[2 * j + 1] * (double)(s0 + s) + 0.5 * lo[2 * j];
        float sn, cs;
        sincospif(2.0f * (float)(t - floor(t)), &sn, &cs);
        f = make_cuFloatComplex(cs, sn);
    }
    else                                                // from the term before
        f = make_cuFloatComplex(0.0f, (float)(6.283185307179586 * lo[2 * j] / m));
    for (int k = 0; k < K; k++) {
        cuFloatComplex *v = &x[((int64_t)k * ns + s) * n + j];
        *v = mul(*v, f);
    }
}

static __global__ void k_radio_gather(int n, int ns, int m, const Pair *own, const cuFloatComplex *y, float *acc, float *power)
{
    EVENT(i, s)
    float re[K], im[K], p = 0.0f;
    const int64_t step = (int64_t)ns * n, at = (int64_t)s * n + i;
    for (int k = 0; k < K; k++) {
        const cuFloatComplex v = y[k * step + at], w = mul(v, make_cuFloatComplex(own[i].c_re[k], own[i].c_im[k]));
        p += v.x * v.x + v.y * v.y;
        re[k] = w.x;
        im[k] = w.y;
    }
    if (m == 0)
        power[at] = p;
    fft64(re, im, +1);
    float *a = acc + ((int64_t)i * ns + s) * 2 * K;
    for (int q = 0; q < K; q++) {
        const float u = (q - K / 2) * (1.0f / K);
        float f = 1.0f;
        for (int t = 0; t < m; t++)
            f *= u;
        a[2 * q] = (m ? a[2 * q] : 0.0f) + f * re[q];
        a[2 * q + 1] = (m ? a[2 * q + 1] : 0.0f) + f * im[q];
    }
}

static __global__ void k_radio_front(int n, int ns, uint64_t s0, uint64_t seed, const RadioRx *rr, const Pair *own,
                                     float *pre, float *stats)
{
    EVENT(i, s)
    float re[K], im[K], in[2 * K], out[2 * K];
    const int64_t ev = (int64_t)i * ns + s;
    for (int q = 0; q < K; q++) {
        re[q] = pre[(ev * K + q) * 2];
        im[q] = pre[(ev * K + q) * 2 + 1];
    }
    fft64(re, im, -1);
    Pair own_lo;                                        // the filter is in already
    own_lo.on = own[i].on;
    own_lo.eps = own[i].eps;
    own_lo.dphi = own[i].dphi;
    for (int k = 0; k < K; k++) {
        in[2 * k] = re[k] * (1.0f / K);
        in[2 * k + 1] = im[k] * (1.0f / K);
        own_lo.c_re[k] = 1.0f;
        own_lo.c_im[k] = 0.0f;
    }
    rx_front(rr + i, &own_lo, 1, in, 0, out, stats + ev * 2 * NSB, rng_key(seed, i, 1, s0 + s), s0 + s);
    for (int m = 0; m < 2 * K; m++)
        pre[ev * 2 * K + m] = out[m];
}

static __global__ void k_radio_agc(int n, int ns, const AgcCfg *agc, const RadioRx *rr, AgcState *state,
                                   const float *stats, float *gains)
{
    const int i = blockIdx.x * blockDim.x + threadIdx.x;
    if (i < n)
        agc_scan(agc[i], rr[i], state[i], stats + (int64_t)i * ns * 2 * NSB, gains + (int64_t)i * ns * NSB, ns);
}

static __global__ void k_radio_back(int n, int ns, const RadioRx *rr, const float *pre, const float *gains, cuFloatComplex *y)
{
    EVENT(i, s)
    float out[2 * K];
    const int64_t step = (int64_t)ns * n, at = (int64_t)s * n + i, ev = (int64_t)i * ns + s;
    rx_back(rr + i, pre + ev * 2 * K, gains + ev * NSB, out);
    for (int k = 0; k < K; k++)
        y[k * step + at] = make_cuFloatComplex(out[2 * k], out[2 * k + 1]);
}

// ---------------------------------------------------------------------------------------------- interface
extern "C" {

const char *ws_error() { return message; }

void ws_close(Arena *a)
{
    if (!a)
        return;
    void *all[] = {a->h, a->x, a->y, a->sigma, a->power, a->err, a->ref, a->turn, a->wanted, a->rt, a->rr, a->own,
                   a->agc, a->state, a->lo, a->pre, a->stats, a->gains};
    for (void *p : all)
        cudaFree(p);
    if (a->blas)
        cublasDestroy(a->blas);
    cudaFreeHost(a->host_stats);
    cudaFreeHost(a->host_gains);
    delete[] a->host_cfg;
    delete[] a->host_rr;
    delete[] a->host_state;
    delete a;
}

static int alloc(Arena *a)
{
    const size_t n = a->n, s = a->smax;
    TRY(cudaMalloc(&a->h, K * n * n * sizeof *a->h));
    TRY(cudaMalloc(&a->x, K * n * s * sizeof *a->x));
    TRY(cudaMalloc(&a->y, K * n * s * sizeof *a->y));
    TRY(cudaMalloc(&a->sigma, n * sizeof *a->sigma));
    TRY(cudaMalloc(&a->turn, n * sizeof *a->turn));
    TRY(cudaMalloc(&a->wanted, n * sizeof *a->wanted));
    TRY(cudaMalloc(&a->power, n * s * sizeof *a->power));
    TRY(cudaMalloc(&a->err, n * s * sizeof *a->err));
    TRY(cudaMalloc(&a->ref, n * s * sizeof *a->ref));
    if (cublasCreate(&a->blas) != CUBLAS_STATUS_SUCCESS) {
        a->blas = nullptr;
        snprintf(message, sizeof message, "cublasCreate failed");
        return -1;
    }
    return 0;
}

Arena *ws_open(int n, int max_symbols)
{
    message[0] = 0;
    if (n < 1 || max_symbols < 1 || (int64_t)n * max_symbols > (1 << 30)) {
        snprintf(message, sizeof message, "needs 1 or more stations and symbols, and at most 2^30 of both together");
        return nullptr;
    }
    Arena *a = new Arena();
    memset(a, 0, sizeof *a);
    a->n = n;
    a->smax = max_symbols;
    if (alloc(a)) {
        ws_close(a);
        return nullptr;
    }
    return a;
}

// Paths: those of (listener i, sender j) are first[i n + j] .. first[i n + j + 1] - 1.
int ws_channel(Arena *a, double df, const int64_t *first, const double *gain, const double *tau)
{
    const int64_t pairs = (int64_t)a->n * a->n, np = first[pairs];
    int64_t *d_first = nullptr;
    cuDoubleComplex *d_gain = nullptr;
    double *d_tau = nullptr;
    a->have_h = false;
    bool f = bad(cudaMalloc(&d_first, (pairs + 1) * sizeof *d_first), "paths") ||
             bad(cudaMalloc(&d_gain, (np + 1) * sizeof *d_gain), "paths") ||
             bad(cudaMalloc(&d_tau, (np + 1) * sizeof *d_tau), "paths") ||
             bad(cudaMemcpy(d_first, first, (pairs + 1) * sizeof *d_first, cudaMemcpyHostToDevice), "paths") ||
             bad(cudaMemcpy(d_gain, gain, np * sizeof *d_gain, cudaMemcpyHostToDevice), "paths") ||
             bad(cudaMemcpy(d_tau, tau, np * sizeof *d_tau, cudaMemcpyHostToDevice), "paths");
    if (!f) {
        k_channel<<<pairs, K>>>(a->n, df, d_first, d_gain, d_tau, a->h);
        f = bad(cudaDeviceSynchronize(), "channel");
    }
    cudaFree(d_first);
    cudaFree(d_gain);
    cudaFree(d_tau);
    a->have_h = !f;
    return f ? -1 : 0;
}

static int product(Arena *a, int ns)
{
    const cuFloatComplex one = make_cuFloatComplex(1, 0), zero = make_cuFloatComplex(0, 0);
    const cublasStatus_t st = cublasCgemmStridedBatched(a->blas, CUBLAS_OP_N, CUBLAS_OP_N, a->n, ns, a->n, &one,
                                                        a->h, a->n, (long long)a->n * a->n, a->x, a->n, (long long)a->n * ns,
                                                        &zero, a->y, a->n, (long long)a->n * ns, K);
    if (st != CUBLAS_STATUS_SUCCESS) {
        snprintf(message, sizeof message, "cgemm: %s", cublasGetStatusString(st));
        return -1;
    }
    return 0;
}

// One window of ns symbols, the first of them number s0.  x may be null: the lines of the last window
// again, already on the device, turns included (for timing).  y may be null: only the sums come back.
// seconds[3]: to the device, computing, back.
int ws_run(Arena *a, int ns, uint64_t s0, const float *x, const uint64_t *turn, const float *sigma,
           const int32_t *wanted, uint64_t seed, float *y, float *power, float *err, float *ref, double *seconds)
{
    if (!a->have_h || ns < 1 || ns > a->smax) {
        snprintf(message, sizeof message, a->have_h ? "window longer than the arena was opened for" : "no channel yet");
        return -1;
    }
    typedef std::chrono::steady_clock clk;
    const size_t n = a->n, cells = (size_t)K * ns * n;
    const int B = 256;
    const unsigned grid = (unsigned)((n * ns + B - 1) / B);
    auto t0 = clk::now();
    if (x)
        TRY(cudaMemcpy(a->x, x, cells * sizeof *a->x, cudaMemcpyHostToDevice));
    TRY(cudaMemcpy(a->turn, turn, n * sizeof *turn, cudaMemcpyHostToDevice));
    TRY(cudaMemcpy(a->sigma, sigma, n * sizeof *sigma, cudaMemcpyHostToDevice));
    TRY(cudaMemcpy(a->wanted, wanted, n * sizeof *wanted, cudaMemcpyHostToDevice));
    TRY(cudaDeviceSynchronize());
    auto t1 = clk::now();
    if (x)
        k_turn<<<grid, B>>>(a->n, ns, s0, a->turn, a->x);
    if (product(a, ns))
        return -1;
    k_receive<<<grid, B>>>(a->n, ns, s0, seed, a->turn, a->sigma, a->wanted, a->h, a->x, a->y, a->power, a->err, a->ref);
    TRY(cudaDeviceSynchronize());
    auto t2 = clk::now();
    if (y)
        TRY(cudaMemcpy(y, a->y, cells * sizeof *a->y, cudaMemcpyDeviceToHost));
    TRY(cudaMemcpy(power, a->power, ns * n * sizeof *power, cudaMemcpyDeviceToHost));
    TRY(cudaMemcpy(err, a->err, ns * n * sizeof *err, cudaMemcpyDeviceToHost));
    TRY(cudaMemcpy(ref, a->ref, ns * n * sizeof *ref, cudaMemcpyDeviceToHost));
    auto t3 = clk::now();
    seconds[0] = std::chrono::duration<double>(t1 - t0).count();
    seconds[1] = std::chrono::duration<double>(t2 - t1).count();
    seconds[2] = std::chrono::duration<double>(t3 - t2).count();
    return 0;
}

// A chip at every station, in one control state each; the gain controls start over at maximum gain.
int ws_radios(Arena *a, const void *tx, const void *rx, const void *own, const void *agc, const double *lo,
              const int *sizes)
{
    const size_t n = a->n, ev = n * a->smax;
    if (sizes[0] != sizeof(RadioTx) || sizes[1] != sizeof(RadioRx) || sizes[2] != sizeof(Pair) || sizes[3] != sizeof(AgcCfg)) {
        snprintf(message, sizeof message, "the caller's records are not laid out as this library's");
        return -1;
    }
    if (!a->gains) {
        TRY(cudaMalloc(&a->rt, n * sizeof *a->rt));
        TRY(cudaMalloc(&a->rr, n * sizeof *a->rr));
        TRY(cudaMalloc(&a->own, n * sizeof *a->own));
        TRY(cudaMalloc(&a->agc, n * sizeof *a->agc));
        TRY(cudaMalloc(&a->state, n * sizeof *a->state));
        TRY(cudaMalloc(&a->lo, 2 * n * sizeof *a->lo));
        TRY(cudaMalloc(&a->pre, ev * 2 * K * sizeof *a->pre));
        TRY(cudaMalloc(&a->stats, ev * 2 * NSB * sizeof *a->stats));
        // the gain control is one long sequence a radio: a few of them are quicker on the host
        a->host_agc = n < 64;
        if (a->host_agc) {
            TRY(cudaMallocHost(&a->host_stats, ev * 2 * NSB * sizeof *a->host_stats));
            TRY(cudaMallocHost(&a->host_gains, ev * NSB * sizeof *a->host_gains));
            a->host_cfg = new AgcCfg[n];
            a->host_rr = new RadioRx[n];
            a->host_state = new AgcState[n];
        }
        TRY(cudaMalloc(&a->gains, ev * NSB * sizeof *a->gains));
    }
    TRY(cudaMemcpy(a->rt, tx, n * sizeof *a->rt, cudaMemcpyHostToDevice));
    TRY(cudaMemcpy(a->rr, rx, n * sizeof *a->rr, cudaMemcpyHostToDevice));
    TRY(cudaMemcpy(a->own, own, n * sizeof *a->own, cudaMemcpyHostToDevice));
    TRY(cudaMemcpy(a->agc, agc, n * sizeof *a->agc, cudaMemcpyHostToDevice));
    TRY(cudaMemcpy(a->lo, lo, 2 * n * sizeof *a->lo, cudaMemcpyHostToDevice));
    double most = 0.0, left = 1.0;                      // terms until what is left out is under -120 dB
    for (size_t j = 0; j < n; j++)
        if (static_cast<const RadioTx *>(tx)[j].on)
            most = fmax(most, fabs(lo[2 * j]) * 3.141592653589793);
    for (a->terms = 0; left > 1e-6; )
        left *= most / ++a->terms;
    std::vector<AgcState> st(n);
    for (size_t i = 0; i < n; i++) {
        const AgcCfg &c = static_cast<const AgcCfg *>(agc)[i];
        st[i] = {c.mode ? c.gmax_db : c.manual_db, 0, 0, 0};
    }
    TRY(cudaMemcpy(a->state, st.data(), n * sizeof *a->state, cudaMemcpyHostToDevice));
    if (a->host_agc) {
        memcpy(a->host_cfg, agc, n * sizeof *a->host_cfg);
        memcpy(a->host_rr, rx, n * sizeof *a->host_rr);
        memcpy(a->host_state, st.data(), n * sizeof *a->host_state);
    }
    return 0;
}

// One window with the radios in: bins are data-port lines (full scale 2^15), x's shape; sent (or null) gets
// the lines at the TX pins
// (each on its sender's own carrier), codes (or null) the data-port lines received (full scale 2^11), gains
// [listener][symbol][NSB] the gain in dB of each quarter of an event, power the watts at each RX pin.
int ws_run_radios(Arena *a, int ns, uint64_t s0, uint64_t seed, const float *bins, float *sent, float *codes,
                  float *gains, float *power, double *seconds)
{
    if (!a->have_h || !a->gains || ns < 1 || ns > a->smax) {
        snprintf(message, sizeof message, !a->have_h ? "no channel yet" : !a->gains ? "no radios yet"
                 : "window longer than the arena was opened for");
        return -1;
    }
    typedef std::chrono::steady_clock clk;
    const size_t n = a->n, cells = (size_t)K * ns * n;
    const int B = 128;
    const unsigned grid = (unsigned)((n * ns + B - 1) / B);
    auto t0 = clk::now();
    TRY(cudaMemcpy(a->x, bins, cells * sizeof *a->x, cudaMemcpyHostToDevice));
    TRY(cudaDeviceSynchronize());
    auto t1 = clk::now();
    k_radio_tx<<<grid, B>>>(a->n, ns, s0, seed, a->rt, a->x);
    if (sent)
        TRY(cudaMemcpy(sent, a->x, cells * sizeof *a->x, cudaMemcpyDeviceToHost));
    for (int m = 0; m < a->terms; m++) {
        k_radio_term<<<grid, B>>>(a->n, ns, s0, m, a->lo, a->x);
        if (product(a, ns))
            return -1;
        k_radio_gather<<<grid, B>>>(a->n, ns, m, a->own, a->y, a->pre, a->power);
    }
    k_radio_front<<<grid, B>>>(a->n, ns, s0, seed, a->rr, a->own, a->pre, a->stats);
    if (a->host_agc) {
        const size_t one_radio = (size_t)ns * NSB;
        TRY(cudaMemcpy(a->host_stats, a->stats, n * one_radio * 2 * sizeof(float), cudaMemcpyDeviceToHost));
        for (size_t i = 0; i < n; i++)
            agc_scan(a->host_cfg[i], a->host_rr[i], a->host_state[i], a->host_stats + i * one_radio * 2,
                     a->host_gains + i * one_radio, ns);
        TRY(cudaMemcpy(a->gains, a->host_gains, n * one_radio * sizeof(float), cudaMemcpyHostToDevice));
    }
    else
        k_radio_agc<<<(a->n + B - 1) / B, B>>>(a->n, ns, a->agc, a->rr, a->state, a->stats, a->gains);
    k_radio_back<<<grid, B>>>(a->n, ns, a->rr, a->pre, a->gains, a->y);
    TRY(cudaDeviceSynchronize());
    auto t2 = clk::now();
    if (codes)
        TRY(cudaMemcpy(codes, a->y, cells * sizeof *a->y, cudaMemcpyDeviceToHost));
    TRY(cudaMemcpy(gains, a->gains, n * ns * NSB * sizeof *gains, cudaMemcpyDeviceToHost));
    TRY(cudaMemcpy(power, a->power, n * ns * sizeof *power, cudaMemcpyDeviceToHost));
    auto t3 = clk::now();
    seconds[0] = std::chrono::duration<double>(t1 - t0).count();
    seconds[1] = std::chrono::duration<double>(t2 - t1).count();
    seconds[2] = std::chrono::duration<double>(t3 - t2).count();
    return 0;
}

}
