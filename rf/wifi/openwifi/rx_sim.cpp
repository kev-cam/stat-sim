// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// SPDX-FileCopyrightText: 2026 D. Kevin Cameron
// Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
//
// rx_sim FILE [PHASE]: openwifi's receiver on a file of samples (int16 I, Q; 20 MS/s), a 100 MHz clock, registers set as its Linux
// driver sets them (PHASE: another largest phase offset than its 11).  A line for a frame:  frame <rate code> <octets> <fcs ok> <header at> <end at> <octets in hex>
// with times in samples from the file's start.  Then: end <samples>
#include "Vopenofdm_rx.h"
#include "verilated.h"
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <vector>

double sc_time_stamp() { return 0; }

static Vopenofdm_rx *d;
static uint64_t clocks;

static void tick()
{
    d->s00_axi_aclk = 0;
    d->eval();
    d->s00_axi_aclk = 1;
    d->eval();
    clocks++;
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
            fprintf(stderr, "rx_sim: Fatal: register %d takes no write\n", reg);
            exit(1);
        }
    } while (!d->s00_axi_bvalid);
    d->s00_axi_awvalid = d->s00_axi_wvalid = 0;
    tick();
}

int main(int argc, char **argv)
{
    FILE *f = argc > 1 ? fopen(argv[1], "rb") : nullptr;
    if (!f) {
        fprintf(stderr, "rx_sim: Fatal: no file of samples\n");
        return 1;
    }
    std::vector<int16_t> iq;
    int16_t buf[4096];
    for (size_t n; (n = fread(buf, 2, 4096, f)) > 0;)
        iq.insert(iq.end(), buf, buf + n);
    fclose(f);

    d = new Vopenofdm_rx;
    d->Fc_in_MHz = 2437;
    d->rssi_half_db = 0;
    d->s00_axi_aresetn = 0;
    for (int i = 0; i < 50; i++)
        tick();
    d->s00_axi_aresetn = 1;
    // openofdm_rx.c, hw_init(), and hw_def.h
    reg_write(1, 1);                          // smoothing
    reg_write(2, 64 << 16 | 124);             // watchdog on DC; the RSSI a frame has to have
    reg_write(3, 100);                        // plateau
    reg_write(4, 1700u << 16 | 14 << 12 | 1); // longest and shortest frame, soft decoding
    reg_write(5, 48 << 4 | 4);                // small equalizer output; window shift
    reg_write(18, argc > 2 ? atoi(argv[2]) : 11); // largest phase offset
    reg_write(0, 0);
    for (int i = 0; i < 8; i++)
        reg_write(0, 0xffffffff);
    reg_write(0, 0);
    d->rssi_half_db = 200;

    const uint64_t zero = clocks;
    std::vector<uint8_t> octets;
    int rate = 0, len = 0;
    double header = 0;
    for (size_t i = 0; i + 1 < iq.size(); i += 2)
        for (int c = 0; c < 5; c++) {
            d->sample_in = (uint32_t)(uint16_t)iq[i] << 16 | (uint16_t)iq[i + 1];
            d->sample_in_strobe = c == 0;
            tick();
            const double now = (clocks - zero) / 5.0;
            if (d->pkt_header_valid_strobe && d->pkt_header_valid) {
                rate = d->pkt_rate;
                len = d->pkt_len;
                header = now;
                octets.clear();
            }
            if (d->byte_out_strobe)
                octets.push_back(d->byte_out);
            if (d->fcs_out_strobe) {
                printf("frame %02x %d %d %.1f %.1f ", rate, len, d->fcs_ok, header, now);
                for (uint8_t o : octets)
                    printf("%02x", o);
                printf("\n");
                octets.clear();
            }
        }
    printf("end %zu\n", iq.size() / 2);
    delete d;
    return 0;
}
