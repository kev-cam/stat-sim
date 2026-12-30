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
#include <cublas_v2.h>
#include <cuda_runtime.h>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>

static const int K = 64;

struct Arena {
    int n, smax;
    cuFloatComplex *h, *x, *y;           // [K][n][n] (listener fastest), [K][smax][n], [K][smax][n]
    float *sigma, *power, *err, *ref;
    uint64_t *turn;
    int *wanted;
    cublasHandle_t blas;
    bool have_h;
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
    const int j = blockIdx.x * blockDim.x + threadIdx.x, s = blockIdx.y;
    if (j >= n)
        return;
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
    const int i = blockIdx.x * blockDim.x + threadIdx.x, s = blockIdx.y;
    if (i >= n)
        return;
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

// ---------------------------------------------------------------------------------------------- interface
extern "C" {

const char *ws_error() { return message; }

void ws_close(Arena *a)
{
    if (!a)
        return;
    void *all[] = {a->h, a->x, a->y, a->sigma, a->power, a->err, a->ref, a->turn, a->wanted};
    for (void *p : all)
        cudaFree(p);
    if (a->blas)
        cublasDestroy(a->blas);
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
    if (n < 1 || max_symbols < 1 || max_symbols > 65535) {         // a kernel grid's y extent
        snprintf(message, sizeof message, "needs 1 or more stations and 1 to 65535 symbols a window");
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
    const dim3 grid((a->n + B - 1) / B, ns);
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
    const cuFloatComplex one = make_cuFloatComplex(1, 0), zero = make_cuFloatComplex(0, 0);
    const cublasStatus_t st = cublasCgemmStridedBatched(a->blas, CUBLAS_OP_N, CUBLAS_OP_N, a->n, ns, a->n, &one,
                                                        a->h, a->n, (long long)n * n, a->x, a->n, (long long)n * ns,
                                                        &zero, a->y, a->n, (long long)n * ns, K);
    if (st != CUBLAS_STATUS_SUCCESS) {
        snprintf(message, sizeof message, "cgemm: %s", cublasGetStatusString(st));
        return -1;
    }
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

}
