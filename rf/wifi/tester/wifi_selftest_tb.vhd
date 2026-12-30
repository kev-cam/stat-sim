-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- wifi_selftest: the tester before a second station of its own kind, a device that ought to pass.
-- Run through selftest.py.
library ieee;
    use ieee.std_logic_1164.all;
use work.rf_spectrum_pkg.all;
use work.wifi_air_pkg.all;

entity wifi_selftest is
    generic (
        channel  : natural := 6;
        metres   : real := 10.0;
        run_time : time := 200 ms
    );
end entity;

architecture bench of wifi_selftest is
    constant FREQ : real := wifi_channel_hz(channel);
    signal air, feed_t, feed_d : std_logic;
    signal pos_t : rf_position := (0.0, 0.0, 0.0);
    signal pos_d : rf_position := (metres, 0.0, 0.0);
begin
    tester : entity work.wifi_tester
      generic map (NAME => "tester", frequency => FREQ, run_time => run_time)
      port map (ant => feed_t);
    ant_t : entity work.rf_spec_antenna_wifi
      generic map (frequency => FREQ, gain_dbi => 0.0)
      port map (feed => feed_t, air => air, position => pos_t);
    device : entity work.wifi_tester
      generic map (NAME => "device", frequency => FREQ, run_time => run_time)
      port map (ant => feed_d);
    ant_d : entity work.rf_spec_antenna_wifi
      generic map (frequency => FREQ, gain_dbi => 0.0)
      port map (feed => feed_d, air => air, position => pos_d);
end architecture;
