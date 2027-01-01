-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- wiphy_tester: bladeRF-wiphy's modem in the arena, some metres from a tester that answers
-- (../tester/wifi_tester.vhd), with a host whose software is live too (wiphy_live_host.vhd).  Radio, antennas
-- and nets are those of wiphy_arena_tb.vhd.  Run through wiphy_tester.py.
library ieee;
    use ieee.std_logic_1164.all;
    use ieee.numeric_std.all;
library nuand;
    use nuand.fifo_readwrite_p.all;
library wlan;
use work.rf_spectrum_pkg.all;
use work.wifi_air_pkg.all;

entity wiphy_tester is
    generic (
        channel    : natural := 6;
        metres     : real := 10.0;
        ppm        : real := 0.0;                -- the device's reference error
        RUN_CLOCKS : natural := 2000000
    );
end entity;

architecture bench of wiphy_tester is
    constant FREQ : real := wifi_channel_hz(channel);
    signal clock    : std_logic := '1';
    signal reset    : std_logic := '1';
    signal clk_n    : natural := 0;
    signal air, feed_t, feed_d : std_logic;
    signal pos_t : rf_position := (0.0, 0.0, 0.0);
    signal pos_d : rf_position := (metres, 0.0, 0.0);
    signal dac_i, dac_q, adc_i, adc_q : signed(15 downto 0) := (others => '0');
    signal dac_valid, adc_valid, tx_ota, tx_ota_req, gain_lock : std_logic := '0';
    signal tx_pc, rx_pc : packet_control_t := PACKET_CONTROL_DEFAULT;
    signal tx_empty, tx_ready, rx_ready, tx_fifo_read, rx_fifo_write : std_logic;
begin
    clock <= not clock after wifi_half_clock(ppm);
    reset <= '1', '0' after 500 ns;

    count : process (clock)
    begin
        if rising_edge(clock) then
            clk_n <= clk_n + 1;
        end if;
    end process;

    tester : entity work.wifi_tester
      generic map (NAME => "tester", frequency => FREQ, run_time => RUN_CLOCKS * 25 ns)
      port map (ant => feed_t);
    ant_t : entity work.rf_spec_antenna_wifi
      generic map (frequency => FREQ, gain_dbi => 0.0)
      port map (feed => feed_t, air => air, position => pos_t);

    host : entity wlan.wiphy_live_host
      generic map (NAME => "device")
      port map (
        clock => clock, reset => reset, clk_n => clk_n,
        tx_packet_control => tx_pc, tx_packet_empty => tx_empty, tx_packet_ready => tx_ready,
        rx_packet_control => rx_pc, rx_packet_ready => rx_ready );

    modem : entity wlan.wlan_top
      port map (
        rx_clock => clock, rx_reset => reset, rx_enable => '1',
        tx_clock => clock, tx_reset => reset, tx_enable => '1',
        config_reg => x"00000000",
        packet_en => '1',
        tx_packet_control => tx_pc, tx_packet_empty => tx_empty, tx_packet_ready => tx_ready,
        rx_packet_control => rx_pc, rx_packet_ready => rx_ready,
        rx_fifo_usedw => x"000", rx_fifo_write => rx_fifo_write, rx_fifo_full => '0', rx_fifo_data => open,
        tx_fifo_usedw => x"000", tx_fifo_read => tx_fifo_read, tx_fifo_empty => '1', tx_fifo_data => x"00000000",
        gain_inc_req => open, gain_dec_req => open, gain_rst_req => open,
        gain_ack => '0', gain_nack => '1', gain_lock => gain_lock, gain_max => '1',
        tx_ota_req => tx_ota_req, tx_ota_ack => '1',
        out_i => dac_i, out_q => dac_q, out_valid => dac_valid,
        wlan_tx_ota => tx_ota,
        in_i => adc_i, in_q => adc_q, in_valid => adc_valid );

    radio : entity work.wiphy_radio
      generic map (
        LOG => "device.air.log", seed => 11, frequency => FREQ, xo_ppm => ppm,
        tx_atten_db => 0.0, gain_mode => 2, rx_gain_db => 73.0, dig_gain_db => 0.0,
        lock_pulse => true, RUN_CLOCKS => RUN_CLOCKS )
      port map (
        clock => clock, clk_n => clk_n,
        dac_i => dac_i, dac_q => dac_q, dac_valid => dac_valid,
        adc_i => adc_i, adc_q => adc_q, adc_valid => adc_valid, gain_lock => gain_lock,
        ant => feed_d );

    ant_d : entity work.rf_spec_antenna_wifi
      generic map (frequency => FREQ, gain_dbi => 0.0)
      port map (feed => feed_d, air => air, position => pos_d);
end architecture;
