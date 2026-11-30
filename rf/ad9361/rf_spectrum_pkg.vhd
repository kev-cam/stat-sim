-- SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
-- SPDX-FileCopyrightText: 2026 D. Kevin Cameron
-- Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
--
-- rf_spectrum_pkg: a wideband RF signal as a spectrum, for event-driven simulation in nvc (--std=2040).
--
-- One value of rf_spectrum is what is on a net for one event: SPEC_N spectral lines (complex amplitude
-- and phase of each, both polarisations) on a grid of spacing df around the carrier `freq`.  An OFDM
-- radio makes one event per symbol period; a linear block multiplies each line, a non-linear one goes
-- through the time domain of the symbol (lines_to_time / time_to_lines), and the air between antennas
-- is resolved in an arena (arena_resolve: every antenna hears every other one through Friis coupling).
--
-- Conventions.  Amplitudes are in sqrt(W): the power of a line is |h|^2 + |v|^2, as in rf.rf_signal_pkg.
-- Lines are in FFT order: line k is at freq + k df for k < SPEC_N / 2 and at freq + (k - SPEC_N) df above.
-- Over the event the signal is  x(t) = sum_k X_k exp(j 2 pi (k df) t),  t from the start of the event.
-- `seq` must change with every event (two equal spectra in a row are otherwise no event); seq = 0 is a
-- net nothing was ever written to, whose other fields are not to be read.
library ieee;
use ieee.math_real.all;
library rf;
use rf.rf_signal_pkg.all;
use rf.iq_pkg.all;
use rf.ofdm_pkg.all;

package rf_spectrum_pkg is
    constant SPEC_N : positive := 64;
    subtype spec_lines is iq_array(0 to SPEC_N - 1);
    constant LINES_ZERO : spec_lines := (others => IQ_ZERO);

    type rf_spectrum is record
        h    : spec_lines;      -- H-polarised lines, sqrt(W)
        v    : spec_lines;      -- V-polarised lines
        freq : real;            -- carrier (line 0), Hz; < 0.0: nothing on the net
        df   : real;            -- line spacing, Hz
        seq  : natural;         -- event marker; 0: never written
    end record;
    type rf_spectrum_vector is array (natural range <>) of rf_spectrum;

    type rf_position is record
        x, y, z : real;         -- metres
    end record;
    type rf_position_vector is array (natural range <>) of rf_position;

    -- What an antenna radiates into the arena and hears from it: the same spectrum, a subtype of its own so
    -- that nets of it resolve as an arena.  A pin's 'driver takes the type of the value assigned to it
    -- (p'driver := v), so an antenna drives its air pin from an rf_air and its feed from an rf_spectrum.
    subtype rf_air is rf_spectrum;

    -- How nvc's resolution-network generator (sv2vhdl resolver plugin, sv2vhdl_resolver.py) resolves nets
    -- of these types; it reads them from the type of each pin's 'driver:
    --   rf_spectrum (wires): each end hears the others -- two ends swap, more sum (wire_hear)
    --   rf_air (the arena):  each antenna has its own resolver, arena_hear_now(i, drivers, positions,
    --                        platforms): every other antenna through free space; the antenna instance's
    --                        signals pos and plat say where it is (moving is not an event)
    attribute resolution : string;
    attribute resolution_pkg : string;
    attribute resolution_func : string;
    attribute resolution_vector : string;
    attribute arena_place : string;
    attribute resolution of rf_spectrum : type is "sum";
    attribute resolution_pkg of rf_spectrum : type is "work.rf_spectrum_pkg";
    attribute resolution_func of rf_spectrum : type is "wire_hear";
    attribute resolution_vector of rf_spectrum : type is "rf_spectrum_vector";
    attribute resolution of rf_air : subtype is "arena";
    attribute resolution_func of rf_air : subtype is "arena_hear_now";
    attribute arena_place of rf_air : subtype is "pos:rf_position:rf_position_vector,plat:integer:integer_vector";
    -- The band an antenna works in.  A band can be put in an arena shared with other simulations (other
    -- radio systems); which arena, and so who else is in it, is decided when the simulation is launched
    -- (nvc's arena_ctl.py, FED_ARENAS), not here.  A radio of another band declares its own subtype of
    -- rf_air with its own arena_band.  Spectra and places cross between simulations as real vectors
    -- (fed_encode / fed_decode below).
    attribute arena_band : string;
    attribute arena_band of rf_air : subtype is "ism2g4";
    -- How long a signal takes from antenna j to antenna i of the arena (free space: distance / c).  Each
    -- antenna's resolver hears every other antenna as it was that long ago, so the simulations sharing an
    -- arena can run up to the shortest such delay apart (its lookahead).
    attribute arena_delay : string;
    attribute arena_delay of rf_air : subtype is "free_space_delay";

    -- The same air for signals that have no guard interval to take a path delay up (a single-carrier radio's
    -- events are consecutive blocks of its envelope, rf/cc2652r).  In an rf_air arena the delay of a path is
    -- in the phase of every line, which turns the samples of an event round on themselves; here it is in
    -- time only (arena_delay: each antenna hears the others as they were distance / c ago) and a path is
    -- one complex gain, lambda / (4 pi d) and the carrier's phase.  Signals of different carriers are put
    -- together line by line with no time reference (spec_regrid at t0 = 0), which is exact when the
    -- carriers differ by whole lines and every event is one period of the grid (1 / df) long: the radios
    -- of such a band keep their carriers on its raster and put their own frequency errors in the samples.
    subtype rf_air_td is rf_spectrum;
    attribute resolution of rf_air_td : subtype is "arena";
    attribute resolution_func of rf_air_td : subtype is "arena_hear_td_now";
    attribute arena_place of rf_air_td : subtype is "pos:rf_position:rf_position_vector,plat:integer:integer_vector";
    attribute arena_band of rf_air_td : subtype is "ism2g4_td";
    attribute arena_delay of rf_air_td : subtype is "free_space_delay";
    function spec_friis_td(s : rf_spectrum; distance : real) return rf_spectrum;
    function arena_hear_td_now(i : natural; drv : rf_spectrum_vector; pos : rf_position_vector;
                               plat : integer_vector) return rf_spectrum;

    -- The air of Wi-Fi stations (rf/wifi): the same arena with its delays in time, on the grid of a
    -- 20 MHz channel sampled at 20 MS/s.  Its lines are 312.5 kHz apart, the OFDM subcarrier spacing,
    -- and an event is 3.2 us of samples; channels 5 MHz apart are 16 lines apart.  A band of its own,
    -- because signals of two grids cannot be added line by line: the Bluetooth radios of ism2g4_td
    -- (500 kHz, 2 us) are not in it, though at 2.4 GHz they would be in the same air.
    --
    -- Its antennas have a third place, `tune`: the carrier their station listens on.  What an antenna
    -- hears is put together on that carrier's grid: every sender is moved to it first (whole lines; one
    -- that is 10 MHz or more off is outside the grid and adds nothing), so that what a station gets of
    -- its own channel does not depend on who else is on the air, or in which order.  arena_hear_td_now
    -- adds on the first sender's grid, where a sender far off channel takes the others with it.
    subtype rf_air_wifi is rf_spectrum;
    attribute resolution of rf_air_wifi : subtype is "arena";
    attribute resolution_func of rf_air_wifi : subtype is "arena_hear_wifi_now";
    attribute arena_place of rf_air_wifi : subtype is "pos:rf_position:rf_position_vector,plat:integer:integer_vector,tune:real:real_vector";
    attribute arena_band of rf_air_wifi : subtype is "wifi20_td";
    attribute arena_delay of rf_air_wifi : subtype is "wifi_space_delay";
    function arena_hear_wifi_now(i : natural; drv : rf_spectrum_vector; pos : rf_position_vector;
                                 plat : integer_vector; tune : real_vector) return rf_spectrum;
    function wifi_space_delay(i, j : natural; pos : rf_position_vector; plat : integer_vector;
                              tune : real_vector) return time;

    function spec_silent(seq : positive) return rf_spectrum;
    function spec_is_silent(s : rf_spectrum) return boolean;
    function spec_power(s : rf_spectrum) return real;                      -- W, all lines
    function spec_line_offset(k : natural; df : real) return real;         -- frequency of line k against the carrier
    function spec_scale(s : rf_spectrum; a : real) return rf_spectrum;
    function spec_rotate(s : rf_spectrum; angle : real) return rf_spectrum; -- polarisation rotation
    -- free space over `distance` metres: lambda / (4 pi d) and the carrier phase, line by line
    function spec_friis(s : rf_spectrum; distance : real) return rf_spectrum;
    -- the same signal on a grid around another carrier, for the event that starts at t0 (seconds)
    function spec_regrid(s : rf_spectrum; freq : real; t0 : real) return rf_spectrum;
    function spec_add(a, b : rf_spectrum; t0 : real) return rf_spectrum;
    function rf_distance(a, b : rf_position) return real;
    -- arena: what each antenna receives from all the others (drv(i) is what antenna i radiates)
    function arena_resolve(drv : rf_spectrum_vector; pos : rf_position_vector; t0 : real) return rf_spectrum_vector;
    -- the same with platforms and scatterers.  plat(i): antennas on the same platform (not 0) do not hear
    -- each other directly (an array's elements, shielded from each other by construction).  A scatterer
    -- is a point target of radar cross-section srcs (m2) at spos: every antenna hears every antenna's
    -- signal (its own too) off every scatterer; scatterers do not light each other (single bounce).
    function arena_resolve(drv : rf_spectrum_vector; pos : rf_position_vector; plat : integer_vector;
                           spos : rf_position_vector; srcs : real_vector; t0 : real) return rf_spectrum_vector;
    -- a field arriving at a scatterer of cross-section rcs, re-radiated over `distance` metres: per line
    -- sqrt(4 pi rcs) / lambda, times free space
    function spec_echo(s : rf_spectrum; distance : real; rcs : real) return rf_spectrum;
    -- the same arena one antenna at a time, for an antenna that resolves what it hears itself (a federated
    -- radio, rf/federated): arena_field is what arrives at each scatterer, arena_hear what antenna i hears.
    -- arena_resolve is built from these two, so either way the arithmetic is the same.
    function arena_field(drv : rf_spectrum_vector; pos : rf_position_vector; spos : rf_position_vector;
                         t0 : real) return rf_spectrum_vector;
    function arena_hear(i : natural; drv : rf_spectrum_vector; pos : rf_position_vector; plat : integer_vector;
                        spos : rf_position_vector; srcs : real_vector; field : rf_spectrum_vector;
                        t0 : real) return rf_spectrum;
    -- the generator's entry points (the resolution attributes above): antenna i of the arena, no
    -- scatterers, now; end i of a wire of more than two ends, now
    impure function arena_hear_now(i : natural; drv : rf_spectrum_vector; pos : rf_position_vector;
                                   plat : integer_vector) return rf_spectrum;
    impure function wire_hear(i : natural; drv : rf_spectrum_vector) return rf_spectrum;
    function free_space_delay(i, j : natural; pos : rf_position_vector; plat : integer_vector) return time;
    -- wire: what each end of a wire receives from all the others
    function wire_resolve(drv : rf_spectrum_vector; t0 : real) return rf_spectrum_vector;

    -- samples of the event: x[n] = sum_k X_k exp(j 2 pi k n / SPEC_N), and back
    function lines_to_time(x : spec_lines) return spec_lines;
    function time_to_lines(x : spec_lines) return spec_lines;
    -- the lines of the same samples seen from a carrier `eps` line spacings lower
    function lines_shift(x : spec_lines; eps : real) return spec_lines;
    function lines_power(x : spec_lines) return real;
    function lines_rotate(x : spec_lines; phase : real) return spec_lines;
    impure function sim_time return real;                                   -- now, in seconds
    -- lines as (re, im) pairs in a real_vector, and back: how spectra cross to foreign code
    function lines_to_reals(x : spec_lines) return real_vector;
    function reals_to_lines(v : real_vector) return spec_lines;
    -- a spectrum (4 SPEC_N + 3 reals) and a place (3 reals) as they cross to another simulation
    function fed_encode(x : rf_spectrum) return real_vector;
    function fed_decode(v : real_vector; proto : rf_spectrum) return rf_spectrum;
    function fed_encode(x : rf_position) return real_vector;
    function fed_decode(v : real_vector; proto : rf_position) return rf_position;
end package;

package body rf_spectrum_pkg is
    impure function sim_time return real is
    begin
        return real(now / 1 ns) * 1.0e-9;
    end function;

    function lines_to_reals(x : spec_lines) return real_vector is
        variable v : real_vector(0 to 2 * SPEC_N - 1);
    begin
        for k in x'range loop
            v(2 * k) := x(k).i;
            v(2 * k + 1) := x(k).q;
        end loop;
        return v;
    end function;

    function reals_to_lines(v : real_vector) return spec_lines is
        variable x : spec_lines;
    begin
        for k in x'range loop
            x(k) := (i => v(v'low + 2 * k), q => v(v'low + 2 * k + 1));
        end loop;
        return x;
    end function;

    function spec_silent(seq : positive) return rf_spectrum is
    begin
        return (h => LINES_ZERO, v => LINES_ZERO, freq => -1.0, df => 0.0, seq => seq);
    end function;

    function spec_is_silent(s : rf_spectrum) return boolean is
    begin
        if s.seq = 0 then
            return true;
        end if;
        return s.freq < 0.0;
    end function;

    function lines_power(x : spec_lines) return real is
        variable p : real := 0.0;
    begin
        for k in x'range loop
            p := p + x(k).i * x(k).i + x(k).q * x(k).q;
        end loop;
        return p;
    end function;

    function spec_power(s : rf_spectrum) return real is
    begin
        if spec_is_silent(s) then
            return 0.0;
        end if;
        return lines_power(s.h) + lines_power(s.v);
    end function;

    function spec_line_offset(k : natural; df : real) return real is
    begin
        if k < SPEC_N / 2 then
            return real(k) * df;
        end if;
        return real(k - SPEC_N) * df;
    end function;

    function spec_scale(s : rf_spectrum; a : real) return rf_spectrum is
        variable r : rf_spectrum := s;
    begin
        if spec_is_silent(s) then
            return spec_silent(s.seq + 1);
        end if;
        for k in r.h'range loop
            r.h(k) := (s.h(k).i * a, s.h(k).q * a);
            r.v(k) := (s.v(k).i * a, s.v(k).q * a);
        end loop;
        return r;
    end function;

    function spec_rotate(s : rf_spectrum; angle : real) return rf_spectrum is
        constant c : real := cos(angle);
        constant sn : real := sin(angle);
        variable r : rf_spectrum := s;
    begin
        if spec_is_silent(s) then
            return spec_silent(s.seq + 1);
        end if;
        if angle = 0.0 then
            return s;
        end if;
        for k in r.h'range loop
            r.h(k) := (s.h(k).i * c - s.v(k).i * sn, s.h(k).q * c - s.v(k).q * sn);
            r.v(k) := (s.h(k).i * sn + s.v(k).i * c, s.h(k).q * sn + s.v(k).q * c);
        end loop;
        return r;
    end function;

    function lines_rotate(x : spec_lines; phase : real) return spec_lines is
        constant c : real := cos(phase);
        constant s : real := sin(phase);
        variable r : spec_lines;
    begin
        for k in x'range loop
            r(k) := (x(k).i * c - x(k).q * s, x(k).i * s + x(k).q * c);
        end loop;
        return r;
    end function;

    function spec_friis(s : rf_spectrum; distance : real) return rf_spectrum is
        variable r : rf_spectrum := s;
        variable f, a, ph, c, sn : real;
    begin
        if spec_is_silent(s) or distance <= 0.0 then          -- two things in one place do not hear each other
            return spec_silent(s.seq + 1);
        end if;
        for k in r.h'range loop
            f := s.freq + spec_line_offset(k, s.df);
            a := SPEED_OF_LIGHT / (4.0 * MATH_PI * distance * f);
            ph := -2.0 * MATH_PI * (f * distance / SPEED_OF_LIGHT mod 1.0);
            c := a * cos(ph);
            sn := a * sin(ph);
            r.h(k) := (s.h(k).i * c - s.h(k).q * sn, s.h(k).i * sn + s.h(k).q * c);
            r.v(k) := (s.v(k).i * c - s.v(k).q * sn, s.v(k).i * sn + s.v(k).q * c);
        end loop;
        return r;
    end function;

    function lines_to_time(x : spec_lines) return spec_lines is
        variable t : spec_lines := ifft(x);                 -- rf.ofdm_pkg's ifft carries 1 / N
    begin
        for n in t'range loop
            t(n) := (t(n).i * real(SPEC_N), t(n).q * real(SPEC_N));
        end loop;
        return t;
    end function;

    function time_to_lines(x : spec_lines) return spec_lines is
        variable f : spec_lines := fft(x);
    begin
        for k in f'range loop
            f(k) := (f(k).i / real(SPEC_N), f(k).q / real(SPEC_N));
        end loop;
        return f;
    end function;

    function lines_shift(x : spec_lines; eps : real) return spec_lines is
        variable t : spec_lines;
        variable ph, c, s : real;
    begin
        if eps = 0.0 then
            return x;
        end if;
        if abs(eps) >= real(SPEC_N / 2) then
            return LINES_ZERO;                              -- another channel: outside this grid
        end if;
        t := lines_to_time(x);
        for n in t'range loop
            ph := 2.0 * MATH_PI * eps * real(n) / real(SPEC_N);
            c := cos(ph);
            s := sin(ph);
            t(n) := (t(n).i * c - t(n).q * s, t(n).i * s + t(n).q * c);
        end loop;
        return time_to_lines(t);
    end function;

    function spec_regrid(s : rf_spectrum; freq : real; t0 : real) return rf_spectrum is
        variable r : rf_spectrum := s;
        variable eps, ph : real;
    begin
        if spec_is_silent(s) then
            return spec_silent(s.seq + 1);
        end if;
        if s.freq = freq then
            return s;
        end if;
        eps := (s.freq - freq) / s.df;
        ph := 2.0 * MATH_PI * ((s.freq - freq) * t0 mod 1.0);         -- the offset's phase at the start of the event
        r.h := lines_rotate(lines_shift(s.h, eps), ph);
        r.v := lines_rotate(lines_shift(s.v, eps), ph);
        r.freq := freq;
        return r;
    end function;

    function spec_add(a, b : rf_spectrum; t0 : real) return rf_spectrum is
        variable r : rf_spectrum := a;
        variable o : rf_spectrum;
    begin
        if spec_is_silent(b) then
            if spec_is_silent(a) then
                return spec_silent((a.seq + b.seq) mod 1000000000 + 1);
            end if;
            r.seq := (a.seq + b.seq) mod 1000000000 + 1;
            return r;
        end if;
        if spec_is_silent(a) then
            r := b;
            r.seq := (a.seq + b.seq) mod 1000000000 + 1;
            return r;
        end if;
        assert a.df = b.df report "spec_add: the two signals have different line spacings" severity failure;
        o := spec_regrid(b, a.freq, t0);
        for k in r.h'range loop
            r.h(k) := (a.h(k).i + o.h(k).i, a.h(k).q + o.h(k).q);
            r.v(k) := (a.v(k).i + o.v(k).i, a.v(k).q + o.v(k).q);
        end loop;
        r.seq := (a.seq + b.seq) mod 1000000000 + 1;
        return r;
    end function;

    function rf_distance(a, b : rf_position) return real is
    begin
        return sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2);
    end function;

    function arena_resolve(drv : rf_spectrum_vector; pos : rf_position_vector; t0 : real) return rf_spectrum_vector is
        variable r : rf_spectrum_vector(drv'range);
        variable acc : rf_spectrum;
    begin
        for i in drv'range loop
            acc := spec_silent(1);
            for j in drv'range loop
                if j /= i then
                    acc := spec_add(acc, spec_friis(drv(j), rf_distance(pos(i), pos(j))), t0);
                end if;
            end loop;
            r(i) := acc;
        end loop;
        return r;
    end function;

    function spec_echo(s : rf_spectrum; distance : real; rcs : real) return rf_spectrum is
        variable r : rf_spectrum := s;
        variable a, f, ph, c, sn : real;
    begin
        if spec_is_silent(s) or distance <= 0.0 then
            return spec_silent(s.seq + 1);
        end if;
        a := sqrt(4.0 * MATH_PI * rcs) / (4.0 * MATH_PI * distance);     -- the same at every line
        for k in r.h'range loop
            f := s.freq + spec_line_offset(k, s.df);
            ph := -2.0 * MATH_PI * (f * distance / SPEED_OF_LIGHT mod 1.0);
            c := a * cos(ph);
            sn := a * sin(ph);
            r.h(k) := (s.h(k).i * c - s.h(k).q * sn, s.h(k).i * sn + s.h(k).q * c);
            r.v(k) := (s.v(k).i * c - s.v(k).q * sn, s.v(k).i * sn + s.v(k).q * c);
        end loop;
        return r;
    end function;

    function arena_field(drv : rf_spectrum_vector; pos : rf_position_vector; spos : rf_position_vector;
                         t0 : real) return rf_spectrum_vector is
        variable field : rf_spectrum_vector(spos'range);
        variable acc : rf_spectrum;
    begin
        for s in spos'range loop                       -- what arrives at each scatterer
            acc := spec_silent(1);
            for j in drv'range loop
                acc := spec_add(acc, spec_friis(drv(j), rf_distance(spos(s), pos(j))), t0);
            end loop;
            field(s) := acc;
        end loop;
        return field;
    end function;

    function arena_hear(i : natural; drv : rf_spectrum_vector; pos : rf_position_vector; plat : integer_vector;
                        spos : rf_position_vector; srcs : real_vector; field : rf_spectrum_vector;
                        t0 : real) return rf_spectrum is
        variable acc : rf_spectrum := spec_silent(1);
    begin
        for j in drv'range loop
            if j /= i and not (plat(i) /= 0 and plat(i) = plat(j)) then
                acc := spec_add(acc, spec_friis(drv(j), rf_distance(pos(i), pos(j))), t0);
            end if;
        end loop;
        for s in spos'range loop
            acc := spec_add(acc, spec_echo(field(s), rf_distance(pos(i), spos(s)), srcs(s)), t0);
        end loop;
        return acc;
    end function;

    impure function arena_hear_now(i : natural; drv : rf_spectrum_vector; pos : rf_position_vector;
                                   plat : integer_vector) return rf_spectrum is
        variable none : rf_position_vector(0 to -1);
        variable rcs : real_vector(0 to -1);
        variable field : rf_spectrum_vector(0 to -1);
    begin
        return arena_hear(i, drv, pos, plat, none, rcs, field, sim_time);
    end function;

    function spec_friis_td(s : rf_spectrum; distance : real) return rf_spectrum is
        variable r : rf_spectrum := s;
        variable a, ph, c, sn : real;
    begin
        if spec_is_silent(s) or distance <= 0.0 then
            return spec_silent(s.seq + 1);
        end if;
        a := SPEED_OF_LIGHT / (4.0 * MATH_PI * distance * s.freq);
        ph := -2.0 * MATH_PI * (s.freq * distance / SPEED_OF_LIGHT mod 1.0);
        c := a * cos(ph);
        sn := a * sin(ph);
        for k in r.h'range loop
            r.h(k) := (s.h(k).i * c - s.h(k).q * sn, s.h(k).i * sn + s.h(k).q * c);
            r.v(k) := (s.v(k).i * c - s.v(k).q * sn, s.v(k).i * sn + s.v(k).q * c);
        end loop;
        return r;
    end function;

    function arena_hear_td_now(i : natural; drv : rf_spectrum_vector; pos : rf_position_vector;
                               plat : integer_vector) return rf_spectrum is
        variable acc : rf_spectrum := spec_silent(1);
    begin
        for j in drv'range loop
            if j /= i and not (plat(i) /= 0 and plat(i) = plat(j)) then
                acc := spec_add(acc, spec_friis_td(drv(j), rf_distance(pos(i), pos(j))), 0.0);
            end if;
        end loop;
        return acc;
    end function;

    function arena_hear_wifi_now(i : natural; drv : rf_spectrum_vector; pos : rf_position_vector;
                                 plat : integer_vector; tune : real_vector) return rf_spectrum is
        variable acc : rf_spectrum := spec_silent(1);
        variable s : rf_spectrum;
    begin
        for j in drv'range loop
            if j /= i and not (plat(i) /= 0 and plat(i) = plat(j)) then
                s := spec_friis_td(drv(j), rf_distance(pos(i), pos(j)));
                if tune(i) > 0.0 then
                    s := spec_regrid(s, tune(i), 0.0);      -- onto the listener's grid, before it is added
                end if;
                acc := spec_add(acc, s, 0.0);
            end if;
        end loop;
        return acc;
    end function;

    function wifi_space_delay(i, j : natural; pos : rf_position_vector; plat : integer_vector;
                              tune : real_vector) return time is
    begin
        return free_space_delay(i, j, pos, plat);
    end function;

    impure function wire_hear(i : natural; drv : rf_spectrum_vector) return rf_spectrum is
        variable acc : rf_spectrum := spec_silent(1);
    begin
        for j in drv'range loop
            if j /= i then
                acc := spec_add(acc, drv(j), sim_time);
            end if;
        end loop;
        return acc;
    end function;

    function arena_resolve(drv : rf_spectrum_vector; pos : rf_position_vector; plat : integer_vector;
                           spos : rf_position_vector; srcs : real_vector; t0 : real) return rf_spectrum_vector is
        variable r : rf_spectrum_vector(drv'range);
        variable field : rf_spectrum_vector(spos'range);
    begin
        field := arena_field(drv, pos, spos, t0);
        for i in drv'range loop
            r(i) := arena_hear(i, drv, pos, plat, spos, srcs, field, t0);
        end loop;
        return r;
    end function;

    function wire_resolve(drv : rf_spectrum_vector; t0 : real) return rf_spectrum_vector is
        variable r : rf_spectrum_vector(drv'range);
        variable acc : rf_spectrum;
    begin
        for i in drv'range loop
            acc := spec_silent(1);
            for j in drv'range loop
                if j /= i then
                    acc := spec_add(acc, drv(j), t0);
                end if;
            end loop;
            r(i) := acc;
        end loop;
        return r;
    end function;
    function fed_encode(x : rf_spectrum) return real_vector is
        variable v : real_vector(0 to 4 * SPEC_N + 2);
    begin
        for k in 0 to SPEC_N - 1 loop
            v(2 * k) := x.h(k).i;
            v(2 * k + 1) := x.h(k).q;
            v(2 * SPEC_N + 2 * k) := x.v(k).i;
            v(2 * SPEC_N + 2 * k + 1) := x.v(k).q;
        end loop;
        v(4 * SPEC_N) := x.freq;
        v(4 * SPEC_N + 1) := x.df;
        v(4 * SPEC_N + 2) := real(x.seq);
        return v;
    end function;

    function fed_decode(v : real_vector; proto : rf_spectrum) return rf_spectrum is
        constant b : integer := v'low;
        variable s : rf_spectrum;
    begin
        for k in 0 to SPEC_N - 1 loop
            s.h(k) := (i => v(b + 2 * k), q => v(b + 2 * k + 1));
            s.v(k) := (i => v(b + 2 * SPEC_N + 2 * k), q => v(b + 2 * SPEC_N + 2 * k + 1));
        end loop;
        s.freq := v(b + 4 * SPEC_N);
        s.df := v(b + 4 * SPEC_N + 1);
        s.seq := natural(v(b + 4 * SPEC_N + 2));
        return s;
    end function;

    function fed_encode(x : rf_position) return real_vector is
    begin
        return (x.x, x.y, x.z);
    end function;

    function fed_decode(v : real_vector; proto : rf_position) return rf_position is
    begin
        return (v(v'low), v(v'low + 1), v(v'low + 2));
    end function;

    function free_space_delay(i, j : natural; pos : rf_position_vector; plat : integer_vector) return time is
        constant C0 : real := 299792458.0;
    begin
        return 1 sec * (rf_distance(pos(i), pos(j)) / C0);
    end function;

end package body;
