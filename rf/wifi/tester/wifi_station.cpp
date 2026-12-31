// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// SPDX-FileCopyrightText: 2026 D. Kevin Cameron
// Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
//
// wifi_station.cpp -- the tester's station: an 802.11a/g radio and the part of a MAC that cannot wait, at the
// samples of an antenna, called from wifi_tester.vhd once a sampling instant (20 MS/s); and the software end of a
// device's host interface (wiphy_live_host.vhd).  What to send and what to make of the answers is a script's
// business: wifi_tester.py, at the other end of a socket.  The simulation stands still while the script thinks, so a
// run is the same every time.
//
//   station: finds a frame by its short training field, takes carrier offset and timing from the training fields,
//   decodes symbol by symbol (../rt/wifi_baseband.h), answers what is addressed to it (ACK, CTS) 16 us after the
//   frame's end, senses the carrier, waits DIFS and a backoff before a frame of its own, listens for its ACK.
//
// The talk, a line each.  From here, then lines back until "go <us>": the simulation runs on until something
// happens or that time comes.
//   timer <us>                                    the time of the last go
//   rx <start> <end> <rate> <dBm> <cfo Hz> <EVM dB> <last symbol dB> <fcs 0|1> <answered 0|1> <hex>
//   bad <start> <dBm> <why>                       a preamble and no frame
//   sent <id> <start> <end> <ack start | -1> <ack rate> <slots>
//   done <id> <0|1> <tries>                       (classes) that is the end of a frame: acknowledged, if it was to be; or given up
//   host-rx <us> <kind> <rate> <hex>              (host) a frame; kind 2, 3: transmit status, <rate> the cookie
// Commands:
//   tx <id> <dcf | us> <rate> <wait for an ACK 0|1> <hex>      dcf: when the rules allow; else at that time
//   tx <id> ac<0..3> <rate> <wait> <hex>          after "set classes 1": into the queue of voice, video, best effort, background
//   set me <hex> | ack <0|1> | cts <0|1> | ppm <x> | dbm <x>
//   set seed <n>            its own dice and noise; without it all stations have the same
//   set sharing <0|1>       all the rules for a channel with others on it: the window doubles after a frame without an ACK
//                           (the script sends it again), it waits EIFS after a broken frame, keeps clear for the Duration
//                           in others' frames, and gives an ACK 45 us to begin.  Off: a tester that looks for late ACKs
//   set cw <n>              the window for the next frame, 15 to 1023: the script gives up a frame
//   set classes 1           the four access classes of 802.11 (EDCA), with "set sharing 1": each a queue, a window and a count
//                           of its own; the station sends again by itself, with the Retry bit, 7 times in all
//   set class <0..3> <AIFSN> <least window> <greatest> <TXOP us>       (they start with the standard's defaults for a station)
//   set fault <name>        misbehave, for the tests of the tests: sifs rate anyone fcs difs slots short deaf policy
//   host-tx <rate> <cookie> <hex>                 (host) a frame without its FCS
//   stop
#include "../rt/wifi_baseband.h"

#include <complex>
#include <cstdio>
#include <cstdlib>
#include <deque>
#include <string>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

typedef std::complex<float> cf;
typedef std::vector<uint8_t> Octets;
static const double FS = 20.0;                                          // samples a microsecond
static const int64_t SIFS_N = 320, SLOT_N = 180, DIFS_N = 680, NEVER = INT64_MAX / 4;       // 16 (10 + 6), 9, 34 us
static const int64_t EIFS_N = 16 * 20 + 44 * 20 + 680, ACK_TIMEOUT_N = 45 * 20;            // an ACK at 6 Mb/s and DIFS; SIFS, extension, slot, 20
static const int ACK_WAIT_N = 60 * 20;                                  // an ACK is waited for this long: a late one is seen, and seen to be late

static std::string hex(const uint8_t *p, int n)
{
    static const char *d = "0123456789abcdef";
    std::string s;
    for (int i = 0; i < n; i++) {
        s += d[p[i] >> 4];
        s += d[p[i] & 15];
    }
    return s;
}
static Octets unhex(const char *s)
{
    Octets o;
    unsigned v;
    while (sscanf(s, "%2x", &v) == 1) {
        o.push_back(v);
        s += 2;
    }
    return o;
}

// ---------------------------------------------------------------------------------------------- the script's end
struct Talk {
    FILE *in = nullptr, *out = nullptr;
    char line[20000];
    bool stopped = false;
    double until = 0;                                                   // us

    void open(const std::string &name)
    {
        const char *dir = getenv("WIFI_TESTER_DIR");
        const std::string path = std::string(dir ? dir : ".") + "/" + name + ".sock";
        sockaddr_un a = {};
        a.sun_family = AF_UNIX;
        if (path.size() >= sizeof a.sun_path) {
            fprintf(stderr, "wifi_station: Fatal: socket path too long: %s\n", path.c_str());
            exit(1);
        }
        strcpy(a.sun_path, path.c_str());
        const int fd = socket(AF_UNIX, SOCK_STREAM, 0);
        if (connect(fd, (sockaddr *)&a, sizeof a)) {
            fprintf(stderr, "wifi_station: Fatal: no script at %s\n", path.c_str());
            exit(1);
        }
        in = fdopen(fd, "r");
        out = fdopen(dup(fd), "w");
    }
    // an event, then the script's commands until it lets the simulation go on
    template <class F> void say(const std::string &what, F command)
    {
        if (stopped)
            return;
        fprintf(out, "%s\n", what.c_str());
        fflush(out);
        for (;;) {
            if (!fgets(line, sizeof line, in)) {
                stopped = true;
                return;
            }
            line[strcspn(line, "\n")] = 0;
            if (!strncmp(line, "go ", 3)) {
                until = atof(line + 3);
                return;
            }
            if (!strcmp(line, "stop")) {
                stopped = true;
                return;
            }
            command(line);
        }
    }
};

// ---------------------------------------------------------------------------------------------- transmit samples
static const Plans &plans()
{
    static const Plans p;
    return p;
}

// a frame's samples, mean power 1
static std::vector<cf> modulate(const Octets &psdu, int mbps, int scr0)
{
    const Rate &r = *rate_of(mbps);
    std::vector<Lines> x(symbols_of(r, psdu.size()) + 3);
    std::vector<uint8_t> w;
    transmit(psdu.data(), psdu.size(), r, scr0, x.data(), w);
    std::vector<cf> o;
    alignas(32) fftwf_complex a[K], b[K];
    static const int S[12] = {-24, -20, -16, -12, -8, -4, 4, 8, 12, 16, 20, 24}, V[12] = {1, -1, 1, -1, -1, 1, -1, -1, 1, 1, 1, 1};
    memset(a, 0, sizeof a);
    for (int i = 0; i < 12; i++)                                        // sqrt(13/6) (1 + j) on every fourth line
        a[(S[i] + K) % K][0] = a[(S[i] + K) % K][1] = V[i] * 1.4719601443879744f * SC;
    fftwf_execute_dft(plans().inv, a, b);
    for (int n = 0; n < 160; n++)
        o.emplace_back(b[n % K][0], b[n % K][1]);
    for (size_t s = 0; s < x.size(); s++) {
        for (int k = 0; k < K; k++) {
            a[k][0] = x[s].re[k];
            a[k][1] = x[s].im[k];
        }
        fftwf_execute_dft(plans().inv, a, b);
        for (int n = s == 0 ? -32 : s == 1 ? 0 : -16; n < K; n++)
            o.emplace_back(b[(n + K) % K][0], b[(n + K) % K][1]);
    }
    return o;
}

// ---------------------------------------------------------------------------------------------- receive samples
struct Heard {
    int64_t start, end;                                                 // sampling instants: of the first sample, past the last
    bool frame;                                                         // SIGNAL was good
    bool fcs;
    int rate;
    double power, cfo, evm, last;                                       // power over the noise's; Hz; dB; dB
    const uint8_t *psdu;
    int octets;
};

// Finds and decodes frames in a stream of samples whose noise has power 1.
struct Demodulator {
    static const int RING = 1024, LEAD = 2;                             // the FFT window starts LEAD samples early
    enum { SEARCH, TRAIN, SYMBOLS } state = SEARCH;
    cf ring[RING];
    int64_t n = 0;                                                      // the next instant
    std::complex<double> corr;
    double power = 0, energy = 0;                                       // over 48 and over 16 samples
    int run = 0;
    int64_t found = 0, body = 0;                                        // detection; the first long training symbol
    double turn = 0;                                                    // carrier offset, radians a sample
    int symbol = 0;
    double sum_power = 0, last_power = 0;
    Live *live = new Live;
    cf ltf[K];

    Demodulator()
    {
        for (cf &v : ring)
            v = 0;
        alignas(32) fftwf_complex a[K], b[K];
        for (int k = 0; k < K; k++) {
            a[k][0] = T.ltf[k] * SC;
            a[k][1] = 0;
        }
        fftwf_execute_dft(plans().inv, a, b);
        for (int k = 0; k < K; k++)
            ltf[k] = cf(b[k][0], b[k][1]);
    }
    cf at(int64_t i) const { return ring[i & (RING - 1)]; }

    void restart()
    {
        state = SEARCH;
        run = 0;
        corr = 0;
        power = energy = 0;
        for (cf &v : ring)
            v = 0;
    }

    // one symbol's body from instant i on, its carrier offset taken out, to lines
    void lines(int64_t i, Lines &y)
    {
        alignas(32) fftwf_complex a[K], b[K];
        for (int k = 0; k < K; k++) {
            const double p = -turn * (double)(i + k - body);
            const cf v = at(i + k) * cf((float)cos(p), (float)sin(p));
            a[k][0] = v.real();
            a[k][1] = v.imag();
        }
        fftwf_execute_dft(plans().fwd, a, b);
        for (int k = 0; k < K; k++) {
            y.re[k] = b[k][0] / K;
            y.im[k] = b[k][1] / K;
        }
    }
    double body_power(int64_t i) const
    {
        double p = 0;
        for (int k = 0; k < K; k++)
            p += std::norm(at(i + k));
        return p / K;
    }

    // -> 0 nothing, 1 a frame or its failure is in h
    int push(cf x, Heard &h)
    {
        const cf a = at(n - 48), b = at(n - 16), c = at(n - 64);
        ring[n & (RING - 1)] = x;
        corr += std::complex<double>(x * std::conj(b)) - std::complex<double>(a * std::conj(c));
        power += std::norm(x) - std::norm(a);
        energy += std::norm(x) - std::norm(b);
        n++;
        if (state == SEARCH) {
            // the short training field repeats every 16 samples; 48 samples of it at 2 dB over the noise or more
            run = power > 2.6 * 48 && std::abs(corr) > 0.5 * power ? run + 1 : 0;
            if (run >= 24) {
                state = TRAIN;
                found = n;
                turn = std::arg(corr) / 16;
            }
            return 0;
        }
        if (state == TRAIN) {
            // found 24 to 160 samples into the short field: the long symbols start 32 to 168 later and are 128 long
            if (n < found + 300)
                return 0;
            double best = 0;
            int64_t where = 0;
            for (int64_t i = found; i <= found + 172; i++) {             // both symbols at once
                std::complex<double> u = 0, v = 0;
                for (int k = 0; k < K; k++) {
                    const double p = -turn * k;
                    const cf w = std::conj(ltf[k]) * cf((float)cos(p), (float)sin(p));
                    u += std::complex<double>(at(i + k) * w);
                    v += std::complex<double>(at(i + K + k) * w);
                }
                const double m = std::norm(u) + std::norm(v);
                if (m > best) {
                    best = m;
                    where = i;
                }
            }
            body = where;
            std::complex<double> r = 0;
            for (int k = 0; k < K; k++)
                r += std::complex<double>(at(body + K + k) * std::conj(at(body + k)));
            turn += std::arg(r * std::polar(1.0, -turn * K)) / K;       // the fine offset, in the turn of the coarse one
            live->reset();
            Lines y;
            lines(body - LEAD, y);
            live->push(y);
            lines(body + K - LEAD, y);
            live->push(y);
            sum_power = (body_power(body) + body_power(body + K)) / 2;
            symbol = 0;
            state = SYMBOLS;
        }
        // SIGNAL and DATA: symbol s has its body at body + 128 + 80 s + 16
        while (state == SYMBOLS && n >= body + 2 * K + 80 * symbol + CP + K - LEAD) {
            const int64_t i = body + 2 * K + 80 * symbol + CP;
            Lines y;
            lines(i - LEAD, y);
            const int got = live->push(y);
            symbol++;
            last_power = 0;
            for (int k = 0; k < K - LEAD; k++)
                last_power += std::norm(at(i + k)) / (K - LEAD);
            if (!got)
                continue;
            h.start = body - 192;
            h.cfo = turn * 20e6 / (2 * M_PI);
            h.power = sum_power;
            h.frame = !(got < 0 && symbol == 1);
            h.fcs = got > 0;
            h.end = body + 2 * K + 80 * symbol;
            h.last = 10 * log10(last_power / sum_power + 1e-12);
            if (h.frame) {
                h.rate = live->q.r->mbps;
                h.evm = 10 * log10(live->q.err / (48.0 * live->q.symbols) + 1e-12);
                h.psdu = live->psdu;
                h.octets = live->octets;
            }
            state = SEARCH;
            run = -80;                                                  // what is left of this one does not start another
            return 1;
        }
        return 0;
    }
};

// ---------------------------------------------------------------------------------------------- the station
struct Station {
    Talk talk;
    Demodulator rx;
    Noise rng;
    double noise_w;                                                     // W in 20 MHz
    float to_units;
    alignas(32) float nr[K], ni[K];
    int noise_left = 0;
    uint8_t me[6] = {0};
    bool ack_on = true, cts_on = true;
    double ppm = 0, dbm = 0, carrier;
    uint64_t dice = 88172645463325252ULL;

    struct Frame { int id; double at; int rate; bool wait; Octets psdu; };
    std::deque<Frame> queue;
    Frame now_sending;
    std::vector<cf> out;                                                // on the air
    int64_t out_from = NEVER, out_to = NEVER, block = 0;                // out_to: past the last sample
    bool was_sending = false, closes = false;                           // closes: silence goes out next
    int slots = -1, slots_used = 0;
    int64_t idle_from = 0;
    bool sharing = false;
    int cw = 15;
    int64_t nav = 0, count_from = 0, ifs = DIFS_N;                      // reserved until; slots do not count before; the space due
    bool own = false;                                                   // `out` is a frame of the script's, not an answer
    std::vector<cf> answer;
    int64_t answer_at = NEVER, ack_until = NEVER;
    int64_t sent_from = 0, sent_to = 0;
    int scr = 0;
    std::string fault;

    // the access classes
    struct Flight { Frame f; bool flown; };                             // flown: it was on the air before
    struct Class {
        int aifsn, cw_min, cw_max;
        int64_t txop;                                                   // 0: a frame at a time
        std::deque<Flight> queue;
        int cw = 0, slots = 0, tries = 0;
        int64_t count_from = 0;
    };
    Class classes[4] = {{2, 3, 7, 1504 * 20, {}}, {2, 7, 15, 3008 * 20, {}}, {3, 15, 1023, 0, {}}, {7, 15, 1023, 0, {}}};
    bool by_class = false, eifs = false, was_busy = false;
    int turn = -1;                                                      // the class that has the channel
    int64_t burst_at = NEVER, txop_end = 0;
    static const int TRIES = 7;

    Station(const std::string &name, double nf, double hz) : rng(4242), carrier(hz)
    {
        noise_w = 1.380649e-23 * 290 * 20e6 * pow(10, nf / 10);
        to_units = 1 / sqrt(noise_w);
        talk.open(name);
        say("timer 0");
    }
    double to_dbm(double units) const { return 10 * log10(units * noise_w / 1e-3); }

    void command(char *l)
    {
        char how[40];
        int id, rate, wait, used = 0;
        if (sscanf(l, "tx %d %39s %d %d %n", &id, how, &rate, &wait, &used) == 4 && used && rate_of(rate)) {
            if (by_class && !strncmp(how, "ac", 2) && how[2] >= '0' && how[2] <= '3') {
                Class &c = classes[how[2] - '0'];
                if (c.queue.empty() && !c.slots && (was_busy || turn >= 0))
                    draw(c);
                c.queue.push_back({{id, -1.0, rate, wait != 0, unhex(l + used)}, false});
                return;
            }
            if (by_class || (sharing && strcmp(how, "dcf"))) {
                fprintf(stderr, "wifi_station: Fatal: a station that shares the channel sends when its rules allow\n");
                exit(1);
            }
            queue.push_back({id, !strcmp(how, "dcf") ? -1.0 : atof(how), rate, wait != 0, unhex(l + used)});
        } else if (!strncmp(l, "set me ", 7)) {
            const Octets o = unhex(l + 7);
            for (int i = 0; i < 6 && i < (int)o.size(); i++)
                me[i] = o[i];
        } else if (!strncmp(l, "set ack ", 8))
            ack_on = atoi(l + 8);
        else if (!strncmp(l, "set cts ", 8))
            cts_on = atoi(l + 8);
        else if (!strncmp(l, "set ppm ", 8))
            ppm = atof(l + 8);
        else if (!strncmp(l, "set dbm ", 8))
            dbm = atof(l + 8);
        else if (!strncmp(l, "set seed ", 9)) {
            const uint64_t n = strtoull(l + 9, nullptr, 10);
            dice = 88172645463325252ULL ^ n * 0x9E3779B97F4A7C15ULL;
            rng = Noise(4242 + n);
            scr = n * 37 % 127;
        } else if (!strncmp(l, "set sharing ", 12))
            sharing = atoi(l + 12);
        else if (!strncmp(l, "set cw ", 7))
            cw = atoi(l + 7);
        else if (!strcmp(l, "set classes 1") && sharing) {
            by_class = true;
            for (Class &c : classes) {
                c.cw = c.cw_min;
                draw(c);
            }
        } else if (int64_t v[5]; sscanf(l, "set class %ld %ld %ld %ld %ld", v, v + 1, v + 2, v + 3, v + 4) == 5 && v[0] >= 0 && v[0] < 4 && v[1] >= 2) {
            Class &c = classes[v[0]];
            c.aifsn = v[1];
            c.cw = c.cw_min = v[2];
            c.cw_max = v[3];
            c.txop = v[4] * 20;
            if (by_class)
                draw(c);
        } else if (!strncmp(l, "set fault ", 10))
            fault = l + 10;
        else {
            fprintf(stderr, "wifi_station: Fatal: what is \"%.60s\"?\n", l);
            exit(1);
        }
    }
    void say(const std::string &s) { talk.say(s, [&](char *l) { command(l); }); }

    // spare: the last symbol holds nothing but tail and padding
    static bool spare(int rate, size_t octets)
    {
        const Rate &r = *rate_of(rate);
        return 16 + 8 * (int)octets <= (symbols_of(r, octets) - 1) * r.ndbps;
    }
    void begin(const std::vector<cf> &x, int64_t at, bool mine)
    {
        const double a = sqrt(1e-3 * pow(10, dbm / 10)), w = 2 * M_PI * ppm * 1e-6 * carrier / 20e6;
        out.resize(x.size());
        for (size_t i = 0; i < x.size(); i++)
            out[i] = x[i] * cf((float)(a * cos(w * i)), (float)(a * sin(w * i)));
        if (fault == "short" && mine && spare(now_sending.rate, now_sending.psdu.size()))
            for (size_t i = x.size() - 80; i < x.size(); i++)
                out[i] = 0;
        out_from = block = at;
        out_to = at + (int64_t)x.size();
        own = mine;
    }

    // ---- the access classes
    int random_bits(int mask)
    {
        dice ^= dice << 13;
        dice ^= dice >> 7;
        dice ^= dice << 17;
        return (dice >> 20) & mask;
    }
    void draw(Class &c) { c.slots = random_bits(c.cw); }
    static int64_t aifs(const Class &c) { return SIFS_N + c.aifsn * SLOT_N; }
    int64_t base(const Class &c, bool broken) const { return std::max(idle_from + aifs(c) + (broken ? EIFS_N - DIFS_N : 0), c.count_from); }
    static int64_t samples_of(int rate, size_t octets) { return 320 + 80 * (1 + symbols_of(*rate_of(rate), octets)); }
    static int basic_of(int rate) { return rate >= 24 ? 24 : rate >= 12 ? 12 : 6; }

    // a try of the class's first frame came to nothing, on the air or against a higher class in here
    void failed(Class &c)
    {
        c.cw = std::min(2 * c.cw + 1, c.cw_max);
        if (++c.tries == TRIES)
            over(c, false);
        draw(c);
    }
    void over(Class &c, bool good)
    {
        char b[60];
        snprintf(b, sizeof b, "done %d %d %d", c.queue.front().f.id, good, c.tries + good);
        c.queue.pop_front();
        c.tries = 0;
        c.cw = c.cw_min;
        say(b);
    }
    // the exchange has ended at sample `end`
    void finish_class(bool good, int64_t end)
    {
        Class &c = classes[turn];
        if (good) {
            over(c, true);
            if (c.txop && !c.queue.empty()) {                           // the next at once, if it and its ACK still fit
                const Frame &f = c.queue.front().f;
                const int64_t next = end + SIFS_N;
                if (next + samples_of(f.rate, f.psdu.size()) + (f.wait ? SIFS_N + samples_of(basic_of(f.rate), 14) : 0) <= txop_end) {
                    burst_at = next;
                    return;
                }
            }
            draw(c);
        } else {
            for (Class &o : classes)                                    // the wait for an ACK counts as busy
                o.count_from = end + aifs(o);
            failed(c);
        }
        turn = -1;
    }
    // -> something goes out at t
    bool send_class(int64_t t, bool busy)
    {
        if (burst_at != NEVER) {
            if (t < burst_at)
                return false;
            burst_at = NEVER;
        } else {
            if (busy)
                return false;
            turn = -1;
            for (int k = 0; k < 4; k++) {
                Class &c = classes[k];
                if (c.queue.empty() || t < base(c, eifs) + c.slots * SLOT_N)
                    continue;
                if (turn < 0) {
                    turn = k;
                    continue;
                }
                failed(c);                                              // as if it had collided
                c.count_from = t + SLOT_N;
            }
            if (turn < 0)
                return false;
            txop_end = t + classes[turn].txop;
        }
        Class &c = classes[turn];
        Flight &x = c.queue.front();
        if (x.flown) {
            Octets &o = x.f.psdu;
            o[1] |= 0x08;
            const uint32_t f = ~FCS.run(~0u, o.data(), o.size() - 4);
            for (int i = 0; i < 4; i++)
                o[o.size() - 4 + i] = f >> 8 * i;
        }
        x.flown = true;
        slots_used = c.slots;
        c.slots = 0;
        now_sending = x.f;
        begin(modulate(now_sending.psdu, now_sending.rate, scr++ % 127), t, true);
        return true;
    }

    // where the count of slots starts
    int64_t base() const { return std::max(idle_from + ifs, count_from); }

    void heard(const Heard &h)
    {
        char b[300];
        if (sharing)
            ifs = h.frame && h.fcs ? DIFS_N : EIFS_N;
        eifs = ifs != DIFS_N;
        if (!h.frame) {
            snprintf(b, sizeof b, "bad %.3f %.1f SIGNAL", h.start / FS, to_dbm(h.power));
            say(b);
            return;
        }
        const uint8_t *p = h.psdu;
        const int type = h.octets ? p[0] & 0xFC : -1;
        const bool to_me = (h.fcs || fault == "fcs") && h.octets >= 14 && (!memcmp(p + 4, me, 6) || (fault == "anyone" && !(p[4] & 1)));
        bool answered = false;
        if (sharing && h.fcs && h.octets >= 14 && !to_me && !(p[3] & 0x80))
            nav = std::max(nav, h.end + (int64_t)(p[2] | p[3] << 8) * 20);      // (from the last sample, as the 34 us are)
        // the answers that cannot wait: ACK to data and management, CTS to RTS
        const bool control = (type & 0x0C) == 4, rts = type == 0xB4;
        // QoS data says how it is to be acknowledged: only "normal" asks for an ACK (No Ack, Block Ack: none)
        const int control_at = (p[1] & 3) == 3 ? 30 : 24;
        const bool unasked = (type & 0x8C) == 0x88 && h.octets > control_at && (p[control_at] >> 5 & 3) && fault != "policy";
        if (to_me && !unasked && h.octets >= (rts ? 20 : 28) && ((!control && ack_on) || (rts && cts_on))) {
            Octets a = {uint8_t(rts ? 0xC4 : 0xD4), 0, 0, 0};
            const int basic = fault == "rate" ? 6 : h.rate >= 24 ? 24 : h.rate >= 12 ? 12 : 6;
            if (rts) {
                const int len = symbols_of(*rate_of(basic), 14) * 4 + 20;
                const int d = (p[2] | p[3] << 8) - 16 - len;
                a[2] = d > 0 ? d & 255 : 0;
                a[3] = d > 0 ? d >> 8 : 0;
            }
            a.insert(a.end(), p + 10, p + 16);
            const uint32_t c = ~FCS.run(~0u, a.data(), a.size());
            for (int i = 0; i < 4; i++)
                a.push_back(c >> 8 * i);
            answer = modulate(a, basic, scr++ % 127);
            answer_at = h.end + SIFS_N - (fault == "sifs" ? 40 : 0);
            answered = true;
        }
        const std::string x = hex(p, h.octets);
        snprintf(b, sizeof b, "rx %.3f %.3f %d %.2f %.0f %.1f %.1f %d %d ", h.start / FS, h.end / FS, h.rate, to_dbm(h.power), h.cfo, h.evm,
                 h.last, h.fcs, answered);
        if (ack_until != NEVER && type == 0xD4 && to_me)
            finish(h.start / FS, h.rate, h.end);
        say(b + (x.empty() ? "-" : x));
    }

    void finish(double ack, int rate, int64_t end)
    {
        char b[160];
        ack_until = NEVER;
        if (sharing && now_sending.wait && !by_class) {
            cw = ack >= 0 ? 15 : std::min(2 * cw + 1, 1023);
            if (ack < 0)
                count_from = rx.n;
        }
        snprintf(b, sizeof b, "sent %d %.3f %.3f %.3f %d %d", now_sending.id, sent_from / FS, sent_to / FS, ack, rate, slots_used);
        say(b);
        if (by_class)
            finish_class(ack >= 0 || !now_sending.wait, end);
    }

    // The sample of instant m has come (sqrt W).  -> for instant m + 1: 0 nothing, 1 a block of 64 to send, 2 silence from there on, 3 stop
    int tick(int64_t m, cf x)
    {
        const bool sending = m >= out_from && m < out_to;
        if (!noise_left) {
            rng.fill(nr, ni, K);
            noise_left = K;
        }
        noise_left--;
        if (!sending) {
            if (was_sending || rx.n != m)
                rx.restart();
            rx.n = m;
            Heard h;
            if (rx.push(x * to_units + cf(nr[noise_left], ni[noise_left]), h))
                heard(h);
        }
        was_sending = sending;
        // the medium: idle since when?  Busy: something being received, or more than -82 dBm in 0.8 us
        const bool busy = fault != "deaf" && (sending || rx.state != Demodulator::SEARCH || rx.energy / 16 * noise_w > 6.3e-12 || m < nav);
        if (busy) {
            if (slots > 0 && base() < m) {
                const int64_t gone = (m - base()) / SLOT_N;
                slots = slots > gone ? slots - gone : 0;
            }
            if (by_class)                                               // a slot is taken off as it begins, not when it is over
                for (Class &c : classes)
                    if (c.slots > 0 && base(c, eifs) <= m)
                        c.slots = std::max<int64_t>(0, c.slots - 1 - (m - base(c, eifs)) / SLOT_N);
            idle_from = m + 1;
        }
        was_busy = busy;
        if (m + 1 == out_to && own) {
            sent_from = out_from;
            sent_to = out_to;
            ifs = DIFS_N;
            eifs = false;
            if (now_sending.wait)
                ack_until = out_to + (sharing ? ACK_TIMEOUT_N : ACK_WAIT_N);
            else
                finish(-1, 0, m + 1);
        }
        if (ack_until != NEVER && m >= ack_until && rx.state == Demodulator::SEARCH)
            finish(-1, 0, m + 1);
        if (m + 1 >= talk.until * FS && !talk.stopped) {
            char b[40];
            snprintf(b, sizeof b, "timer %.3f", (m + 1) / FS);
            say(b);
        }
        if (talk.stopped)
            return 3;
        // what goes out next
        const int64_t t = m + 1;
        closes = false;
        if (out_from != NEVER) {
            if (t < block)
                return 0;
            if (t < out_to)
                return 1;
        }
        closes = out_from != NEVER;                                     // the last block is out
        out_from = out_to = NEVER;
        if (t >= answer_at) {
            answer_at = NEVER;
            begin(answer, t, false);
            return 1;
        }
        if (by_class && answer_at == NEVER && ack_until == NEVER && send_class(t, busy))
            return 1;
        if (!queue.empty() && answer_at == NEVER && ack_until == NEVER) {
            const Frame &f = queue.front();
            bool go;
            if (f.at < 0) {
                if (slots < 0) {
                    dice ^= dice << 13;
                    dice ^= dice >> 7;
                    dice ^= dice << 17;
                    slots = slots_used = fault == "slots" ? 3 : (dice >> 20) & cw;
                }
                go = !busy && t >= (fault == "difs" ? idle_from + SIFS_N : base()) + slots * SLOT_N;
            } else
                go = t >= f.at * FS;
            if (go) {
                now_sending = f;
                queue.pop_front();
                slots = -1;
                begin(modulate(now_sending.psdu, now_sending.rate, scr++ % 127), t, true);
                return 1;
            }
        }
        return closes ? 2 : 0;
    }
    // After tick(m): the instant before which nothing new goes on the air, whatever is heard until then (for the arena's
    // other simulations).  Worked out for a station that shares; the tester's may be told to send at any time.
    int64_t quiet(int64_t m) const
    {
        const int64_t t = m + 1;
        if (!sharing || !fault.empty() || closes)
            return t;
        if (out_from != NEVER)
            return std::max(t, block);                                  // the next block, or the silence after the last
        if (answer_at != NEVER)
            return std::max(t, answer_at);
        if (burst_at != NEVER)
            return std::max(t, burst_at);
        const bool hearing = rx.state != Demodulator::SEARCH;
        const int64_t answer = t + SIFS_N - 40;                         // to a frame that ends now, at the earliest
        const int64_t clear = std::max(idle_from + DIFS_N, count_from); // (EIFS is off as soon as a good frame is heard)
        int64_t own;
        if (ack_until != NEVER)
            own = hearing ? answer : ack_until;
        else if (by_class) {
            own = NEVER;
            for (const Class &c : classes) {
                const int64_t from = base(c, false);
                own = std::min(own, !c.queue.empty() ? from + c.slots * SLOT_N : std::max(from, hearing ? t : (int64_t)std::min(talk.until * FS, 1e15) - 1));
            }
        }
        else if (!queue.empty())
            own = clear + (slots > 0 ? slots * SLOT_N : 0);
        else                                                            // the script may think of something at its next event
            own = std::max(clear, hearing ? t : (int64_t)std::min(talk.until * FS, 1e15) - 1);
        return std::max(t, std::min(own, answer));
    }
    void take(double *iq)                                               // the block due now
    {
        for (int k = 0; k < K; k++) {
            const size_t i = block - out_from + k;
            iq[2 * k] = i < out.size() ? out[i].real() : 0;
            iq[2 * k + 1] = i < out.size() ? out[i].imag() : 0;
        }
        block += K;
    }
};

// ---------------------------------------------------------------------------------------------- a device's host
struct Host {
    Talk talk;
    struct Packet { int rate, cookie; Octets o; };
    std::deque<Packet> queue;

    explicit Host(const std::string &name)
    {
        talk.open(name);
        say("timer 0");
    }
    void say(const std::string &s)
    {
        talk.say(s, [&](char *l) {
            int rate, cookie, used = 0;
            if (sscanf(l, "host-tx %d %d %n", &rate, &cookie, &used) == 2 && used)
                queue.push_back({rate, cookie, unhex(l + used)});
            else {
                fprintf(stderr, "wifi_station: Fatal: (host) what is \"%.60s\"?\n", l);
                exit(1);
            }
        });
    }
};

// VHPIDIRECT: numbers cross as reals, whatever the width of the simulator's INTEGER
extern "C" {
void wt_modulate(const uint8_t *psdu, int octets, int mbps, int scr0, float *out)
{
    const std::vector<cf> x = modulate(Octets(psdu, psdu + octets), mbps, scr0);
    memcpy(out, x.data(), x.size() * sizeof(cf));
}
// a stream of samples (noise of power 1 in it) -> frames, a row of 8 each: start, end, rate, fcs, cfo, evm, power, octets
int wt_demodulate(const float *in, int64_t n, double *rows, int most, uint8_t *psdus)
{
    static Demodulator d;
    d.restart();
    d.n = 0;
    int got = 0;
    Heard h;
    for (int64_t i = 0; i < n && got < most; i++)
        if (d.push(cf(in[2 * i], in[2 * i + 1]), h) && h.frame) {
            double *r = rows + 8 * got;
            r[0] = h.start; r[1] = h.end; r[2] = h.rate; r[3] = h.fcs; r[4] = h.cfo; r[5] = h.evm; r[6] = h.power; r[7] = h.octets;
            memcpy(psdus + 4096 * got++, h.psdu, 4096);
        }
    return got;
}

static std::vector<Station *> stations;
static std::vector<Host *> hosts;
double wt_open(const uint8_t *name, int64_t len, double nf, double hz)
{
    stations.push_back(new Station(std::string((const char *)name, len), nf, hz));
    return stations.size() - 1;
}
double wt_tick(double h, double m, double i, double q) { return stations[(int)h]->tick((int64_t)m, cf(i, q)); }
double wt_quiet(double h, double m) { return stations[(int)h]->quiet((int64_t)m); }
void wt_block(double h, double *iq, int64_t) { stations[(int)h]->take(iq); }

double wh_open(const uint8_t *name, int64_t len)
{
    hosts.push_back(new Host(std::string((const char *)name, len)));
    return hosts.size() - 1;
}
// clock of 40 MHz -> packets waiting
double wh_clock(double h, double clk)
{
    Host &o = *hosts[(int)h];
    if (!o.talk.stopped && clk / 40 >= o.talk.until) {
        char b[40];
        snprintf(b, sizeof b, "timer %.3f", clk / 40);
        o.say(b);
    }
    return o.queue.size();
}
// the first packet -> buf(0) rate code, (1) cookie, (2) octets, (3 ..) them; it leaves the queue
void wh_packet(double h, double *buf, int64_t len)
{
    Host &o = *hosts[(int)h];
    const Host::Packet &p = o.queue.front();
    int code = 0;
    while (code < 7 && RATES[code].mbps != p.rate)
        code++;
    buf[0] = code;
    buf[1] = p.cookie;
    buf[2] = p.o.size();
    for (size_t i = 0; i < p.o.size() && (int64_t)i + 3 < len; i++)
        buf[3 + i] = p.o[i];
    o.queue.pop_front();
}
// from the modem: kind, then rate code and octets of a frame, or the cookie of a transmit status
void wh_receive(double h, double clk, double kind, double arg, double n, const double *buf, int64_t)
{
    Octets o((size_t)n);
    for (size_t i = 0; i < o.size(); i++)
        o[i] = (uint8_t)buf[i];
    char b[80];
    snprintf(b, sizeof b, "host-rx %.3f %d %d ", clk / 40, (int)kind, kind == 1 && arg < 8 ? RATES[(int)arg].mbps : (int)arg);
    hosts[(int)h]->say(b + (o.empty() ? std::string("-") : hex(o.data(), o.size())));
}
}
