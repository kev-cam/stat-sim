// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// SPDX-FileCopyrightText: 2026 D. Kevin Cameron
// Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
//
// tx_sim FRAMES SAMPLES [LAG]: openwifi's transmitter; a 100 MHz clock, registers set as its Linux driver sets them.
// FRAMES, a line a frame: <samples to wait after the one before> <64-bit words in hex: SIGNAL, HT-SIG, the PSDU without its FCS>.
// SAMPLES gets what goes to the DAC (int16 I, Q; 20 MS/s), by way of what tx_intf has behind the transmitter: a gain of 250/128,
// 16 bits taken without a look at overflow, 512 samples of FIFO, a hold above 420, a sample out each 5 clocks, zeros if there is none.
// LAG: clocks from a sample's write to the count that makes the hold (Xilinx's FIFO; not known.  Default 1; negative: never a hold).
// A line for a frame:  frame <started at> <first sample at> <samples> <zeros amid them> <overflows> <fewest in the FIFO, from its 100th sample on>
// and  stuck <samples so far>  for one that does not end; nothing after it is sent.
#include "Vopenofdm_tx.h"
#include "verilated.h"
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <deque>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

double sc_time_stamp() { return 0; }

static Vopenofdm_tx *d;

static void tick()
{
    d->clk = d->s00_axi_aclk = 1;
    d->eval();
    d->clk = d->s00_axi_aclk = 0;
    d->eval();
}

static void reg_write(int reg, uint32_t v)
{
    d->s00_axi_awaddr = reg * 4;
    d->s00_axi_wdata = v;
    d->s00_axi_wstrb = 15;
    d->s00_axi_awvalid = d->s00_axi_wvalid = d->s00_axi_bready = 1;
    int n = 0;
    do {
        tick();
        if (++n > 100) {
            fprintf(stderr, "tx_sim: Fatal: register %d takes no write\n", reg);
            exit(1);
        }
    } while (!d->s00_axi_bvalid);
    d->s00_axi_awvalid = d->s00_axi_wvalid = 0;
    tick();
}

struct Sample {
    int16_t i, q;
};

int main(int argc, char **argv)
{
    if (argc != 3 && argc != 4) {
        fprintf(stderr, "usage: tx_sim FRAMES SAMPLES [LAG]\n");
        return 1;
    }
    std::ifstream in(argv[1]);
    FILE *out = fopen(argv[2], "wb");
    if (!in || !out) {
        fprintf(stderr, "tx_sim: Fatal: cannot open the files\n");
        return 1;
    }
    d = new Vopenofdm_tx;
    d->clk = d->s00_axi_aclk = 0;
    d->phy_tx_arestn = d->s00_axi_aresetn = 0;
    d->eval();
    for (int i = 0; i < 50; i++)
        tick();
    d->phy_tx_arestn = d->s00_axi_aresetn = 1;
    // openofdm_tx.c, hw_init()
    reg_write(0, 0);
    for (int i = 0; i < 32; i++)
        reg_write(0, 0xffffffff);
    reg_write(0, 0);
    reg_write(1, 0x7f); // where the pilots' scrambler starts
    reg_write(2, 0x7f); // where the data's does

    const int GAIN = 250, HOLD = 420, lag = argc > 3 ? atoi(argv[3]) : 1, DEPTH = lag < 0 ? 1 << 24 : 512;
    std::deque<long> counts;
    std::deque<Sample> fifo;
    uint64_t clocks = 0, sent = 0;
    std::vector<uint64_t> mem(1024, 0);
    Sample reg{};
    bool reg_valid = false;
    long pushed = 0, popped = 0, zeros = 0, overflow = 0, first = -1, least = DEPTH;
    bool busy = false;

    auto step = [&](bool start) {
        d->phy_tx_start = start;
        counts.push_back(fifo.size());
        while ((int)counts.size() > (lag < 1 ? 1 : lag))
            counts.pop_front();
        d->result_iq_hold = lag >= 0 && counts.front() > HOLD;
        d->eval();
        const bool take = d->result_iq_valid && !d->result_iq_hold;
        const long gi = (int16_t)d->result_i * GAIN >> 7, gq = (int16_t)d->result_q * GAIN >> 7;
        const uint64_t word = mem[d->bram_addr];
        const bool drain = clocks % 5 == 4;
        tick();
        d->bram_din = word; // a memory a clock late
        d->eval();
        if (drain) {
            Sample s{};
            if (!fifo.empty()) {
                s = fifo.front();
                fifo.pop_front();
                if (first < 0)
                    first = sent;
                popped++;
            } else if (busy && first >= 0) {
                zeros++;
            }
            if (busy && popped >= 100 && (long)fifo.size() < least)
                least = fifo.size();
            fwrite(&s, 2, 2, out);
            sent++;
        }
        if (reg_valid) {
            if ((int)fifo.size() >= DEPTH) {
                fprintf(stderr, "tx_sim: Fatal: the FIFO is full\n");
                exit(1);
            }
            fifo.push_back(reg);
            pushed++;
        }
        reg_valid = take;
        reg = {(int16_t)gi, (int16_t)gq};
        if (take)
            overflow += (gi != (int16_t)gi) + (gq != (int16_t)gq);
        clocks++;
    };

    std::string line;
    while (std::getline(in, line)) {
        std::istringstream f(line);
        long wait;
        if (!(f >> wait))
            continue;
        for (long i = 0; i < 5 * wait; i++)
            step(false);
        std::fill(mem.begin(), mem.end(), 0);
        size_t n = 0;
        for (std::string w; f >> w && n < mem.size();)
            mem[n++] = strtoull(w.c_str(), nullptr, 16);
        for (int i = 0; i < 3; i++)
            step(false);
        pushed = popped = zeros = overflow = 0;
        first = -1;
        least = DEPTH;
        busy = true;
        const double started = clocks / 5.0;
            step(true);
        while (!d->phy_tx_done) {
            step(false);
            if (zeros > 20000) {
                printf("stuck %ld\nend %llu\n", popped, (unsigned long long)sent);
                fclose(out);
                return 0;
            }
        }
        step(false);
        step(false);
        busy = false;
        while (!fifo.empty() || reg_valid)
            step(false);
        printf("frame %.1f %ld %ld %ld %ld %ld\n", started, first, popped, zeros, overflow, least);
    }
    for (int i = 0; i < 5 * 2000; i++)
        step(false);
    fclose(out);
    printf("end %llu\n", (unsigned long long)sent);
    delete d;
    return 0;
}
