-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- wifi_air_pkg: a stream of samples through the Wi-Fi stations' arena (rf_air_wifi, rf_spectrum_pkg).
--
-- A radio that works on samples, 20 a microsecond, sends them SPEC_N at a time: one event carries 64
-- consecutive samples (3.2 us) as their spectrum, and a transmission is a run of events 3.2 us apart
-- that the sender ends with a silent one (wifi_event; the sender keeps the pace).  The arena delays each
-- event by its path and scales it, and puts what several senders have on the air together line by
-- line.
--
-- A receiver has to take that sum apart again, because the senders' blocks do not start together:
-- each block is to be played from the moment it arrives.  wifi_rx_event does it from the changes.
-- Every event at the receiver's pin is one sender's next block (or its first, or its end), so the
-- difference between the new sum and the one before, sample by sample, is the difference between that
-- sender's new block and its old one, whatever else is on the air; and a sender's events are a whole
-- 3.2 us apart, which tells one sender's from another's.  The receiver keeps a stream per phase,
-- adds each change to the stream it belongs to, and wifi_rx_sample reads all of them at one of the
-- receiver's own sampling instants: the sum of what each sender put on the air, each in its own time.
-- Two senders whose blocks arrive at the same instant share a stream, which is right for them too.
--
-- Everything on the air has the same 20 MS/s.  A station whose own clock is off brings its samples to that and back with
-- wifi_taps_at (../wiphy/wiphy_radio.vhd does).
--
-- Not there: a path's delay to less than a sample (a stream is read at the receiver's own
-- sampling instants: what arrives counts from the next one), antennas that move while something is on
-- the air, senders that do not close their transmissions, and more than WIFI_STREAMS senders on the
-- air at once at one receiver (it counts what it could not place: lost, strays).  A receiver hears
-- what is within 10 MHz of its carrier, moved to it by whole lines with nothing filtered: the part
-- of a neighbouring channel that is over the edge of the grid comes back in at the other edge, as it
-- does in a converter that samples at 20 MS/s with no filter before it.
library ieee;
use ieee.math_real.all;
library rf;
use rf.iq_pkg.all;
use work.rf_spectrum_pkg.all;

package wifi_air_pkg is
    constant WIFI_FS      : real := 20.0e6;                         -- samples a second
    constant WIFI_TS      : time := 50 ns;
    constant WIFI_T_EVENT : time := 3200 ns;                        -- SPEC_N samples
    constant WIFI_DF      : real := 312.5e3;                        -- WIFI_FS / SPEC_N: the lines, and the subcarriers

    -- centre of a 2.4 GHz channel (1 .. 14) or a 5 GHz one (36 ...), Hz; both are on the raster
    function wifi_channel_hz(channel : natural) return real;
    function wifi_dbm_w(dbm : real) return real;
    function wifi_w_dbm(w : real) return real;

    -- half a period of a station's 40 MHz clock whose reference is off by ppm
    function wifi_half_clock(ppm : real) return time;
    -- The value between two samples, d (0 to 1) after x(n): the sum of taps(j) * x(n - WIFI_TAPS_BACK + j).  Least squares over
    -- the 52 subcarriers: the error is 47 dB down where it is worst, half way between.
    constant WIFI_TAPS_BACK  : natural := 11;
    constant WIFI_TAPS_AHEAD : natural := 4;
    type wifi_taps is array (0 to WIFI_TAPS_BACK + WIFI_TAPS_AHEAD) of real;
    function wifi_taps_at(d : real) return wifi_taps;

    -- SPEC_N consecutive samples (sqrt(W)) as the event that carries them
    function wifi_event(x : spec_lines; freq : real; seq : positive) return rf_spectrum;

    constant WIFI_STREAMS : positive := 6;                          -- senders on the air at once, at one receiver
    type wifi_stream is record
        used   : boolean;
        start  : time;                                              -- when its block arrived
        blk    : spec_lines;                                        -- the block: samples, sqrt(W)
        pstart : time;                                              -- the block before it
        pblk   : spec_lines;
    end record;
    type wifi_stream_vector is array (0 to WIFI_STREAMS - 1) of wifi_stream;
    type wifi_rx_state is record
        s      : wifi_stream_vector;
        last   : spec_lines;                                        -- the pin's last value, as samples
        lost   : natural;                                           -- blocks that found no stream free
        strays : natural;                                           -- streams that ended without a silent event
    end record;
    function wifi_rx_init return wifi_rx_state;

    -- a new value at the receiver's pin at time t; lo: the receiver's carrier
    procedure wifi_rx_event(st : inout wifi_rx_state; pin : in rf_spectrum; lo : in real; t : in time);
    -- the air at the receiver's sampling instant t (sqrt(W)); active: something is on it
    procedure wifi_rx_sample(st : inout wifi_rx_state; t : in time; x : out iq_sample; active : out boolean);
end package;

package body wifi_air_pkg is
    constant QUIET : real := 1.0e-27;       -- W summed over a block: under this a block is silence (-240 dBm)

    function wifi_half_clock(ppm : real) return time is
    begin
        return 12.5 ns / (1.0 + ppm * 1.0e-6);
    end function;

    constant BAND : real := 2.0 * 8.28 / 20.0;                      -- the signal's width, of the sampling rate
    type square is array (wifi_taps'range, wifi_taps'range) of real;

    function band_sinc(x : real) return real is
    begin
        if abs(x) < 1.0e-9 then
            return BAND;
        end if;
        return sin(MATH_PI * BAND * x) / (MATH_PI * x);
    end function;

    -- of the correlation between the taps' samples, by Gauss and Jordan
    function inverted return square is
        variable a, b : square;
        variable f : real;
    begin
        for i in a'range(1) loop
            for j in a'range(2) loop
                a(i, j) := band_sinc(real(i - j));
                b(i, j) := 0.0;
            end loop;
            a(i, i) := a(i, i) + 1.0e-7;
            b(i, i) := 1.0;
        end loop;
        for i in a'range(1) loop                                    -- (positive definite: no pivoting)
            f := 1.0 / a(i, i);
            for j in a'range(2) loop
                a(i, j) := a(i, j) * f;
                b(i, j) := b(i, j) * f;
            end loop;
            for k in a'range(1) loop
                if k /= i then
                    f := a(k, i);
                    for j in a'range(2) loop
                        a(k, j) := a(k, j) - f * a(i, j);
                        b(k, j) := b(k, j) - f * b(i, j);
                    end loop;
                end if;
            end loop;
        end loop;
        return b;
    end function;
    constant INV : square := inverted;

    function wifi_taps_at(d : real) return wifi_taps is
        variable r : wifi_taps;
        variable h : wifi_taps := (others => 0.0);
    begin
        for j in r'range loop
            r(j) := band_sinc(real(j - WIFI_TAPS_BACK) - d);
        end loop;
        for i in h'range loop
            for j in r'range loop
                h(i) := h(i) + INV(i, j) * r(j);
            end loop;
        end loop;
        return h;
    end function;

    function wifi_channel_hz(channel : natural) return real is
    begin
        if channel = 14 then
            return 2484.0e6;
        elsif channel <= 13 then
            return 2407.0e6 + 5.0e6 * real(channel);
        end if;
        return 5000.0e6 + 5.0e6 * real(channel);
    end function;

    function wifi_dbm_w(dbm : real) return real is
    begin
        return 1.0e-3 * 10.0 ** (dbm / 10.0);
    end function;

    function wifi_w_dbm(w : real) return real is
    begin
        return 10.0 * log10(realmax(w, 1.0e-300) / 1.0e-3);
    end function;

    function wifi_event(x : spec_lines; freq : real; seq : positive) return rf_spectrum is
    begin
        return (h => time_to_lines(x), v => LINES_ZERO, freq => freq, df => WIFI_DF, seq => seq);
    end function;

    function wifi_rx_init return wifi_rx_state is
        variable st : wifi_rx_state;
    begin
        for k in st.s'range loop
            st.s(k) := (used => false, start => 0 fs, blk => LINES_ZERO, pstart => 0 fs, pblk => LINES_ZERO);
        end loop;
        st.last := LINES_ZERO;
        st.lost := 0;
        st.strays := 0;
        return st;
    end function;

    procedure wifi_rx_event(st : inout wifi_rx_state; pin : in rf_spectrum; lo : in real; t : in time) is
        variable cur, d : spec_lines := LINES_ZERO;
        variable r : rf_spectrum;
        variable same : boolean := true;
        variable alone : boolean := true;
        variable hit, free : integer := -1;
        variable dt : time;
    begin
        -- (every value is taken, whatever its marker: the arena's sums can come by the same marker twice)
        if pin.seq = 0 then
            return;                                                 -- a net never written
        end if;
        if not spec_is_silent(pin) then
            r := spec_regrid(pin, lo, 0.0);
            cur := lines_to_time(r.h);
        end if;
        for n in cur'range loop
            d(n) := (cur(n).i - st.last(n).i, cur(n).q - st.last(n).q);
            if d(n).i /= 0.0 or d(n).q /= 0.0 then
                same := false;
            end if;
        end loop;
        st.last := cur;

        -- whose block it is: the stream that had one 3.2 us ago, or at this very instant.  To the
        -- femtosecond: a sender's events are that far apart exactly, and two senders a hair apart may
        -- lie either side of a sampling instant.
        for k in st.s'range loop
            if st.s(k).used then
                dt := t - st.s(k).start;
                if dt > WIFI_T_EVENT then
                    st.s(k).used := false;                          -- over: nothing followed its last block
                    if lines_power(st.s(k).blk) > QUIET then
                        st.strays := st.strays + 1;                 -- ... which was not a silent one
                    end if;
                elsif dt = 0 fs or dt = WIFI_T_EVENT then
                    if hit < 0 then
                        hit := k;
                    end if;
                end if;
            end if;
        end loop;
        for k in st.s'range loop
            if not st.s(k).used then
                if free < 0 then
                    free := k;
                end if;
            elsif k /= hit then
                alone := false;
            end if;
        end loop;

        if hit >= 0 then
            if t > st.s(hit).start then
                st.s(hit).pblk := st.s(hit).blk;
                st.s(hit).pstart := st.s(hit).start;
                st.s(hit).start := t;
            end if;
            if alone then
                st.s(hit).blk := cur;                               -- nobody else on the air: the sum is this block
            else
                for n in d'range loop
                    st.s(hit).blk(n) := (st.s(hit).blk(n).i + d(n).i, st.s(hit).blk(n).q + d(n).q);
                end loop;
            end if;
        elsif not same then
            if free < 0 then
                st.lost := st.lost + 1;
            else
                st.s(free) := (used => true, start => t, blk => d, pstart => t - WIFI_T_EVENT, pblk => LINES_ZERO);
            end if;
        end if;
    end procedure;

    procedure wifi_rx_sample(st : inout wifi_rx_state; t : in time; x : out iq_sample; active : out boolean) is
        variable acc : iq_sample := IQ_ZERO;
        variable any : boolean := false;
        variable idx : integer;
    begin
        for k in st.s'range loop
            if st.s(k).used then
                if t > st.s(k).start then
                    -- instants after the block arrived, up to and with the one 3.2 us later
                    idx := (t - st.s(k).start - 1 fs) / WIFI_TS;
                    if idx < SPEC_N then
                        acc := (acc.i + st.s(k).blk(idx).i, acc.q + st.s(k).blk(idx).q);
                        any := true;
                    else
                        st.s(k).used := false;                      -- over: nothing followed its last block
                        if lines_power(st.s(k).blk) > QUIET then
                            st.strays := st.strays + 1;
                        end if;
                    end if;
                elsif t > st.s(k).pstart then
                    idx := (t - st.s(k).pstart - 1 fs) / WIFI_TS;
                    if idx < SPEC_N then
                        acc := (acc.i + st.s(k).pblk(idx).i, acc.q + st.s(k).pblk(idx).q);
                        any := true;
                    end if;
                end if;
            end if;
        end loop;
        x := acc;
        active := any;
    end procedure;
end package body;
