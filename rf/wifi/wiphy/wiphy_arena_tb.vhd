-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- wiphy_arena: bladeRF-wiphy's complete modem as stations in the Wi-Fi arena, in nvc's --std=2040
-- spectral event-driven mode.  What wiphy_pair_tb has on a wire is here on the air: each station is
-- a modem (wlan_top), its host (wiphy_host: staS.script, staS.log), its radio (wiphy_radio: the
-- AD9361 of a bladeRF 2.0 micro; staS.air.log) and an antenna at a place of its own, and the
-- reference's station (wifi_air_tester: tester.tx, tester.rx) is at the origin.  The arena gives every
-- path its free-space loss and its delay.
--
-- only: -1, everything in this simulation.  Federated across the arena, 0 is the reference's station
-- alone and s + 1 station s alone: each in a simulation of its own, launched together (wiphy_arena.py
-- --fed), which must give what the one simulation gives.
--
-- Radios, antennas and the nets between them are siblings where the nets are declared: the resolver
-- network (nvc's plugin writes it) does not follow a pin through a port of an enclosing entity.
-- Run through wiphy_arena.py.
library ieee;
    use ieee.std_logic_1164.all;
    use ieee.numeric_std.all;
    use ieee.math_real.all;
library nuand;
    use nuand.fifo_readwrite_p.all;
library wlan;
use work.rf_spectrum_pkg.all;
use work.wifi_air_pkg.all;

entity wiphy_arena is
    generic (
        STATIONS   : natural := 1;               -- modems, 0 to 3
        only       : integer := -1;
        channel    : natural := 6;               -- 2.4 GHz: 1 .. 14; 5 GHz: 36 ...
        x0, x1, x2 : real := 10.0;               -- where the stations are, m (the reference's is at the origin)
        y0, y1, y2 : real := 0.0;
        ppm0, ppm1, ppm2 : real := 0.0;          -- their reference errors
        gain_mode  : natural := 2;               -- their receive gain: 0 fixed (rx_gain), 1 slow attack, 2 fast attack
        rx_gain    : real := 73.0;
        dig_gain   : real := 0.0;                -- gain after their ADCs, dB (wiphy_radio: an experiment's knob)
        lock_pulse : natural := 1;               -- 1: the chip's gain lock reaches the modems, as on the board; 0: it does not
                                                 -- (a number: the resolver plugin hands a boolean generic on as one)
        tx_atten   : real := 0.0;                -- their transmit attenuation, dB
        ant_dbi    : real := 0.0;                -- every antenna's gain
        RUN_CLOCKS : natural := 200000;
        tx_lead    : time := 0 ns
    );
end entity;

architecture bench of wiphy_arena is
    constant FREQ : real := wifi_channel_hz(channel);
    constant XS : real_vector(0 to 2) := (x0, x1, x2);
    constant YS : real_vector(0 to 2) := (y0, y1, y2);
    constant PPM : real_vector(0 to 2) := (ppm0, ppm1, ppm2);

    -- the stations that are in this simulation: S_LO to S_HI
    function lowest return integer is
    begin
        if only > 0 then
            return only - 1;
        end if;
        return 0;
    end function;
    function highest return integer is
    begin
        if only > 0 then
            return only - 1;
        elsif only = 0 then
            return -1;
        end if;
        return STATIONS - 1;
    end function;
    constant S_LO : integer := lowest;
    constant S_HI : integer := highest;

    signal clock    : std_logic := '1';
    signal reset    : std_logic := '1';
    signal finished : boolean := false;
    signal clk_n    : natural := 0;
    -- RF nets: the payload is on each pin's 'driver / 'other; the generated resolver network joins them.
    -- The stations' feeds are a vector declared here, not a signal of the generate: an nvc without
    -- nvc_vhpi_get_port_map_nets takes a signal declared in a generate for one net whatever the
    -- iteration, which wired the modems to each other.  With it, either way will do.
    signal air, feed_t : std_logic;
    signal feed : std_logic_vector(0 to 2);
    signal pos_t : rf_position := (0.0, 0.0, 0.0);
begin
    assert STATIONS <= 3 report "wiphy_arena: three stations at most" severity failure;

    clock <= not clock after 12.5 ns when not finished;
    reset <= '1', '0' after 500 ns;

    count : process (clock)
    begin
        if rising_edge(clock) then
            clk_n <= clk_n + 1;
            if clk_n >= RUN_CLOCKS then
                finished <= true;
            end if;
        end if;
    end process;

    reference : if only = -1 or only = 0 generate
        tester : entity work.wifi_air_tester
          generic map (frequency => FREQ, run_time => RUN_CLOCKS * 25 ns)
          port map (ant => feed_t);
        ant_t : entity work.rf_spec_antenna_wifi
          generic map (frequency => FREQ, gain_dbi => ant_dbi, tx_lead => tx_lead)
          port map (feed => feed_t, air => air, position => pos_t);
    end generate;

    stations_g : for s in S_LO to S_HI generate
        signal pos : rf_position := (XS(s), YS(s), 0.0);
        signal clock : std_logic := '1';         -- its own, as far off as its carrier
        signal clk_n : natural := 0;
        signal dac_i, dac_q, adc_i, adc_q : signed(15 downto 0) := (others => '0');
        signal dac_valid, adc_valid, tx_ota, tx_ota_req, gain_lock : std_logic := '0';
        signal tx_pc, rx_pc : packet_control_t := PACKET_CONTROL_DEFAULT;
        signal tx_empty, tx_ready, rx_ready, tx_fifo_read, rx_fifo_write : std_logic;
    begin
        clock <= not clock after wifi_half_clock(PPM(s)) when not finished;

        count : process (clock)
        begin
            if rising_edge(clock) then
                clk_n <= clk_n + 1;
            end if;
        end process;

        host : entity wlan.wiphy_host
          generic map (
            SCRIPT => "sta" & integer'image(s) & ".script",
            LOG    => "sta" & integer'image(s) & ".log" )
          port map (
            clock => clock, reset => reset, clk_n => clk_n,
            tx_packet_control => tx_pc, tx_packet_empty => tx_empty, tx_packet_ready => tx_ready,
            rx_packet_control => rx_pc, rx_packet_ready => rx_ready );

        -- the gain controls as the bladeRF's own top level has them: the modem asks and nobody answers,
        -- and the chip's gain lock comes in as a pulse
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
            LOG => "sta" & integer'image(s) & ".air.log", seed => 11 + 12 * s, frequency => FREQ, xo_ppm => PPM(s),
            tx_atten_db => tx_atten, gain_mode => gain_mode, rx_gain_db => rx_gain, dig_gain_db => dig_gain,
            lock_pulse => lock_pulse /= 0, RUN_CLOCKS => RUN_CLOCKS )
          port map (
            clock => clock, clk_n => clk_n,
            dac_i => dac_i, dac_q => dac_q, dac_valid => dac_valid,
            adc_i => adc_i, adc_q => adc_q, adc_valid => adc_valid, gain_lock => gain_lock,
            ant => feed(s) );

        ant : entity work.rf_spec_antenna_wifi
          generic map (frequency => FREQ, gain_dbi => ant_dbi, tx_lead => tx_lead)
          port map (feed => feed(s), air => air, position => pos);
    end generate;
end architecture;
