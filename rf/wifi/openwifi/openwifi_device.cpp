// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// SPDX-FileCopyrightText: 2026 D. Kevin Cameron
// Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
//
// openwifi as a device: its five blocks (openwifi_top.py) between a radio's samples and a host's frames.  This file does what its
// Linux driver does (sdr.c, xpu.c, tx_intf.c, rx_intf.c, openofdm_*.c): the registers in the driver's order and with its values,
// frames in and out as the DMA engines carry them, what became of a frame sent, on the interrupt.  A register access takes the
// clocks the bus takes and the driver's own time is nothing but for 2 us to an interrupt: a real host is slower.  The C functions at the end are the interface.
//
// If there is a socket driver.sock in the directory, the driver is at its other end (openwifi_linux.py: the real one, in Linux) and
// this file does nothing of its own.  Then the simulation stands still while the driver decides.  Lines from it:
//   w <block> <reg> <value>   a register to write (hexadecimal; registers count from 0)
//   r <block> <reg>           one to read: v <us> <value> comes back, once the bus has it
//   t <hex>                   octets for the transmitter's DMA, after the registers written before
//   go <us>                   go on until that time, or until there is something to say
// and to it: timer <us>; irq <us> <line>, 1 a frame is received, 3 one is sent; rx <us> <hex>, what the receiver's DMA has brought
//
// Time: one call of step() is a sample at 20 MS/s, 50 ns: 5 clocks of 100 MHz for the blocks, 2 of 40 MHz for the converters.
#include "Vopenwifi_top.h"
#include "verilated.h"
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <dlfcn.h>
#include <functional>
#include <string>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <vector>

double sc_time_stamp() { return 0; }

enum Block { RX_INTF, OFDM_RX, XPU, OFDM_TX, TX_INTF };

const int HOST_LATENCY = 200; // clocks from the transmit interrupt to the first read of the status

struct Received {
    uint64_t tsf;
    int rssi_dbm, rate, ht, fcs_ok;
    double at;
    std::vector<uint8_t> octets; // the FCS's last octet is lost: its place has openwifi's verdict
};

struct Done {
    int id, acked, retries, slots, cw;
    double at;
};

struct Device {
    Vopenwifi_top d;
    uint64_t samples = 0, clocks = 0;
    int gain; // of the radio, dB, as the AD9361 tells it; the driver turns it into dBm with 153
    struct Op {
        int block, reg;
        uint32_t v;
        std::function<void(uint32_t)> got; // a read, if there is one
        bool fetch = false;                // a read, of whatever register
    };
    std::deque<Op> ops;
    int op_state = 0;
    struct Beat {
        uint64_t v;
        bool last;
    };
    std::deque<Beat> beats; // to tx_intf, once the registers before it are written
    std::vector<uint64_t> packet;
    int dma_done = 0, next_id = 0, irqs = 0, irq_wait = 0;
    bool reading = false;
    struct Driver *driver = nullptr;
    bool rx_line = false, tx_line = false;
    std::deque<Received> received;
    std::deque<Done> done;
    uint32_t info[4]{};

    void write(int block, int reg, uint32_t v) { ops.push_back({block, reg, v, nullptr}); }
    void read(int block, int reg, std::function<void(uint32_t)> f) { ops.push_back({block, reg, 0, f}); }
    void reset(int block)
    {
        for (int i = 0; i < 8; i++)
            write(block, 0, 0);
        for (int i = 0; i < 32; i++)
            write(block, 0, 0xffffffff);
        for (int i = 0; i < 8; i++)
            write(block, 0, 0);
    }

    Device(const uint8_t *mac, int mhz, int gain_db, struct Driver *who = nullptr) : gain(gain_db), driver(who)
    {
        d.clk = d.adc_clk = d.resetn = 0;
        d.adc_rst = 1;
        d.adc_valid = d.dac_ready = 1;
        d.spi0_csn = 1;
        d.rx_intf_m00_axis_tready = 1;
        d.tx_intf_s00_axis_tstrb = 0xff;
        d.gpio_status = 0x80 | gain; // and "the gain is settled"
        d.eval();
        for (int i = 0; i < 20; i++)
            step(0, 0, nullptr, nullptr);
        d.resetn = 1;
        d.adc_rst = 0;
        for (int i = 0; i < 20; i++)
            step(0, 0, nullptr, nullptr);
        if (!driver)
            start(mac, mhz);
        while (!ops.empty() || op_state)
            step(0, 0, nullptr, nullptr);
        samples = 0;
    }

    void blocks()
    {
        const uint32_t longest = 1700;
        // rx_intf.c
        write(RX_INTF, 12, 7000);
        reset(RX_INTF);
        write(RX_INTF, 2, 0x100);
        write(RX_INTF, 13, 30 * 10);
        write(RX_INTF, 4, 0);
        write(RX_INTF, 5, 0x10025);
        write(RX_INTF, 6, longest << 16);
        write(RX_INTF, 7, 0);
        write(RX_INTF, 8, 8);
        write(RX_INTF, 9, 8);
        write(RX_INTF, 10, 1 << 8);
        write(RX_INTF, 11, 4);
        write(RX_INTF, 0, 0x14);
        write(RX_INTF, 0, 0);
        // tx_intf.c
        reset(TX_INTF);
        write(TX_INTF, 11, 8192 - 210 * 2);
        write(TX_INTF, 5, 0);
        write(TX_INTF, 6, (16 * 10) << 16 | 16 * 10);
        write(TX_INTF, 9, 8);
        write(TX_INTF, 10, 0);
        write(TX_INTF, 12, 420);
        write(TX_INTF, 14, 0x4);
        write(TX_INTF, 14, 0x30004);
        write(TX_INTF, 13, 250);
        write(TX_INTF, 2, 1 << 3 | 2 << 4);
        write(TX_INTF, 0, 0x434);
        write(TX_INTF, 0, 0);
        write(TX_INTF, 16, 1);
        // openofdm_tx.c
        reset(OFDM_TX);
        write(OFDM_TX, 1, 0x7f);
        write(OFDM_TX, 2, 0x7f);
        // openofdm_rx.c
        write(OFDM_RX, 1, 1);
        write(OFDM_RX, 3, 100);
        write(OFDM_RX, 4, longest << 16 | 14 << 12 | 1);
        write(OFDM_RX, 5, 48 << 4 | 4);
        write(OFDM_RX, 18, 11);
        reset(OFDM_RX);
        // xpu.c
        reset(XPU);
        write(XPU, 26, 0xB << 16);
        write(XPU, 10, 16 << 24 | 0 << 16 | 26 << 8 | 9);
        for (uint32_t i = 0; i < 4; i++) {
            write(XPU, 20, i << 20 | 16);
            write(XPU, 21, i << 20 | 0);
            write(XPU, 22, i << 20 | 16);
        }
        write(XPU, 0, 1 << 7);
        write(XPU, 0, 0);
        write(XPU, 7, 0x80000000u | (75 << 1) << 16 | 39);
        write(XPU, 7, (75 << 1) << 16 | 39);
        write(XPU, 6, 1 << 26 | 75);
        write(XPU, 9, 0);
        const uint32_t wait = 16 + 25 + 7 - 3 + 8 - 2, top = 1u << 31 | ((51 + 2 + 2) * 10 + 15) << 16 | (10 + 3);
        write(XPU, 18, wait << 16 | wait);
        write(XPU, 16, top);
        write(XPU, 17, top);
        write(XPU, 5, longest << 16 | 2);
    }

    void start(const uint8_t *mac, int mhz)
    {
        // the driver sets each block up when that block's part of it is loaded, and all again when the interface goes up; the
        // second reset loads what was written after the first (the start of the pilots, dot11_tx.v)
        blocks();
        blocks();
        uint32_t lo = 0, hi = 0;
        memcpy(&lo, mac, 4);
        memcpy(&hi, mac + 4, 2);
        write(XPU, 30, lo);
        write(XPU, 31, hi);
        // sdr.c: the channel, short slots, the levels in half dB (153 is its correction at 2.4 GHz)
        const bool low = mhz < 3000;
        const int corr = low ? 153 : 145;
        write(XPU, 8, (corr - 62) * 2);
        write(OFDM_RX, 2, 64 << 16 | (corr - 95) * 2);
        write(XPU, 4, 1u << 24 | (low ? 1u : 2u) << 16 | mhz);
        // what mac80211 asks for without QoS: contention window 15 to 1023 on each queue; frames for us, for all, beacons
        write(XPU, 19, 0xa4a4a4a4);
        write(XPU, 27, (uint32_t)(~0x040) << 16 | 1 << 1 | 1 << 4 | 1 << 7 | 1 << 8 | 1 << 9 | 1 << 10 | 1 << 11);
        write(TX_INTF, 14, 0x4);
        write(RX_INTF, 2, 0);
        write(XPU, 2, 0);
        write(XPU, 3, 0x80000000u);
        write(XPU, 3, 0);
        write(XPU, 13, 0);
    }

    // octets: without the FCS.  rate in Mb/s.  tries: how often in all if no ACK comes.  queue: Linux's order, 0 voice,
    // 1 video, 2 best effort, 3 background
    int send(const uint8_t *octets, int n, int rate, int ack, int tries, int queue = 2)
    {
        static const int R[8] = {6, 9, 12, 18, 24, 36, 48, 54};
        int hw = -1;
        for (int i = 0; i < 8; i++)
            if (R[i] == rate)
                hw = 4 + i;
        if (hw < 0 || n < 10 || n > 4091)
            return -1;
        const int words = (n + 7) / 8, id = next_id;
        next_id = (next_id + 1) & 63;
        write(TX_INTF, 4, 0);
        write(TX_INTF, 8, queue << 26 | id << 20 | queue << 18 | (tries ? (tries - 1) & 15 : 0) << 14 | (ack ? 1 : 0) << 13 | words);
        std::vector<uint64_t> w(words, 0);
        memcpy(w.data(), octets, n);
        ops.push_back({TX_INTF, 17, (uint32_t)(hw << 16 | n), [this, w](uint32_t) {
                           for (size_t i = 0; i < w.size(); i++)
                               beats.push_back({w[i], i + 1 == w.size()});
                       }});
        return id;
    }

    void take_packet()
    {
        if (packet.size() < 3) {
            packet.clear();
            return;
        }
        const uint64_t h = packet[1];
        const int len = h >> 32 & 0xffff, r = h >> 48 & 0xffff;
        Received f;
        f.tsf = packet[0];
        f.rssi_dbm = (int)(h & 0x7ff) / 2 - 153;
        f.at = samples / 20.0;
        f.ht = r >> 4 & 1;
        static const int R[16] = {0, 0, 0, 0, 0, 0, 0, 0, 48, 24, 12, 6, 54, 36, 18, 9};
        f.rate = f.ht ? r & 7 : R[r & 15];
        const uint8_t *p = (const uint8_t *)&packet[2];
        const int have = (packet.size() - 2) * 8;
        f.octets.assign(p, p + (len < have ? len : have));
        f.fcs_ok = len > 0 && len <= have && (p[len - 1] & 0x80);
        packet.clear();
        received.push_back(f);
    }

    void ask() // the driver's interrupt handler: until there is no more
    {
        reading = true;
        for (int i = 0; i < 4; i++)
            read(TX_INTF, 22 + i, [this, i](uint32_t v) {
                info[i] = v;
                if (i < 3)
                    return;
                if (info[0] == 0xffffffff) {
                    reading = false;
                    if (irqs)
                        irqs = 0, ask();
                    return;
                }
                const uint32_t a = info[0];
                done.push_back({(int)(a >> 5 & 63), (int)(info[2] & 1), (int)(a & 15), (int)(a >> 19 & 511), (int)(a >> 28), samples / 20.0});
                ask();
            });
    }

    void clock()
    {
        // before the edge: what the blocks say now
        const bool bvalid = d.bvalid, arready = d.arready, rvalid = d.rvalid, tready = d.tx_intf_s00_axis_tready;
        const bool mvalid = d.rx_intf_m00_axis_tvalid, mlast = d.rx_intf_m00_axis_tlast, irq = d.tx_intf_0_tx_itrpt;
        const uint64_t mdata = d.rx_intf_m00_axis_tdata;
        const uint32_t rdata = d.rdata;
        const bool sending = d.tx_intf_s00_axis_tvalid;
        d.clk = 1;
        d.eval();
        clocks++;
        // after it: what the host does next
        if (op_state == 1 && bvalid) {
            d.awvalid = d.wvalid = 0;
            Op op = ops.front();
            ops.pop_front();
            op_state = 3;
            if (op.got)
                op.got(0);
        } else if (op_state == 2) {
            if (arready)
                d.arvalid = 0;
            if (rvalid) {
                Op op = ops.front();
                ops.pop_front();
                op_state = 3;
                d.arvalid = 0;
                op.got(rdata);
            }
        } else if (op_state == 3) {
            op_state = 0;
        }
        if (op_state == 0 && !ops.empty() && ops.front().block < 0) { // not a register: something to do in its turn
            Op op = ops.front();
            ops.pop_front();
            op.got(0);
        } else if (op_state == 0 && !ops.empty() && beats.empty() && !sending) {
            const Op &op = ops.front();
            d.block = op.block;
            if (op.fetch || (op.block == TX_INTF && op.reg >= 21)) {
                d.araddr = op.reg * 4;
                d.arvalid = d.rready = 1;
                op_state = 2;
            } else {
                d.awaddr = op.reg * 4;
                d.wdata = op.v;
                d.awvalid = d.wvalid = d.bready = 1;
                op_state = 1;
            }
        }
        if (sending && tready)
            beats.pop_front();
        d.tx_intf_s00_axis_tvalid = !beats.empty();
        if (!beats.empty()) {
            d.tx_intf_s00_axis_tdata = beats.front().v;
            d.tx_intf_s00_axis_tlast = beats.front().last;
        }
        if (mvalid) {
            packet.push_back(mdata);
            if (mlast) {
                if (driver)
                    driver_packet();
                else
                    take_packet();
                dma_done = 100;
            }
        }
        d.s2mm_introut = dma_done > 0 && dma_done < 10;
        dma_done -= dma_done > 0;
        if (driver) {
            driver_lines(d.openwifi_ip_rx_pkt_intr, irq);
            return;
        }
        if (irq) // the status is written some clocks after it; no host is that fast
            irq_wait = HOST_LATENCY;
        else if (irq_wait && !--irq_wait) {
            if (reading)
                irqs++;
            else
                ask();
        }
    }

    void driver_packet();
    void driver_lines(bool rx, bool tx);

    void step(int16_t i, int16_t q, int16_t *oi, int16_t *oq)
    {
        d.adc_data = (uint32_t)(uint16_t)q << 16 | (uint16_t)i;
        uint64_t dac = 0;
        for (int t = 0; t < 40; t++) { // of 1.25 ns; the converters' edges never with the others'
            if (t % 8 == 0) {
                clock();
            } else if (t % 8 == 4) {
                d.clk = 0;
                d.eval();
            } else if (t % 10 == 3) {
                d.adc_clk = !d.adc_clk;
                if (d.adc_clk)
                    dac |= d.tx_intf_0_dac_data;
                d.eval();
            }
        }
        const uint32_t x = (uint32_t)dac | (uint32_t)(dac >> 32); // either antenna
        if (oi) {
            *oi = (int16_t)x;
            *oq = (int16_t)(x >> 16);
        }
        samples++;
    }

    uint32_t probe() const
    {
        return d.xpu_0_tx_control_state | d.xpu_0_tx_bb_is_ongoing << 4 | d.xpu_0_tx_rf_is_ongoing << 5 | d.openofdm_rx_0_demod_is_ongoing << 6 |
               d.xpu_0_ch_idle_final << 7 | d.xpu_0_backoff_done << 8 | d.xpu_0_mute_adc_out_to_bb << 9 | (d.xpu_0_rssi_half_db & 0x7ff) << 16;
    }
};

// The driver at the other end of driver.sock
struct Driver {
    FILE *in, *out;
    double until = 0; // us
    bool asked = false, answered = false, gone = false;
    uint32_t answer = 0;
    struct Event {
        uint64_t clock; // not before this one
        std::string what;
    };
    std::deque<Event> events;

    static Driver *open()
    {
        sockaddr_un a{};
        a.sun_family = AF_UNIX;
        strcpy(a.sun_path, "driver.sock");
        const int fd = socket(AF_UNIX, SOCK_STREAM, 0);
        if (fd < 0 || access(a.sun_path, F_OK) || connect(fd, (sockaddr *)&a, sizeof a)) {
            if (fd >= 0)
                close(fd);
            return nullptr;
        }
        Driver *d = new Driver;
        d->in = fdopen(fd, "r");
        d->out = fdopen(dup(fd), "w");
        fputs("hello\n", d->out);
        fflush(d->out);
        return d;
    }

    void say(const std::string &l)
    {
        fprintf(out, "%s\n", l.c_str());
        fflush(out);
    }

    // between two samples: tells what there is to tell, takes what is to be done
    void talk(Device &d)
    {
        const double now = d.samples / 20.0;
        char b[80];
        if (gone)
            return;
        if (asked) {
            if (!answered)
                return;
            snprintf(b, sizeof b, "v %.3f %x", now, answer);
            asked = answered = false;
            say(b);
        } else if (!events.empty() && events.front().clock <= d.clocks) {
            snprintf(b, sizeof b, " %.3f ", now);
            std::string e = events.front().what;
            events.pop_front();
            say(e.insert(e.find(' '), std::string(b, strlen(b) - 1)));
        } else if (now >= until) {
            snprintf(b, sizeof b, "timer %.3f", now);
            say(b);
        } else {
            return;
        }
        static char l[1 << 17];
        while (fgets(l, sizeof l, in)) {
            unsigned block, reg, v;
            if (sscanf(l, "w %x %x %x", &block, &reg, &v) == 3 && block < 5) {
                d.write(block, reg, v);
            } else if (sscanf(l, "r %x %x", &block, &reg) == 2 && block < 5) {
                asked = true;
                d.ops.push_back({(int)block, (int)reg, 0, [this](uint32_t x) { answer = x, answered = true; }, true});
                return;
            } else if (l[0] == 't') {
                std::vector<uint8_t> o;
                for (const char *p = l + 2; sscanf(p, "%2x", &v) == 1; p += 2)
                    o.push_back(v);
                std::vector<uint64_t> w((o.size() + 7) / 8, 0);
                memcpy(w.data(), o.data(), o.size());
                d.ops.push_back({-1, 0, 0, [&d, w](uint32_t) {
                                     for (size_t i = 0; i < w.size(); i++)
                                         d.beats.push_back({w[i], i + 1 == w.size()});
                                 }});
            } else if (sscanf(l, "go %lf", &until) == 1) {
                return;
            } else {
                break; // "stop"
            }
        }
        gone = true;
    }
};

// the DMA has all of a packet: it is in the host's memory before the interrupt
void Device::driver_packet()
{
    std::string s = "rx ";
    char b[3];
    for (uint64_t w : packet)
        for (int i = 0; i < 8; i++) {
            snprintf(b, sizeof b, "%02x", (unsigned)(w >> 8 * i & 255));
            s += b;
        }
    packet.clear();
    driver->events.push_back({clocks, s});
}

void Device::driver_lines(bool rx, bool tx)
{
    if (rx && !rx_line)
        driver->events.push_back({clocks + HOST_LATENCY, "irq 1"});
    if (tx && !tx_line)
        driver->events.push_back({clocks + HOST_LATENCY, "irq 3"});
    rx_line = rx;
    tx_line = tx;
}

extern "C" {
Device *openwifi_new(const uint8_t *mac, int mhz, int gain_db) { return new Device(mac, mhz, gain_db); }
void openwifi_delete(Device *d) { delete d; }
void openwifi_set_bssid(Device *d, const uint8_t *b)
{
    uint32_t lo = 0, hi = 0;
    memcpy(&lo, b, 4);
    memcpy(&hi, b + 4, 2);
    d->write(XPU, 28, lo);
    d->write(XPU, 29, hi);
}
void openwifi_write(Device *d, int block, int reg, uint32_t v) { d->write(block, reg, v); }
void openwifi_gain(Device *d, int gain_db) { d->d.gpio_status = 0x80 | gain_db; }
int openwifi_send(Device *d, const uint8_t *octets, int n, int rate, int ack, int tries) { return d->send(octets, n, rate, ack, tries); }
// n samples in and out, I and Q in turn; probe (may be null): a word a sample
void openwifi_run(Device *d, int n, const int16_t *in, int16_t *out, uint32_t *probe)
{
    for (int k = 0; k < n; k++) {
        d->step(in[2 * k], in[2 * k + 1], &out[2 * k], &out[2 * k + 1]);
        if (probe)
            probe[k] = d->probe();
    }
}
// -> octets, or -1 if there is none; meta: rate, HT, FCS right, dBm, us
int openwifi_received(Device *d, uint8_t *octets, int room, double *meta)
{
    if (d->received.empty())
        return -1;
    const Received &f = d->received.front();
    const int n = f.octets.size() < (size_t)room ? f.octets.size() : room;
    memcpy(octets, f.octets.data(), n);
    const double m[5] = {(double)f.rate, (double)f.ht, (double)f.fcs_ok, (double)f.rssi_dbm, f.at};
    memcpy(meta, m, sizeof m);
    d->received.pop_front();
    return n;
}
// -> 1 if a frame is done with; meta: id, acknowledged, times sent again, slots drawn, cw exponent, us
int openwifi_done(Device *d, double *meta)
{
    if (d->done.empty())
        return 0;
    const Done &x = d->done.front();
    const double m[6] = {(double)x.id, (double)x.acked, (double)x.retries, (double)x.slots, (double)x.cw, x.at};
    memcpy(meta, m, sizeof m);
    d->done.pop_front();
    return 1;
}

// The same from VHDL (openwifi_station.vhd), numbers as reals.  A host's frame has a cookie, which comes back with its end.
struct Seat {
    Device *d;
    int cookie[64]{};
    bool windows = false; // the access classes' own
};
static std::vector<Seat> seats;

double ow_open(const uint8_t *mac, int64_t len, double mhz)
{
    uint8_t me[6]{};
    for (int i = 0; i < 6 && 2 * i + 1 < len; i++)
        me[i] = (uint8_t)strtol(std::string((const char *)mac + 2 * i, 2).c_str(), nullptr, 16);
    Driver *driver = Driver::open();
    // its tables are looked for in the directory it was built in
    Dl_info so;
    char here[4096];
    if (!dladdr((void *)ow_open, &so) || !getcwd(here, sizeof here) || chdir((std::string(so.dli_fname).substr(0, std::string(so.dli_fname).rfind('/')) + "/..").c_str())) {
        fprintf(stderr, "openwifi_device: Fatal: cannot go to its tables\n");
        exit(1);
    }
    seats.push_back({new Device(me, (int)mhz, 76, driver)});
    if (chdir(here))
        exit(1);
    return seats.size() - 1;
}
// buf: rate in Mb/s, cookie, octets, then them, without the FCS
void ow_send(double h, const double *buf, int64_t)
{
    static const int R[8] = {6, 9, 12, 18, 24, 36, 48, 54};
    Seat &s = seats[(int)h];
    std::vector<uint8_t> o((size_t)buf[2]);
    for (size_t i = 0; i < o.size(); i++)
        o[i] = (uint8_t)buf[3 + i];
    if (o.size() >= 24 && (o[0] == 0x80 || o[0] == 0xB0)) // mac80211 sets the BSSID when it starts to beacon or to join
        openwifi_set_bssid(s.d, &o[16]);
    int queue = 2;
    bool ack = !(o.size() > 4 && (o[4] & 1));
    if (o.size() >= 26 && (o[0] & 0x8C) == 0x88) { // QoS data: mac80211 finds the queue from the priority, and has given each its window
        static const int QUEUE[8] = {2, 3, 3, 2, 1, 1, 0, 0};
        const int control = (o[1] & 3) == 3 && o.size() >= 32 ? 30 : 24;
        queue = QUEUE[o[control] & 7];
        ack = ack && !(o[control] >> 5 & 3);
        if (!s.windows) // openwifi_conf_tx in sdr.c; "aifs and txop ignored", it says
            s.d->write(XPU, 19, 0xa4a44332);
        s.windows = true;
    }
    const int id = s.d->send(o.data(), o.size(), R[(int)buf[0] & 7], ack, 7, queue);
    if (id >= 0)
        s.cookie[id] = (int)buf[1];
}
// buf in: the sample, I and Q, and the index in the AD9361's gain table; out: the sample sent, I and Q
void ow_sample(double h, double *buf, int64_t)
{
    Device *d = seats[(int)h].d;
    int16_t i, q;
    d->d.gpio_status = 0x80 | (int)lround(buf[2]);
    if (d->driver)
        d->driver->talk(*d);
    d->step((int16_t)buf[0], (int16_t)buf[1], &i, &q);
    buf[0] = i;
    buf[1] = q;
}
// what there is for the host -> buf: 0 nothing; 1 a frame: code of its rate, octets, dBm, them; 2, 3 the end of a frame sent, acknowledged or not: its cookie
void ow_next(double h, double *buf, int64_t len)
{
    Seat &s = seats[(int)h];
    buf[0] = 0;
    while (!s.d->received.empty()) {
        Received f = s.d->received.front();
        s.d->received.pop_front();
        if (!f.fcs_ok || f.octets.size() < 14 || (int64_t)f.octets.size() + 4 > len) // (the driver drops it)
            continue;
        static const int R[8] = {6, 9, 12, 18, 24, 36, 48, 54};
        // The verdict is in the last octet's place: put right for who expects an FCS
        uint32_t c = ~0u;
        const size_t n = f.octets.size() - 4;
        for (size_t i = 0; i < n; i++) {
            c ^= f.octets[i];
            for (int b = 0; b < 8; b++)
                c = c >> 1 ^ (c & 1 ? 0xEDB88320u : 0);
        }
        f.octets[n + 3] = ~c >> 24;
        buf[0] = 1;
        for (int i = 0; i < 8; i++)
            if (R[i] == f.rate)
                buf[1] = i;
        buf[2] = f.octets.size();
        buf[3] = f.rssi_dbm;
        for (size_t i = 0; i < f.octets.size(); i++)
            buf[4 + i] = f.octets[i];
        return;
    }
    if (!s.d->done.empty()) {
        const Done x = s.d->done.front();
        s.d->done.pop_front();
        buf[0] = x.acked ? 2 : 3;
        buf[1] = s.cookie[x.id & 63];
        buf[2] = 0;
    }
}
}
