-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- wiphy_station: bladeRF-wiphy as a station of the Wi-Fi arena: host with a script at NAME.sock (wiphy_live_host.vhd), modem
-- and radio, as wiphy_tester_tb.vhd has them.
library ieee;
    use ieee.std_logic_1164.all;
    use ieee.numeric_std.all;
library nuand;
    use nuand.fifo_readwrite_p.all;
library wlan;
use work.wifi_air_pkg.all;

entity wiphy_station is
    generic (
        NAME      : string := "device";
        seed      : positive := 11;
        frequency : real := 2.437e9;
        xo_ppm    : real := 0.0
    );
    port ( ant : inout std_logic );
end entity;

architecture live of wiphy_station is
    signal clock    : std_logic := '1';
    signal reset    : std_logic := '1';
    signal clk_n    : natural := 0;
    signal dac_i, dac_q, adc_i, adc_q : signed(15 downto 0) := (others => '0');
    signal dac_valid, adc_valid, tx_ota, tx_ota_req, gain_lock : std_logic := '0';
    signal tx_pc, rx_pc : packet_control_t := PACKET_CONTROL_DEFAULT;
    signal tx_empty, tx_ready, rx_ready, tx_fifo_read, rx_fifo_write : std_logic;
begin
    clock <= not clock after wifi_half_clock(xo_ppm);
    reset <= '1', '0' after 500 ns;

    count : process (clock)
    begin
        if rising_edge(clock) then
            clk_n <= clk_n + 1;
        end if;
    end process;

    host : entity wlan.wiphy_live_host
      generic map (NAME => NAME)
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
        LOG => NAME & ".air.log", seed => seed, frequency => frequency, xo_ppm => xo_ppm,
        tx_atten_db => 0.0, gain_mode => 2, lock_pulse => true )
      port map (
        clock => clock, clk_n => clk_n,
        dac_i => dac_i, dac_q => dac_q, dac_valid => dac_valid,
        adc_i => adc_i, adc_q => adc_q, adc_valid => adc_valid, gain_lock => gain_lock, gain_now => open,
        ant => ant );
end architecture;
