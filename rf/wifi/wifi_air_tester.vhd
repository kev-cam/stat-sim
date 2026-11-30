-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- wifi_air_tester: the reference's station in the Wi-Fi arena: an ideal radio that puts on the air the
-- samples it is given and writes down what its antenna hears.  The frames are made beforehand by
-- wifi_phy.py and what is heard is decoded by it afterwards; the station itself knows nothing of
-- 802.11.
--
--   TX_FILE   "<clock> <re> <im>": a sample to send at that clock of the 40 MHz the modems run on (even
--             clocks, ascending), in sqrt(W) at the antenna's feed.  Samples at consecutive even clocks
--             are one transmission.
--   RX_FILE   "<clock> <re> <im>": the air at the antenna at that clock, sqrt(W); written while there
--             is something on it.  Lines that start with # are remarks.
--
-- Its sampling instants are those of the modems' converters: clock c is at (c + 1) x 25 ns.  Each block
-- of 64 samples goes out when its first sample is due (the station has them all beforehand), so what it
-- sends is on the air with no delay of its own.
library ieee;
use ieee.std_logic_1164.all;
use ieee.math_real.all;
library std;
use std.textio.all;
library rf;
use rf.iq_pkg.all;
use work.rf_spectrum_pkg.all;
use work.wifi_air_pkg.all;

entity wifi_air_tester is
    generic (
        TX_FILE   : string := "tester.tx";
        RX_FILE   : string := "tester.rx";
        frequency : real := 2.437e9;
        run_time  : time := 1 ms;
        floor_w   : real := 1.0e-24              -- a sample under this power is not written
    );
    port (
        ant : inout std_logic
    );
end entity;

architecture ideal of wifi_air_tester is
    constant PHASE : time := 25 ns;              -- of clock 0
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

    main: process
        file ftx : text;
        file frx : text open write_mode is RX_FILE;
        variable status : file_open_status;
        variable l : line;
        variable st : wifi_rx_state := wifi_rx_init;
        variable m : natural := 0;               -- sampling instant: clock 2 m
        variable t_tick : time;
        -- sending
        variable at_end, have : boolean := false;
        variable nx_clk : integer := 0;
        variable nx_re, nx_im : real := 0.0;
        variable in_tx : boolean := false;
        variable due : natural := 0;             -- instant of the next block, or of the silence that ends the transmission
        variable blk : spec_lines;
        variable any : boolean;
        variable seq : natural := 1;
        variable late : natural := 0;
        -- hearing
        variable x : iq_sample;
        variable active : boolean;
        variable heard : natural := 0;

        procedure fetch is
        begin
            while not have and not at_end loop
                if endfile(ftx) then
                    at_end := true;
                else
                    readline(ftx, l);
                    if l'length > 0 and l(l'low) /= '#' then
                        read(l, nx_clk);
                        read(l, nx_re);
                        read(l, nx_im);
                        have := true;
                    end if;
                end if;
            end loop;
        end procedure;
    begin
        file_open(status, ftx, TX_FILE, read_mode);
        at_end := status /= open_ok;
        loop
            t_tick := PHASE + m * WIFI_TS;
            -- to the instant, taking what arrives at the pin on the way
            while now < t_tick loop
                wait on pin_in for t_tick - now;
                if pin_in'event then
                    wifi_rx_event(st, pin_in, frequency, now);
                end if;
            end loop;

            -- send: the block that starts here
            if not in_tx or m = due then
                fetch;
                while have and nx_clk < 2 * m loop           -- its time has passed
                    late := late + 1;
                    have := false;
                    fetch;
                end loop;
                blk := LINES_ZERO;
                any := false;
                while have and nx_clk < 2 * (m + SPEC_N) and (in_tx or any or nx_clk = 2 * m) loop
                    blk((nx_clk - 2 * m) / 2) := (nx_re, nx_im);
                    any := true;
                    have := false;
                    fetch;
                end loop;
                if any then
                    seq := seq + 1;
                    pin_out <= wifi_event(blk, frequency, seq);
                    in_tx := true;
                    due := m + SPEC_N;
                elsif in_tx then
                    seq := seq + 1;
                    pin_out <= spec_silent(seq);
                    in_tx := false;
                end if;
            end if;

            -- hear
            wifi_rx_sample(st, t_tick, x, active);
            if active and x.i * x.i + x.q * x.q > floor_w then
                write(l, integer'image(2 * m) & " " & real'image(x.i) & " " & real'image(x.q));
                writeline(frx, l);
                heard := heard + 1;
            end if;

            m := m + 1;
            exit when t_tick >= run_time;
        end loop;
        write(l, string'("# samples heard ") & integer'image(heard) & ", sent late " & integer'image(late)
                 & ", blocks without a stream " & integer'image(st.lost) & ", streams not closed " & integer'image(st.strays));
        writeline(frx, l);
        wait;
    end process;
end architecture;
