-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- openwifi_station: openwifi as a station of the Wi-Fi arena: its blocks (openwifi_device.cpp, one sample of 50 ns a call), a
-- host whose software is a script at NAME.sock (../tester/wifi_station.cpp), and the AD9361 of ../wiphy/wiphy_radio.vhd with
-- fast attack gain control, as openwifi's rf_init.sh sets it.  The gain goes to openwifi as its index in the chip's table.
--
-- What it sends is on the air 3.2 us after its converter (the radio gathers blocks of 64 samples).  The real board's way there and
-- back is not known; openwifi's own settings leave some 3.4 us for it (README.md).
package openwifi_pkg is
    impure function wh_open(name : string) return real;
    impure function wh_clock(h, clk : real) return real;                -- packets waiting
    procedure wh_packet(h : in real; buf : inout real_vector);          -- rate code, cookie, octets, then them
    procedure wh_receive(h, clk, kind, arg, n : in real; buf : inout real_vector);
    impure function ow_open(mac : string; mhz : real) return real;
    procedure ow_send(h : in real; buf : inout real_vector);            -- as wh_packet gives it
    procedure ow_sample(h : in real; buf : inout real_vector);
    procedure ow_next(h : in real; buf : inout real_vector);
    attribute foreign : string;
    attribute foreign of wh_open    : function is "VHPIDIRECT wh_open";
    attribute foreign of wh_clock   : function is "VHPIDIRECT wh_clock";
    attribute foreign of wh_packet  : procedure is "VHPIDIRECT wh_packet";
    attribute foreign of wh_receive : procedure is "VHPIDIRECT wh_receive";
    attribute foreign of ow_open    : function is "VHPIDIRECT ow_open";
    attribute foreign of ow_send    : procedure is "VHPIDIRECT ow_send";
    attribute foreign of ow_sample  : procedure is "VHPIDIRECT ow_sample";
    attribute foreign of ow_next    : procedure is "VHPIDIRECT ow_next";
end package;

-- (never run: the attributes bind the names to the libraries)
package body openwifi_pkg is
    impure function wh_open(name : string) return real is
    begin
        return -1.0;
    end function;
    impure function wh_clock(h, clk : real) return real is
    begin
        return 0.0;
    end function;
    procedure wh_packet(h : in real; buf : inout real_vector) is
    begin
        null;
    end procedure;
    procedure wh_receive(h, clk, kind, arg, n : in real; buf : inout real_vector) is
    begin
        null;
    end procedure;
    impure function ow_open(mac : string; mhz : real) return real is
    begin
        return -1.0;
    end function;
    procedure ow_send(h : in real; buf : inout real_vector) is
    begin
        null;
    end procedure;
    procedure ow_sample(h : in real; buf : inout real_vector) is
    begin
        null;
    end procedure;
    procedure ow_next(h : in real; buf : inout real_vector) is
    begin
        null;
    end procedure;
end package body;

library ieee;
    use ieee.std_logic_1164.all;
    use ieee.numeric_std.all;
use work.openwifi_pkg.all;
use work.wifi_air_pkg.all;

entity openwifi_station is
    generic (
        NAME      : string := "device";
        MAC       : string := "020000000001";
        seed      : positive := 11;
        frequency : real := 2.437e9;
        xo_ppm    : real := 0.0
    );
    port ( ant : inout std_logic );
end entity;

architecture live of openwifi_station is
    constant MAXN : natural := 2400;
    signal clock  : std_logic := '1';                    -- the converters', 40 MHz
    signal clk_n  : natural := 0;
    signal dac_i, dac_q, adc_i, adc_q : signed(15 downto 0) := (others => '0');
    signal dac_valid : std_logic := '0';
    signal gain   : real := 73.0;
begin
    clock <= not clock after wifi_half_clock(xo_ppm);

    count : process (clock)
    begin
        if rising_edge(clock) then
            clk_n <= clk_n + 1;
        end if;
    end process;

    main : process (clock)
        variable opened : boolean := false;
        variable host, dev : real := 0.0;
        variable s : real_vector(0 to 2) := (others => 0.0);
        variable buf : real_vector(0 to MAXN + 4);
        variable oct : real_vector(0 to MAXN);
        variable i, q : signed(15 downto 0);
    begin
        if rising_edge(clock) then
            dac_valid <= '0';
            if clk_n > 40 and clk_n mod 2 = 1 then        -- (the resolver plugin's run ends before this)
                if not opened then
                    opened := true;
                    dev := ow_open(MAC, frequency / 1.0e6);
                    host := wh_open(NAME);
                end if;
                while wh_clock(host, real(clk_n)) > 0.0 loop
                    wh_packet(host, buf);
                    ow_send(dev, buf);
                end loop;
                s := (real(to_integer(adc_i)), real(to_integer(adc_q)), gain + 3.0);
                ow_sample(dev, s);
                i := to_signed(integer(s(0)), 16);
                q := to_signed(integer(s(1)), 16);
                dac_i <= shift_right(i, 4);               -- its DAC has the upper 12 bits
                dac_q <= shift_right(q, 4);
                if i /= 0 or q /= 0 then
                    dac_valid <= '1';
                end if;
                loop
                    ow_next(dev, buf);
                    exit when buf(0) = 0.0;
                    for k in 0 to integer(buf(2)) - 1 loop
                        oct(k) := buf(4 + k);
                    end loop;
                    wh_receive(host, real(clk_n), buf(0), buf(1), buf(2), oct);
                end loop;
            end if;
        end if;
    end process;

    radio : entity work.wiphy_radio
      generic map (
        LOG => NAME & ".air.log", seed => seed, frequency => frequency, xo_ppm => xo_ppm,
        tx_atten_db => 0.0, gain_mode => 2, lock_pulse => false )
      port map (
        clock => clock, clk_n => clk_n,
        dac_i => dac_i, dac_q => dac_q, dac_valid => dac_valid,
        adc_i => adc_i, adc_q => adc_q, adc_valid => open, gain_lock => open, gain_now => gain,
        ant => ant );
end architecture;
