-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- wifi_air_check: up to five ideal stations (wifi_air_tester) in the Wi-Fi arena, each sending what
-- its file a<k>.tx says and writing what it hears to a<k>.rx.  wifi_air_check.py makes the files, puts
-- the stations where the paths differ and the transmissions overlap, and compares every sample heard
-- with what free space gives: each sender's samples, scaled and turned by its path and delayed by it.
--
-- only: -1 everything in this simulation; k: station k alone (federated across the arena).
library ieee;
use ieee.std_logic_1164.all;
use ieee.math_real.all;
use work.rf_spectrum_pkg.all;
use work.wifi_air_pkg.all;

entity wifi_air_check is
    generic (
        n          : natural := 3;               -- stations, 1 to 5
        only       : integer := -1;
        x0, x1, x2, x3, x4 : real := 0.0;
        y0, y1, y2, y3, y4 : real := 0.0;
        ch0, ch1, ch2, ch3, ch4 : natural := 6;
        run_time   : time := 1 ms
    );
end entity;

architecture bench of wifi_air_check is
    constant XS : real_vector(0 to 4) := (x0, x1, x2, x3, x4);
    constant YS : real_vector(0 to 4) := (y0, y1, y2, y3, y4);
    type nat5 is array (0 to 4) of natural;
    constant CH : nat5 := (ch0, ch1, ch2, ch3, ch4);
    function lowest return integer is
    begin
        if only >= 0 then
            return only;
        end if;
        return 0;
    end function;
    function highest return integer is
    begin
        if only >= 0 then
            return only;
        end if;
        return n - 1;
    end function;
    -- RF nets (declared here, not in the generate: an nvc without nvc_vhpi_get_port_map_nets takes a
    -- signal declared in a generate for one net whatever the iteration; with it, either way will do)
    signal air : std_logic;
    signal feed : std_logic_vector(0 to 4);
begin
    stations : for k in lowest to highest generate
        signal pos : rf_position := (XS(k), YS(k), 0.0);
    begin
        sta : entity work.wifi_air_tester
          generic map (TX_FILE => "a" & integer'image(k) & ".tx", RX_FILE => "a" & integer'image(k) & ".rx",
                       frequency => wifi_channel_hz(CH(k)), run_time => run_time, floor_w => 0.0)
          port map (ant => feed(k));
        ant : entity work.rf_spec_antenna_wifi
          generic map (frequency => wifi_channel_hz(CH(k)))
          port map (feed => feed(k), air => air, position => pos);
    end generate;
end architecture;
