-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- pair: openwifi and bladeRF-wiphy on the air together, and the tester's radio between them, which only listens.
-- Run through pair.py.
library ieee;
    use ieee.std_logic_1164.all;
use work.rf_spectrum_pkg.all;
use work.wifi_air_pkg.all;

entity pair is
    generic (
        channel  : natural := 6;
        metres   : real := 10.0;
        ppm      : real := 0.0;                  -- openwifi's reference error; bladeRF-wiphy's is 0
        limit_us : natural := 60000
    );
end entity;

architecture bench of pair is
    constant FREQ : real := wifi_channel_hz(channel);
    signal air, feed_l, feed_o, feed_w : std_logic;
    signal pos_l : rf_position := (metres / 2.0, 0.0, 0.0);
    signal pos_o : rf_position := (0.0, 0.0, 0.0);
    signal pos_w : rf_position := (metres, 0.0, 0.0);
begin
    listener : entity work.wifi_tester
      generic map (NAME => "tester", frequency => FREQ, run_time => limit_us * 1 us)
      port map (ant => feed_l);
    ant_l : entity work.rf_spec_antenna_wifi
      generic map (frequency => FREQ, gain_dbi => 0.0)
      port map (feed => feed_l, air => air, position => pos_l);
    openwifi : entity work.openwifi_station
      generic map (NAME => "openwifi", MAC => "020000000001", seed => 11, frequency => FREQ, xo_ppm => ppm)
      port map (ant => feed_o);
    ant_o : entity work.rf_spec_antenna_wifi
      generic map (frequency => FREQ, gain_dbi => 0.0)
      port map (feed => feed_o, air => air, position => pos_o);
    wiphy : entity work.wiphy_station
      generic map (NAME => "wiphy", seed => 23, frequency => FREQ, xo_ppm => 0.0)
      port map (ant => feed_w);
    ant_w : entity work.rf_spec_antenna_wifi
      generic map (frequency => FREQ, gain_dbi => 0.0)
      port map (feed => feed_w, air => air, position => pos_w);
end architecture;
