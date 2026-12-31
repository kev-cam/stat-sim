-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- wifi_tester: a station in the Wi-Fi arena that answers.  Where ../wifi_air_tester.vhd plays samples made
-- beforehand, this one has its radio and the hurried part of its MAC in wifi_station.cpp and its mind in a
-- Python script (wifi_tester.py).  This file is the antenna's side: it reads the air at every sampling
-- instant and puts out the blocks of 64 samples the station hands it.  Instants are those of the modems'
-- converters: m is at 25 ns + m x 50 ns.
package wifi_station_pkg is
    impure function wt_open(name : string; nf_db, hz : real) return real;
    -- the sample of instant m; what to do at instant m + 1: 0 nothing, 1 send a block, 2 fall silent, 3 end the run
    impure function wt_tick(h, m, i, q : real) return real;
    procedure wt_block(h : in real; iq : inout real_vector);
    -- after wt_tick of instant m: the instant before which it puts out nothing new, whatever it hears
    impure function wt_quiet(h, m : real) return real;
    attribute foreign : string;
    attribute foreign of wt_open  : function is "VHPIDIRECT wt_open";
    attribute foreign of wt_tick  : function is "VHPIDIRECT wt_tick";
    attribute foreign of wt_block : procedure is "VHPIDIRECT wt_block";
    attribute foreign of wt_quiet : function is "VHPIDIRECT wt_quiet";
end package;

-- (never run: the attributes bind the names to libwifi_station.so)
package body wifi_station_pkg is
    impure function wt_open(name : string; nf_db, hz : real) return real is
    begin
        return -1.0;
    end function;
    impure function wt_tick(h, m, i, q : real) return real is
    begin
        return 0.0;
    end function;
    procedure wt_block(h : in real; iq : inout real_vector) is
    begin
        null;
    end procedure;
    impure function wt_quiet(h, m : real) return real is
    begin
        return 0.0;
    end function;
end package body;

library ieee;
use ieee.std_logic_1164.all;
use ieee.math_real.all;
library sv2vhdl;
library rf;
use rf.iq_pkg.all;
use work.rf_spectrum_pkg.all;
use work.wifi_air_pkg.all;
use work.wifi_station_pkg.all;

entity wifi_tester is
    generic (
        NAME      : string := "tester";          -- its script listens at NAME.sock
        frequency : real := 2.437e9;
        nf_db     : real := 5.0;                 -- its receiver's noise figure
        run_time  : time := 1 ms
    );
    port (
        ant : inout std_logic
    );
end entity;

architecture live of wifi_tester is
    constant PHASE : time := 25 ns;
    signal pin_in, pin_out : rf_spectrum := spec_silent(1);
begin
    pin_watch: process (ant'other)
        variable s : rf_spectrum;
    begin
        s := ant'other;
        pin_in <= s;
    end process;

    pin_drive: process (pin_out)
        variable s : rf_spectrum;
    begin
        s := pin_out;
        ant'driver := s;
    end process;

    main: process
        variable st : wifi_rx_state := wifi_rx_init;
        variable h, act : real := 0.0;
        variable m : natural := 0;
        variable t_tick : time;
        variable iq : real_vector(0 to 2 * SPEC_N - 1);
        variable blk : spec_lines;
        variable seq : positive := 1;
        variable x : iq_sample;
        variable active : boolean;
        variable promiser : integer;
    begin
        wait for 1 ns;                           -- (the resolver plugin's run ends before this)
        promiser := sv2vhdl.arena_pkg.arena_promiser;
        h := wt_open(NAME, nf_db, frequency);
        loop
            t_tick := PHASE + m * WIFI_TS;
            while now < t_tick loop
                wait on pin_in for t_tick - now;
                if pin_in'event then
                    wifi_rx_event(st, pin_in, frequency, now);
                end if;
            end loop;
            if act = 1.0 then
                wt_block(h, iq);
                for k in blk'range loop
                    blk(k) := (iq(2 * k), iq(2 * k + 1));
                end loop;
                seq := seq + 1;
                pin_out <= wifi_event(blk, frequency, seq);
            elsif act = 2.0 then
                seq := seq + 1;
                pin_out <= spec_silent(seq);
            end if;
            wifi_rx_sample(st, t_tick, x, active);
            if not active then
                x := (0.0, 0.0);
            end if;
            act := wt_tick(h, real(m), x.i, x.q);
            sv2vhdl.arena_pkg.arena_promise(promiser, PHASE + integer(wt_quiet(h, real(m))) * WIFI_TS);
            m := m + 1;
            exit when act = 3.0 or t_tick >= run_time;
        end loop;
        assert act = 3.0 report "wifi_tester: the run's time is up before the script is done" severity warning;
        wait for 1 us;
        std.env.finish;
    end process;
end architecture;
