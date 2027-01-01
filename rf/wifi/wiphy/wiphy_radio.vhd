-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- wiphy_radio: what stands between bladeRF-wiphy's modem and its antenna on a bladeRF 2.0 micro, the
-- AD9361, as the model of rf/ad9361 has it, for a stream of samples in the Wi-Fi stations' arena.
--
--   sending    each DAC word of the modem (12 bits, 20 a microsecond on its 40 MHz clock) goes through
--              ad9361_tx_sample (attenuator, compression, carrier leakage, noise, LO phase noise) and,
--              turned by the station's carrier error, into a block of 64; the block is put on the pin
--              as one event when its last sample is in.  What the modem sends is therefore on the air
--              63 samples (3.15 us) after its DAC; a transmission ends with a silent event.
--   receiving  at every second clock the air at the pin (wifi_air_pkg: every sender in its own time)
--              is turned back by the carrier error and goes through ad9361_rx_sample (noise figure,
--              compression, quadrature errors, gain, the 12-bit ADC and its clipping) to the modem.
--   gain       gain_mode 0: rx_gain_db, fixed.  1: the chip model's slow attack.  2: its fast attack,
--              which waits at full gain for a burst, settles on it in steps of 16 samples and lets go
--              when it is over (the logic of ad9361_spectral_pkg, on the stream).
--              gain_lock is the pulse the bladeRF's top level makes for the modem from the chip's
--              gain-lock output (bladerf-wlan.vhd: a synchroniser and an edge detector on CTRL_OUT 0):
--              one clock, lock_delay clocks after the fast attack has settled on a burst.  The modem
--              starts its acquisition afresh on it.  With the other gain modes it stays low.
--              dig_gain_db scales the ADC's words on their way to the modem (and clips them to 12 bits
--              again).  It moves the level the modem sees without moving the signal against the noise:
--              a knob for finding out which of the two ends a link, not a setting of the board.  The
--              gain control goes on working on the ADC's own words, so it is for a fixed gain, or for
--              signals that leave the fast attack at full gain.
--              The fast attack's levels and steps are the chip model's own assumptions (ad9361.py MODEL:
--              the data sheet has them as plots).  The modem's own requests for gain (some 15 a frame
--              at -60 dBm) are left open, as the board leaves them.
--
-- The chip's analog filters are left out: the spectral model applies them to a symbol that repeats, and
-- a stream has none.  Set for a 20 MHz channel, the model's would take 0.2 dB off the outermost
-- subcarriers on the way out and 0.6 dB on the way in.  The transmitter is silent between
-- transmissions (no carrier leakage or noise then), and a station does not hear itself.
--
-- The reference error xo_ppm moves the carrier and, as one crystal makes both, the sampling clock: `clock` has to run with that
-- error (wifi_half_clock).  The air has 20 MS/s exactly, so the samples are brought to that on the way out and back to the
-- clock's on the way in, each between its neighbours (wifi_taps_at).  That takes 0.2 us more each way.  Without an error there is
-- none of it.
--
-- LOG: "T <clock> <i> <q>" for every DAC word, "P <clock> <dBm> <samples>" at the end of a transmission
-- (its mean level at the pin), "G <clock> <dB>" when the receive gain changes, and a remark at the end.
library sv2vhdl;
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use ieee.math_real.all;
library std;
use std.textio.all;
library rf;
use rf.rf_signal_pkg.all;
use rf.iq_pkg.all;
use work.rf_spectrum_pkg.all;
use work.ad9361_pkg.all;
use work.wifi_air_pkg.all;

entity wiphy_radio is
    generic (
        LOG         : string := "sta0.air.log";
        seed        : positive := 1;
        frequency   : real := 2.437e9;           -- the channel's centre, on the arena's raster
        xo_ppm      : real := 0.0;               -- reference error: the carrier is off by this, both ways
        tx_atten_db : real := 0.0;
        gain_mode   : natural := 2;              -- 0 manual, 1 slow attack, 2 fast attack
        rx_gain_db  : real := 73.0;              -- the manual gain
        dig_gain_db : real := 0.0;               -- an experiment's knob: gain after the ADC (see above)
        lock_pulse  : boolean := true;           -- gain_lock pulses (false: it stays low)
        lock_delay  : positive := 3;             -- clocks from the lock to the pulse: the board's synchroniser and edge detector
        RUN_CLOCKS  : natural := 0;              -- the remark is written at this clock
        debug       : boolean := false           -- LOG also has "E <time> seq <n> <dBm>": every value at the pin
    );
    port (
        clock     : in  std_logic;
        clk_n     : in  natural;
        dac_i     : in  signed(15 downto 0);
        dac_q     : in  signed(15 downto 0);
        dac_valid : in  std_logic;
        adc_i     : out signed(15 downto 0) := (others => '0');
        adc_q     : out signed(15 downto 0) := (others => '0');
        adc_valid : out std_logic := '0';
        gain_lock : out std_logic := '0';
        gain_now  : out real := 0.0;             -- the receive gain, dB
        ant       : inout std_logic
    );
end entity;

architecture ad9361_stream of wiphy_radio is
    constant DF_LO : real := frequency * xo_ppm * 1.0e-6;       -- carrier error, Hz
    constant OFF   : boolean := xo_ppm /= 0.0;
    constant TS    : time := 4 * wifi_half_clock(xo_ppm);       -- between two samples of ours
    constant RATE  : real := real(WIFI_TS / 1 fs) / real(TS / 1 fs);     -- samples of ours to one of the air's
    constant RING  : natural := 64;
    type iq_ring is array (0 to RING - 1) of iq_sample;
    signal pin_in, pin_out : rf_spectrum := spec_silent(1);
begin
    pin_watch: process (ant'other)
        variable s : rf_spectrum;
    begin
        s := ant'other;
        pin_in <= s;
    end process;

    -- (ant'driver cannot be assigned in a subprogram)
    pin_drive: process (pin_out)
        variable s : rf_spectrum;
    begin
        s := pin_out;
        ant'driver := s;
    end process;

    chip: process (clock, pin_in)
        type fast_state is (FAST_SEARCH, FAST_SETTLE, FAST_LOCKED);
        file fl : text open write_mode is LOG;
        variable l : line;
        variable started : boolean := false;
        variable cfg, cfgv : ad9361_config := ad9361_default_config;
        variable st_tx : ad9361_state := ad9361_init_state(seed);
        variable st_rx : ad9361_state := ad9361_init_state(seed + 7919);
        variable rxs : wifi_rx_state := wifi_rx_init;
        variable th, cs, sn : real := 0.0;
        -- sending
        variable tx_on, filled : boolean := false;
        variable blk0 : integer := 0;                -- clock of the first sample of the block being gathered
        variable blk : spec_lines := LINES_ZERO;
        variable seq : natural := 1;
        variable y : rf_signal;
        variable idx : integer;
        variable sent : natural := 0;
        variable p_acc : real := 0.0;                -- this transmission: sum of |sample|^2 at the pin, W
        variable p_n : natural := 0;
        -- receiving
        variable x, c, cm : iq_sample;
        constant DIG : real := 10.0 ** (dig_gain_db / 20.0);
        variable active : boolean;
        variable gain, shown : real := 0.0;
        variable fast : fast_state := FAST_SEARCH;
        variable settle, lost, nsamp, acc_n : natural := 0;
        variable acc, slow_acc, p : real := 0.0;
        variable clip, done : boolean := false;
        variable was_locked : boolean := false;
        variable lock_sr : std_logic_vector(0 to 7) := (others => '0');     -- the pulse on its way
        variable locks : natural := 0;
        constant PERIOD : natural := integer(round(AD9361_AGC_PERIOD * WIFI_FS));
        variable promiser : integer := -1;
        -- with a clock that is off: our samples and the air's, in rings
        variable ours, airs : iq_ring := (others => IQ_ZERO);
        variable t0, due : time := 0 ns;             -- of a transmission's first sample; of the event that is on its way
        variable n_ours, n_valid, n_air, first : integer := 0;       -- last of ours, last that the modem gave, next of the air's
        variable m_air : natural := 0;               -- next instant of the air's to be read
        variable at : integer;
        variable u : real;
        type fraction is record
            d : real;
            h : wifi_taps;
        end record;
        variable fr_tx, fr_rx : fraction := (d => -1.0, h => (others => 0.0));

        procedure between(r : in iq_ring; n : in integer; d : in real; f : inout fraction; v : out iq_sample) is
            variable a : iq_sample := IQ_ZERO;
            variable s : iq_sample;
        begin
            if abs(d - f.d) > 2.0e-4 then
                f := (d => d, h => wifi_taps_at(d));
            end if;
            for j in f.h'range loop
                s := r((n - WIFI_TAPS_BACK + j) mod RING);
                a := (a.i + f.h(j) * s.i, a.q + f.h(j) * s.q);
            end loop;
            v := a;
        end procedure;

        -- the event of the block that is being gathered goes out then
        impure function block_due return time is
        begin
            return t0 + (first + SPEC_N - 1 + WIFI_TAPS_AHEAD) * WIFI_TS + 1 ns;
        end function;

        -- one settling step from a measured sub-block; true when it needed no more than 1 dB
        impure function adjust(p : real; clipped : boolean) return boolean is
        begin
            if clipped then
                gain := ad9361_rx_gain_legal(frequency, gain - AD9361_FAST_CLIP_STEP);
                return false;
            end if;
            gain := ad9361_rx_gain_legal(frequency, gain - (p - AD9361_FAST_TARGET));
            return abs(p - AD9361_FAST_TARGET) < 1.0;
        end function;
    begin
        if not started then
            started := true;
            cfg.rx_lo := frequency;
            cfg.tx_lo := frequency;
            cfg.sample_rate := WIFI_FS;
            cfg.rx_rf_bw := 20.0e6;
            cfg.tx_rf_bw := 20.0e6;
            cfg.tx_atten_db := tx_atten_db;
            cfg.xo_ppm := 0.0;                       -- the error is put in the samples here
            cfg.ensm := ENSM_FDD;
            if gain_mode = 0 then
                cfg.gain_mode := AGC_MANUAL;
                gain := ad9361_rx_gain_legal(frequency, rx_gain_db);
            elsif gain_mode = 1 then
                cfg.gain_mode := AGC_SLOW_ATTACK;
                gain := ad9361_rx_gain_max(frequency);
            else
                cfg.gain_mode := AGC_FAST_ATTACK;
                gain := ad9361_rx_gain_max(frequency);
            end if;
            shown := gain;
            write(l, string'("G 0 ") & real'image(gain));
            writeline(fl, l);
            write(l, string'("# full-scale tone ") & real'image(ad9361_tx_full_scale_dbm(cfg)) & " dBm, noise floor "
                     & real'image(ad9361_rx_noise_floor_dbm(cfg)) & " dBm, carrier error " & real'image(DF_LO) & " Hz");
            writeline(fl, l);
        end if;

        if pin_in'event then
            if debug then
                write(l, string'("E ") & time'image(now) & " seq " & integer'image(pin_in.seq) & " "
                         & real'image(wifi_w_dbm(spec_power(pin_in))) & " dBm");
                writeline(fl, l);
            end if;
            wifi_rx_event(rxs, pin_in, frequency, now);
        end if;

        if rising_edge(clock) then
            th := 2.0 * MATH_PI * ((DF_LO * real(clk_n) * 25.0e-9) mod 1.0);
            cs := cos(th);
            sn := sin(th);

            -- the transmitter
            if OFF then
                if dac_valid = '1' and not tx_on then
                    tx_on := true;
                    blk0 := clk_n;
                    t0 := now;
                    ours := (others => IQ_ZERO);
                    n_air := 0;
                    first := 0;
                end if;
                if tx_on and (clk_n - blk0) mod 2 = 0 then
                    n_ours := (clk_n - blk0) / 2;
                    if dac_valid = '1' then
                        n_valid := n_ours;
                        ad9361_tx_sample(cfg, st_tx, (i => real(to_integer(dac_i)) * 16.0, q => real(to_integer(dac_q)) * 16.0), y);
                        ours(n_ours mod RING) := (y.eh_re * cs - y.eh_im * sn, y.eh_re * sn + y.eh_im * cs);
                        sent := sent + 1;
                        p_acc := p_acc + y.eh_re * y.eh_re + y.eh_im * y.eh_im;
                        p_n := p_n + 1;
                        write(l, string'("T ") & integer'image(clk_n) & " " & integer'image(to_integer(dac_i)) & " "
                                 & integer'image(to_integer(dac_q)));
                        writeline(fl, l);
                    else
                        ours(n_ours mod RING) := IQ_ZERO;
                    end if;
                    while tx_on loop
                        u := real(n_air) * RATE;
                        at := integer(floor(u));
                        exit when at + WIFI_TAPS_AHEAD > n_ours;
                        if n_air = first then
                            filled := n_valid >= at - WIFI_TAPS_AHEAD;
                        end if;
                        between(ours, at, u - floor(u), fr_tx, blk(n_air - first));
                        n_air := n_air + 1;
                        if n_air = first + SPEC_N then
                            due := block_due;
                            seq := seq + 1;
                            if filled then
                                pin_out <= transport wifi_event(blk, frequency, seq) after due - now;
                            else
                                pin_out <= transport spec_silent(seq) after due - now;
                                tx_on := false;
                                if p_n > 0 then
                                    write(l, string'("P ") & integer'image(clk_n) & " " & real'image(wifi_w_dbm(p_acc / real(p_n))) & " "
                                             & integer'image(p_n));
                                    writeline(fl, l);
                                end if;
                                p_acc := 0.0;
                                p_n := 0;
                            end if;
                            first := n_air;
                        end if;
                    end loop;
                end if;
            elsif dac_valid = '1' then
                if not tx_on then
                    tx_on := true;
                    blk0 := clk_n;
                    blk := LINES_ZERO;
                    filled := false;
                end if;
                idx := (clk_n - blk0) / 2;
                if idx >= 0 and idx < SPEC_N then
                    ad9361_tx_sample(cfg, st_tx, (i => real(to_integer(dac_i)) * 16.0, q => real(to_integer(dac_q)) * 16.0), y);
                    blk(idx) := (y.eh_re * cs - y.eh_im * sn, y.eh_re * sn + y.eh_im * cs);
                    filled := true;
                    sent := sent + 1;
                    p_acc := p_acc + y.eh_re * y.eh_re + y.eh_im * y.eh_im;
                    p_n := p_n + 1;
                end if;
                write(l, string'("T ") & integer'image(clk_n) & " " & integer'image(to_integer(dac_i)) & " "
                         & integer'image(to_integer(dac_q)));
                writeline(fl, l);
            end if;
            if not OFF and tx_on and clk_n >= blk0 + 2 * (SPEC_N - 1) then       -- the block's last sample is in
                seq := seq + 1;
                if filled then
                    pin_out <= wifi_event(blk, frequency, seq);
                else
                    pin_out <= spec_silent(seq);                     -- a block with nothing in it: the end
                    tx_on := false;
                    if p_n > 0 then
                        write(l, string'("P ") & integer'image(clk_n) & " " & real'image(wifi_w_dbm(p_acc / real(p_n))) & " "
                                 & integer'image(p_n));
                        writeline(fl, l);
                    end if;
                    p_acc := 0.0;
                    p_n := 0;
                end if;
                blk0 := blk0 + 2 * SPEC_N;
                blk := LINES_ZERO;
                filled := false;
            end if;

            -- nothing goes out before the block being gathered is full; one not begun yet takes as long
            if promiser < 0 and now > 1 ns then      -- (the resolver plugin's run ends before this)
                promiser := sv2vhdl.arena_pkg.arena_promiser;
            end if;
            if promiser < 0 then
                null;
            elsif OFF and due > now then             -- an event is on its way already
                sv2vhdl.arena_pkg.arena_promise(promiser, due);
            elsif OFF and tx_on then
                sv2vhdl.arena_pkg.arena_promise(promiser, block_due);
            elsif tx_on then
                sv2vhdl.arena_pkg.arena_promise(promiser, now + (blk0 + 2 * (SPEC_N - 1) - clk_n) * 25 ns);
            else
                sv2vhdl.arena_pkg.arena_promise(promiser, now + 2 * (SPEC_N - 1) * 25 ns);
            end if;

            -- the receiver
            if clk_n mod 2 = 0 then
                if OFF then
                    while 25 ns + m_air * WIFI_TS <= now loop
                        wifi_rx_sample(rxs, 25 ns + m_air * WIFI_TS, airs(m_air mod RING), active);
                        m_air := m_air + 1;
                    end loop;
                    u := real((now - 25 ns) / 1 fs) / real(WIFI_TS / 1 fs) - real(WIFI_TAPS_AHEAD);
                    between(airs, integer(floor(u)), u - floor(u), fr_rx, x);
                else
                    wifi_rx_sample(rxs, now, x, active);
                end if;
                cfgv := cfg;
                cfgv.rx_gain_db := gain;
                ad9361_rx_sample(cfgv, st_rx, (eh_re => x.i * cs + x.q * sn, eh_im => x.q * cs - x.i * sn,
                                               ev_re => 0.0, ev_im => 0.0, freq => frequency), 0.0, c);
                cm := c;
                if dig_gain_db /= 0.0 then
                    cm := (i => realmax(-2048.0, realmin(2047.0, round(c.i * DIG))),
                           q => realmax(-2048.0, realmin(2047.0, round(c.q * DIG))));
                end if;
                adc_i <= to_signed(integer(cm.i), 16);
                adc_q <= to_signed(integer(cm.q), 16);
                adc_valid <= '1';

                -- gain control, on the ADC's words
                if nsamp mod AD9361_FAST_BLOCK = 0 then
                    acc := 0.0;
                    clip := false;
                end if;
                acc := acc + c.i * c.i + c.q * c.q;
                clip := clip or abs(c.i) >= 2047.0 or abs(c.q) >= 2047.0;
                if gain_mode = 1 then
                    slow_acc := slow_acc + c.i * c.i + c.q * c.q;
                    acc_n := acc_n + 1;
                    if acc_n >= PERIOD then
                        cfgv.rx_gain_db := gain;
                        gain := ad9361_agc_slow(cfgv, 10.0 * log10(realmax(slow_acc / real(PERIOD) / 2048.0 ** 2, 1.0e-12)));
                        slow_acc := 0.0;
                        acc_n := 0;
                    end if;
                elsif gain_mode = 2 and nsamp mod AD9361_FAST_BLOCK = AD9361_FAST_BLOCK - 1 then
                    p := 10.0 * log10(realmax(acc / real(AD9361_FAST_BLOCK) / 2048.0 ** 2, 1.0e-12));
                    case fast is
                        when FAST_SEARCH =>
                            if p > AD9361_FAST_DETECT or clip then
                                fast := FAST_SETTLE;
                                settle := 0;
                                if adjust(p, clip) then
                                    fast := FAST_LOCKED;
                                    lost := 0;
                                end if;
                            end if;
                        when FAST_SETTLE =>
                            settle := settle + 1;
                            done := adjust(p, clip);
                            if done or settle >= AD9361_FAST_SETTLE_ITERATIONS then
                                fast := FAST_LOCKED;
                                lost := 0;
                            end if;
                        when FAST_LOCKED =>
                            if clip or p > AD9361_FAST_TARGET + AD9361_FAST_STRONGER then
                                fast := FAST_SETTLE;
                                settle := 0;
                                lost := 0;
                                if adjust(p, clip) then
                                    fast := FAST_LOCKED;
                                end if;
                            elsif p < AD9361_FAST_TARGET - AD9361_FAST_LOST then
                                lost := lost + 1;
                                if lost >= AD9361_FAST_LOST_BLOCKS then
                                    fast := FAST_SEARCH;
                                    lost := 0;
                                    gain := ad9361_rx_gain_max(frequency);
                                end if;
                            else
                                lost := 0;
                            end if;
                    end case;
                end if;
                nsamp := nsamp + 1;
                if fast = FAST_LOCKED and not was_locked and lock_pulse and gain_mode = 2 then
                    lock_sr(0) := '1';
                    locks := locks + 1;
                end if;
                was_locked := fast = FAST_LOCKED;
                if gain /= shown then
                    shown := gain;
                    write(l, string'("G ") & integer'image(clk_n) & " " & real'image(gain));
                    writeline(fl, l);
                end if;
            else
                adc_valid <= '0';
            end if;

            gain_lock <= lock_sr(lock_delay - 1);
            gain_now <= gain;
            lock_sr := '0' & lock_sr(0 to 6);

            if RUN_CLOCKS > 0 and clk_n = RUN_CLOCKS - 1 then
                write(l, string'("# DAC words sent ") & integer'image(sent) & ", gain locks " & integer'image(locks)
                         & ", blocks without a stream " & integer'image(rxs.lost)
                         & ", streams not closed " & integer'image(rxs.strays));
                writeline(fl, l);
            end if;
        end if;
    end process;
end architecture;
