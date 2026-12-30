-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- openwifi_tester: openwifi in the arena, some metres from a tester that answers (../tester/wifi_tester.vhd).
-- Run through openwifi_tester.py.
library ieee;
    use ieee.std_logic_1164.all;
use work.rf_spectrum_pkg.all;
use work.wifi_air_pkg.all;

entity openwifi_tester is
    generic (
        channel  : natural := 6;
        metres   : real := 10.0;
        ppm      : real := 0.0;                  -- openwifi's reference error
        limit_us : natural := 200000
    );
end entity;

architecture bench of openwifi_tester is
    constant FREQ : real := wifi_channel_hz(channel);
    signal air, feed_t, feed_d : std_logic;
    signal pos_t : rf_position := (0.0, 0.0, 0.0);
    signal pos_d : rf_position := (metres, 0.0, 0.0);
begin
    tester : entity work.wifi_tester
      generic map (NAME => "tester", frequency => FREQ, run_time => limit_us * 1 us)
      port map (ant => feed_t);
    ant_t : entity work.rf_spec_antenna_wifi
      generic map (frequency => FREQ, gain_dbi => 0.0)
      port map (feed => feed_t, air => air, position => pos_t);
    device : entity work.openwifi_station
      generic map (NAME => "device", frequency => FREQ, xo_ppm => ppm)
      port map (ant => feed_d);
    ant_d : entity work.rf_spec_antenna_wifi
      generic map (frequency => FREQ, gain_dbi => 0.0)
      port map (feed => feed_d, air => air, position => pos_d);
end architecture;
