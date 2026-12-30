-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- wiphy_live_host: a host for bladeRF-wiphy's modem whose software runs beside the simulation (a script at
-- NAME.sock, through ../tester/wifi_station.cpp).  Towards the modem it is what wiphy_host in
-- wiphy_pair_tb.vhd is, the packet mode of the bladeRF's fifo_reader; only the packets' source differs.
package wiphy_live_host_pkg is
    impure function wh_open(name : string) return real;
    impure function wh_clock(h, clk : real) return real;                -- packets waiting
    procedure wh_packet(h : in real; buf : inout real_vector);          -- rate code, cookie, octets, then them
    procedure wh_receive(h, clk, kind, arg, n : in real; buf : inout real_vector);
    attribute foreign : string;
    attribute foreign of wh_open    : function is "VHPIDIRECT wh_open";
    attribute foreign of wh_clock   : function is "VHPIDIRECT wh_clock";
    attribute foreign of wh_packet  : procedure is "VHPIDIRECT wh_packet";
    attribute foreign of wh_receive : procedure is "VHPIDIRECT wh_receive";
end package;

package body wiphy_live_host_pkg is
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
end package body;

library ieee;
    use ieee.std_logic_1164.all;
    use ieee.numeric_std.all;
library nuand;
    use nuand.fifo_readwrite_p.all;
use work.wiphy_live_host_pkg.all;

entity wiphy_live_host is
    generic ( NAME : string );
    port (
        clock             : in  std_logic;
        reset             : in  std_logic;
        clk_n             : in  natural;
        tx_packet_control : out packet_control_t := PACKET_CONTROL_DEFAULT;
        tx_packet_empty   : out std_logic := '1';
        tx_packet_ready   : in  std_logic;
        rx_packet_control : in  packet_control_t;
        rx_packet_ready   : out std_logic );
end entity;

architecture live of wiphy_live_host is
    constant MAXW : natural := 640;
    type words_t is array (0 to MAXW - 1) of std_logic_vector(31 downto 0);
begin
    rx_packet_ready <= '1';

    main : process (clock)
        variable opened : boolean := false;
        variable h : real := 0.0;
        variable buf : real_vector(0 to 4 * MAXW - 1);
        -- to the modem
        variable cur, nxt : words_t := (others => (others => '0'));
        variable have : boolean := false;                -- a packet is in nxt
        variable len, nxt_len, n, k : natural := 0;
        variable meta_empty_r : std_logic := '1';
        type mstate_t is (S_LOAD, S_WAIT, S_DOWN);
        variable m_state, n_state : mstate_t := S_LOAD;
        variable m_sop, m_go, n_sop, n_go : std_logic := '0';
        variable m_down, n_down : integer := 0;
        variable pc, n_pc : packet_control_t := PACKET_CONTROL_DEFAULT;
        -- from the modem
        variable got : words_t;
        variable g : natural := 0;
        variable kind : natural;
        variable d : std_logic_vector(31 downto 0);
    begin
        if rising_edge(clock) then
            if reset = '1' then
                m_state := S_LOAD;
                m_sop := '0';
                m_go := '0';
                pc := PACKET_CONTROL_DEFAULT;
            else
                if not opened then
                    h := wh_open(NAME);
                    opened := true;
                end if;
                if wh_clock(h, real(clk_n)) > 0.0 and not have then
                    wh_packet(h, buf);
                    n := integer(buf(2));
                    nxt := (others => (others => '0'));
                    nxt(1) := x"0002" & std_logic_vector(to_unsigned(integer(buf(0)), 16));
                    nxt(2) := x"0000" & std_logic_vector(to_unsigned(n, 16));
                    nxt(3) := std_logic_vector(to_unsigned(integer(buf(1)), 32));
                    for o in 0 to n - 1 loop
                        nxt(4 + o / 4)(8 * (o mod 4) + 7 downto 8 * (o mod 4)) :=
                            std_logic_vector(to_unsigned(integer(buf(3 + o)), 8));
                    end loop;
                    nxt_len := 4 + (n + 3) / 4 + 1;
                    have := true;
                end if;

                -- the packet framing (fifo_reader's meta state machine), as in wiphy_host
                n_state := m_state;
                n_sop := '0';
                n_go := m_go;
                n_down := m_down;
                case m_state is
                    when S_LOAD =>
                        n_go := '0';
                        if meta_empty_r = '0' and have and tx_packet_ready = '1' then
                            n_state := S_WAIT;
                            cur := nxt;
                            len := nxt_len;
                            k := 0;
                            have := false;
                        end if;
                    when S_WAIT =>
                        n_down := len - 1;
                        if tx_packet_ready = '1' then
                            n_go := '1';
                            n_state := S_DOWN;
                            n_sop := '1';
                        else
                            n_go := '0';
                        end if;
                    when S_DOWN =>
                        n_go := '1';
                        if pc.data_valid = '1' then
                            n_down := m_down - 1;
                        end if;
                        if m_down <= 1 and tx_packet_ready = '1' then
                            n_state := S_LOAD;
                        end if;
                end case;
                n_pc := PACKET_CONTROL_DEFAULT;
                n_pc.pkt_sop := m_sop;
                if k < MAXW then
                    n_pc.data := cur(k);
                end if;
                if m_go = '1' and m_down > 0 and tx_packet_ready = '1' then
                    n_pc.data_valid := '1';
                    if m_down = 1 then
                        n_pc.pkt_eop := '1';
                    end if;
                    k := k + 1;
                end if;
                if have then
                    meta_empty_r := '0';
                else
                    meta_empty_r := '1';
                end if;
                m_state := n_state;
                m_sop := n_sop;
                m_go := n_go;
                m_down := n_down;
                pc := n_pc;
                if meta_empty_r = '1' and m_state /= S_WAIT then
                    tx_packet_empty <= '1';
                else
                    tx_packet_empty <= '0';
                end if;

                -- what the modem hands up: a header of four words, then the frame
                if rx_packet_control.data_valid = '1' then
                    if rx_packet_control.pkt_sop = '1' then
                        g := 0;
                    end if;
                    if g < MAXW then
                        got(g) := rx_packet_control.data;
                        g := g + 1;
                    end if;
                    if rx_packet_control.pkt_eop = '1' and g >= 2 then
                        kind := to_integer(unsigned(got(0)(15 downto 0)));
                        if kind = 1 then
                            n := to_integer(unsigned(got(1)(15 downto 0)));
                            if n > 4 * (g - 4) then
                                n := 4 * (g - 4);
                            end if;
                            for o in 0 to n - 1 loop
                                d := got(4 + o / 4);
                                buf(o) := real(to_integer(unsigned(d(8 * (o mod 4) + 7 downto 8 * (o mod 4)))));
                            end loop;
                            wh_receive(h, real(clk_n), 1.0, real(to_integer(unsigned(got(0)(27 downto 24)))), real(n), buf);
                        else
                            wh_receive(h, real(clk_n), real(kind), real(to_integer(unsigned(got(1)(30 downto 0)))), 0.0, buf);
                        end if;
                        g := 0;
                    end if;
                end if;
            end if;
            tx_packet_control <= pc;
        end if;
    end process;
end architecture;
