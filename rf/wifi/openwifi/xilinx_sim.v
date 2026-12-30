// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// SPDX-FileCopyrightText: 2026 D. Kevin Cameron
// Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
//
// Stand-ins for the Xilinx parts openwifi's receiver instantiates, by the settings in its .xci files.  Behaviour only.
// The delays are the .xci's where it has them (multiplier 3, dividers 36 and 38).  Two it does not have:
//   VITERBI_DELAY  inputs from a bit going in to it coming out: 2 x the traceback length of 84 ("reduced latency")
//   FFT_DELAY      clocks from the 64th sample in to the first line out: a guess
// Both only move the time a frame is reported at; rx_check.py --delays shows it.
//   FFT_DEAF       clocks after a reset in which the FFT is not ready and takes nothing.  An assumption: when a frame ends
//                  with the next symbol loading, openwifi's rotator still sends 3 samples in the 3 clocks after the reset
//                  for the next frame.  With 0 here they shift that frame by 3 samples and it is lost (48 Mb/s, some lengths).
`timescale 1ns/1ps
`ifndef VITERBI_DELAY
`define VITERBI_DELAY 168
`endif
`ifndef FFT_DELAY
`define FFT_DELAY 130
`endif
`ifndef FFT_DEAF
`define FFT_DEAF 8
`endif

// One clock; first word falls through.  Two more words than WRITE_DEPTH fit, as in Xilinx's.  Not busy after a reset.
module xpm_fifo_sync #(
    parameter DOUT_RESET_VALUE = "0", ECC_MODE = "no_ecc", FIFO_MEMORY_TYPE = "auto", READ_MODE = "std", USE_ADV_FEATURES = "0707",
    parameter FIFO_READ_LATENCY = 1, FIFO_WRITE_DEPTH = 2048, FULL_RESET_VALUE = 0, PROG_EMPTY_THRESH = 10, PROG_FULL_THRESH = 10,
    parameter RD_DATA_COUNT_WIDTH = 1, READ_DATA_WIDTH = 32, WAKEUP_TIME = 0, WRITE_DATA_WIDTH = 32, WR_DATA_COUNT_WIDTH = 1
) (
    input sleep, input rst, input wr_clk, input wr_en, input [WRITE_DATA_WIDTH-1:0] din,
    output full, output prog_full, output [WR_DATA_COUNT_WIDTH-1:0] wr_data_count, output overflow, output wr_rst_busy,
    output almost_full, output wr_ack, input rd_en, output [READ_DATA_WIDTH-1:0] dout, output empty, output prog_empty,
    output [RD_DATA_COUNT_WIDTH-1:0] rd_data_count, output underflow, output rd_rst_busy, output almost_empty, output data_valid,
    input injectsbiterr, input injectdbiterr, output sbiterr, output dbiterr
);
    localparam ROOM = FIFO_WRITE_DEPTH + 2;
    reg [WRITE_DATA_WIDTH-1:0] mem [0:ROOM-1];
    integer rd, wr, n;
    wire put = wr_en & ~full, get = rd_en & ~empty;
    initial begin
        rd = 0; wr = 0; n = 0;
        if (READ_MODE != "fwft" || READ_DATA_WIDTH != WRITE_DATA_WIDTH) begin
            $display("xpm_fifo_sync: only fwft, and one width"); $finish;
        end
    end
    assign full = n >= ROOM, empty = n == 0, data_valid = n != 0, dout = mem[rd];
    assign wr_data_count = n[WR_DATA_COUNT_WIDTH-1:0], rd_data_count = n[RD_DATA_COUNT_WIDTH-1:0];
    assign almost_full = n >= ROOM - 1, almost_empty = n <= 1, prog_full = n >= PROG_FULL_THRESH, prog_empty = n <= PROG_EMPTY_THRESH;
    assign {wr_rst_busy, rd_rst_busy, sbiterr, dbiterr, overflow, underflow, wr_ack} = 0;
    always @(posedge wr_clk)
        if (rst) begin
            rd <= 0; wr <= 0; n <= 0;
        end else begin
            if (put) begin
                mem[wr] <= din;
                wr <= wr == ROOM - 1 ? 0 : wr + 1;
            end
            if (get)
                rd <= rd == ROOM - 1 ? 0 : rd + 1;
            n <= n + (put ? 1 : 0) - (get ? 1 : 0);
        end
endmodule

// cmpy 6.0: {imaginary, real}; 32 of the product's 33 bits, the lowest cut off
module complex_multiplier (
    input aclk, input s_axis_a_tvalid, input [31:0] s_axis_a_tdata, input s_axis_b_tvalid, input [31:0] s_axis_b_tdata,
    output m_axis_dout_tvalid, output [63:0] m_axis_dout_tdata
);
    wire signed [15:0] ar = s_axis_a_tdata[15:0], ai = s_axis_a_tdata[31:16], br = s_axis_b_tdata[15:0], bi = s_axis_b_tdata[31:16];
    wire signed [32:0] re = ar * br - ai * bi, im = ar * bi + ai * br;
    reg [64:0] d1 = 0, d2 = 0, d3 = 0;
    always @(posedge aclk) begin
        d1 <= {s_axis_a_tvalid & s_axis_b_tvalid, im[32:1], re[32:1]};
        d2 <= d1;
        d3 <= d2;
    end
    assign {m_axis_dout_tvalid, m_axis_dout_tdata} = d3;
endmodule

// The result of a division `DELAY` clocks later
module div_delay #(parameter W = 32, DELAY = 36) (input clk, input valid, input [W-1:0] x, output out_valid, output [W-1:0] y);
    reg [W-1:0] mem [0:DELAY-1];
    reg [DELAY-1:0] v = 0;
    integer at = 0;
    assign out_valid = v[DELAY-1], y = mem[at];
    always @(posedge clk) begin
        v <= {v[DELAY-2:0], valid};
        mem[at] <= x;
        at <= at == DELAY - 1 ? 0 : at + 1;
    end
endmodule

// div_gen 5.1, signed 32 / 24; what the wrapper of this name in openwifi takes from it, the quotient
module div_gen (input clk, input [31:0] dividend, input [23:0] divisor, input input_strobe, output output_strobe, output [31:0] quotient);
    wire signed [31:0] a = dividend, b = {{8{divisor[23]}}, divisor};
    wire signed [31:0] q = b == 0 ? -1 : a / b;
    div_delay #(32, 36) d (clk, input_strobe, q, output_strobe, quotient);
endmodule

// div_gen 5.1, signed 32 / 40, 28 fractional bits, one of them the sign: {quotient, fraction}, both toward zero
module div_for_rotafft (
    input aclk, input s_axis_divisor_tvalid, input [39:0] s_axis_divisor_tdata, input s_axis_dividend_tvalid,
    input [31:0] s_axis_dividend_tdata, output m_axis_dout_tvalid, output [63:0] m_axis_dout_tdata
);
    wire signed [71:0] a = {{40{s_axis_dividend_tdata[31]}}, s_axis_dividend_tdata};
    wire signed [71:0] b = {{32{s_axis_divisor_tdata[39]}}, s_axis_divisor_tdata};
    wire signed [71:0] q = b == 0 ? -1 : a / b;
    wire signed [71:0] f = b == 0 ? 0 : ((a - q * b) <<< 27) / b;
    div_delay #(64, 36) d (aclk, s_axis_divisor_tvalid & s_axis_dividend_tvalid, {q[35:0], f[27:0]}, m_axis_dout_tvalid, m_axis_dout_tdata);
endmodule

// div_gen 5.1, unsigned 34 / 25, 2 fractional bits
module div_gen_csi_over_nova (
    input aclk, input s_axis_divisor_tvalid, input [31:0] s_axis_divisor_tdata, input s_axis_dividend_tvalid,
    input [39:0] s_axis_dividend_tdata, output m_axis_dout_tvalid, output [39:0] m_axis_dout_tdata
);
    wire [39:0] a = {4'b0, s_axis_dividend_tdata[33:0], 2'b0}, b = {15'b0, s_axis_divisor_tdata[24:0]};
    div_delay #(40, 38) d (aclk, s_axis_divisor_tvalid & s_axis_dividend_tvalid, b == 0 ? {4'b0, {36{1'b1}}} : a / b, m_axis_dout_tvalid, m_axis_dout_tdata);
endmodule

// xfft 9.1: 64 points, forward, unscaled (23 bits), natural order.  Its own arithmetic is exact and cut off once at the
// end; Xilinx's cuts off in every stage.  Streaming: up to 8 symbols on their way through.
module xfft_v9 (
    input aclk, input aresetn, input [7:0] s_axis_config_tdata, input s_axis_config_tvalid, output s_axis_config_tready,
    input [31:0] s_axis_data_tdata, input s_axis_data_tvalid, output s_axis_data_tready, input s_axis_data_tlast,
    output [47:0] m_axis_data_tdata, output m_axis_data_tvalid, input m_axis_data_tready, output m_axis_data_tlast,
    output event_frame_started, output event_tlast_unexpected, output event_tlast_missing, output event_status_channel_halt,
    output event_data_in_channel_halt, output event_data_out_channel_halt
);
    real c [0:63], s [0:63], xr [0:63], xi [0:63], sr, si;
    reg signed [22:0] yr [0:511], yi [0:511];
    integer due [0:7];                       // clocks until its first line goes out
    integer deaf = 0, n = 0, k = 0, in = 0, out = 0, i, j, p;
    initial for (i = 0; i < 64; i = i + 1) begin
        c[i] = $cos(6.283185307179586 * i / 64.0);
        s[i] = $sin(6.283185307179586 * i / 64.0);
        due[i & 7] = 0;
    end
    assign s_axis_config_tready = 1, s_axis_data_tready = ready;
    assign {event_frame_started, event_tlast_unexpected, event_tlast_missing, event_status_channel_halt, event_data_in_channel_halt,
            event_data_out_channel_halt} = 0;
    reg valid = 0, last = 0, ready = 0;                 // the outputs change with `<=` only: the rest of the block is its own business
    reg [47:0] data = 0;
    assign m_axis_data_tvalid = valid, m_axis_data_tlast = last, m_axis_data_tdata = data;
    always @(posedge aclk)
        if (!aresetn) begin
            n = 0; k = 0; in = 0; out = 0; deaf = `FFT_DEAF; ready <= 0;
            valid <= 0; last <= 0;
        end else begin
            valid <= 0; last <= 0; ready <= deaf <= 1;
            for (i = 0; i < 8; i = i + 1) if (due[i] > 0) due[i] = due[i] - 1;
            if (in != out && due[out & 7] == 0) begin
                p = 64 * (out & 7) + k;
                valid <= 1; last <= k == 63;
                data <= {yi[p][22], yi[p], yr[p][22], yr[p]};
                k = k + 1;
                if (k == 64) begin k = 0; out = out + 1; end
            end
            if (deaf > 0) deaf = deaf - 1;
            else if (s_axis_data_tvalid) begin
                xr[n] = $itor($signed(s_axis_data_tdata[15:0]));
                xi[n] = $itor($signed(s_axis_data_tdata[31:16]));
                n = n + 1;
                if (n == 64) begin
                    if (in - out == 8) $display("xfft_v9: more than 8 symbols on their way");
                    for (i = 0; i < 64; i = i + 1) begin
                        sr = 0; si = 0;
                        for (j = 0; j < 64; j = j + 1) begin
                            p = (i * j) & 63;
                            sr = sr + xr[j] * c[p] + xi[j] * s[p];
                            si = si + xi[j] * c[p] - xr[j] * s[p];
                        end
                        yr[64 * (in & 7) + i] = $rtoi($floor(sr));
                        yi[64 * (in & 7) + i] = $rtoi($floor(si));
                    end
                    due[in & 7] = `FFT_DELAY; in = in + 1; n = 0;
                end
            end
        end
endmodule

// viterbi 9.1: K = 7, 133 and 171, 3 soft bits offset binary (0 the surest 0, 7 the surest 1), erasures, traceback of 84
// from the best state.  A bit comes out for a bit put in.  Not ready, and deaf, in the first clock after a reset: openwifi
// has an input of the frame before standing there, and its own remarks say when `tready` rises.
module viterbi_v7_0 (
    input aclk, input aresetn, input aclken, input [15:0] s_axis_data_tdata, input [7:0] s_axis_data_tuser, input s_axis_data_tvalid,
    output s_axis_data_tready, output [7:0] m_axis_data_tdata, output m_axis_data_tvalid
);
    localparam TB = 84, LATE = `VITERBI_DELAY - TB + 2;
    integer cost [0:63], next [0:63];
    reg [63:0] dec [0:127];
    reg [LATE-1:0] late = 0;
    reg out = 0, valid = 0, ready = 0;
    integer n = 0, i, a, b, least, best;
    reg [6:0] at;
    reg [5:0] st, p0, p1;
    integer v0, v1, w0, w1;
    initial for (i = 0; i < 64; i = i + 1) cost[i] = 0;
    assign s_axis_data_tready = ready, m_axis_data_tvalid = valid, m_axis_data_tdata = {7'b0, out};
    function integer branch(input [6:0] r, input integer z0, input integer o0, input integer z1, input integer o1);
        branch = (^(r & 7'b1011011) ? o0 : z0) + (^(r & 7'b1111001) ? o1 : z1);
    endfunction
    always @(posedge aclk)
        if (!aresetn) begin
            n = 0; valid <= 0; ready <= 0;
            for (i = 0; i < 64; i = i + 1) cost[i] = 0;
        end else if (aclken) begin
            valid <= 0;
            ready <= 1;
            if (s_axis_data_tvalid && ready) begin
                v0 = s_axis_data_tuser[0] ? 0 : {29'b0, s_axis_data_tdata[2:0]};    // what a 0 costs, and a 1
                w0 = s_axis_data_tuser[0] ? 0 : 7 - v0;
                v1 = s_axis_data_tuser[1] ? 0 : {29'b0, s_axis_data_tdata[10:8]};
                w1 = s_axis_data_tuser[1] ? 0 : 7 - v1;
                at = n[6:0];
                least = 32'h7fffffff; best = 0;
                for (i = 0; i < 64; i = i + 1) begin
                    p0 = {i[4:0], 1'b0}; p1 = {i[4:0], 1'b1};
                    a = cost[p0] + branch({i[5], p0}, v0, w0, v1, w1);
                    b = cost[p1] + branch({i[5], p1}, v0, w0, v1, w1);
                    dec[at][i[5:0]] = b < a;
                    next[i] = b < a ? b : a;
                    if (next[i] < least) begin least = next[i]; best = i; end
                end
                for (i = 0; i < 64; i = i + 1) cost[i] = next[i] - least;
                if (n >= TB - 1) begin
                    st = best[5:0];
                    for (i = 0; i < TB - 1; i = i + 1) begin
                        st = {st[4:0], dec[at][st]};
                        at = at - 1;
                    end
                    late = {late[LATE-2:0], st[5]};
                end
                if (n >= `VITERBI_DELAY) begin
                    out <= late[LATE-1];
                    valid <= 1;
                end
                n = n + 1;
            end
        end
endmodule

// A register at the source, then DEST_SYNC_FF of them at the destination.
module xpm_cdc_array_single #(parameter DEST_SYNC_FF = 4, INIT_SYNC_FF = 0, SIM_ASSERT_CHK = 0, SRC_INPUT_REG = 1, WIDTH = 2)
    (input src_clk, input [WIDTH-1:0] src_in, input dest_clk, output [WIDTH-1:0] dest_out);
    reg [WIDTH-1:0] src;
    reg [WIDTH-1:0] sync [0:DEST_SYNC_FF-1];
    integer k;
    initial begin
        src = 0;
        for (k = 0; k < DEST_SYNC_FF; k = k + 1) sync[k] = 0;
    end
    assign dest_out = sync[DEST_SYNC_FF-1];
    always @(posedge src_clk) src <= src_in;
    always @(posedge dest_clk) begin
        sync[0] <= SRC_INPUT_REG ? src : src_in;
        for (k = 1; k < DEST_SYNC_FF; k = k + 1) sync[k] <= sync[k-1];
    end
endmodule

// Only as gpio_status_rf_to_bb.v uses it: written and read at every clock, read faster than written, so it is a delay.
module xpm_fifo_async #(
    parameter DOUT_RESET_VALUE = "0", ECC_MODE = "no_ecc", FIFO_MEMORY_TYPE = "auto", READ_MODE = "std", USE_ADV_FEATURES = "0000",
    parameter CDC_SYNC_STAGES = 2, RELATED_CLOCKS = 0, FIFO_READ_LATENCY = 1, FIFO_WRITE_DEPTH = 16, FULL_RESET_VALUE = 0, PROG_EMPTY_THRESH = 10,
    parameter PROG_FULL_THRESH = 10, RD_DATA_COUNT_WIDTH = 1, READ_DATA_WIDTH = 8, WAKEUP_TIME = 0, WRITE_DATA_WIDTH = 8, WR_DATA_COUNT_WIDTH = 1
) (
    input sleep, input rst, input wr_clk, input wr_en, input [WRITE_DATA_WIDTH-1:0] din, output full, output prog_full,
    output [WR_DATA_COUNT_WIDTH-1:0] wr_data_count, output overflow, output wr_rst_busy, output almost_full, output wr_ack,
    input rd_clk, input rd_en, output reg [READ_DATA_WIDTH-1:0] dout, output empty, output prog_empty,
    output [RD_DATA_COUNT_WIDTH-1:0] rd_data_count, output underflow, output rd_rst_busy, output almost_empty, output data_valid,
    input injectsbiterr, input injectdbiterr, output sbiterr, output dbiterr
);
    reg [WRITE_DATA_WIDTH-1:0] wrote;
    reg [READ_DATA_WIDTH-1:0] sync [0:CDC_SYNC_STAGES-1];
    integer k;
    assign {full, prog_full, wr_data_count, overflow, wr_rst_busy, almost_full, wr_ack, empty, prog_empty, rd_data_count, underflow, rd_rst_busy,
            almost_empty, sbiterr, dbiterr} = 0;
    assign data_valid = 1;
    always @(posedge wr_clk) begin
        wrote <= rst ? 0 : din;
        if (!rst && (!wr_en || !rd_en)) begin
            $display("xpm_fifo_async: only for a stream without a pause"); $finish;
        end
    end
    always @(posedge rd_clk) begin
        sync[0] <= wrote;
        for (k = 1; k < CDC_SYNC_STAGES; k = k + 1) sync[k] <= sync[k-1];
        dout <= sync[CDC_SYNC_STAGES-1];
    end
endmodule

// One clock, a clock from address to data, write first at port A; port B is only read.
module xpm_memory_tdpram #(
    parameter ADDR_WIDTH_A = 6, ADDR_WIDTH_B = 6, AUTO_SLEEP_TIME = 0, BYTE_WRITE_WIDTH_A = 32, BYTE_WRITE_WIDTH_B = 32, CASCADE_HEIGHT = 0,
    parameter CLOCKING_MODE = "common_clock", ECC_MODE = "no_ecc", MEMORY_INIT_FILE = "none", MEMORY_INIT_PARAM = "0", MEMORY_OPTIMIZATION = "true",
    parameter MEMORY_PRIMITIVE = "auto", MEMORY_SIZE = 2048, MESSAGE_CONTROL = 0, READ_DATA_WIDTH_A = 32, READ_DATA_WIDTH_B = 32, READ_LATENCY_A = 2,
    parameter READ_LATENCY_B = 2, READ_RESET_VALUE_A = "0", READ_RESET_VALUE_B = "0", RST_MODE_A = "SYNC", RST_MODE_B = "SYNC", SIM_ASSERT_CHK = 0,
    parameter USE_EMBEDDED_CONSTRAINT = 0, USE_MEM_INIT = 1, WAKEUP_TIME = "disable_sleep", WRITE_DATA_WIDTH_A = 32, WRITE_DATA_WIDTH_B = 32,
    parameter WRITE_MODE_A = "no_change", WRITE_MODE_B = "no_change"
) (
    input sleep, input clka, input rsta, input ena, input regcea, input wea, input [ADDR_WIDTH_A-1:0] addra, input [WRITE_DATA_WIDTH_A-1:0] dina,
    input injectsbiterra, input injectdbiterra, output reg [READ_DATA_WIDTH_A-1:0] douta, output sbiterra, output dbiterra,
    input clkb, input rstb, input enb, input regceb, input web, input [ADDR_WIDTH_B-1:0] addrb, input [WRITE_DATA_WIDTH_B-1:0] dinb,
    input injectsbiterrb, input injectdbiterrb, output reg [READ_DATA_WIDTH_B-1:0] doutb, output sbiterrb, output dbiterrb
);
    localparam WORDS = MEMORY_SIZE / WRITE_DATA_WIDTH_A;
    reg [WRITE_DATA_WIDTH_A-1:0] mem [0:WORDS-1];
    initial if (READ_LATENCY_A != 1 || READ_LATENCY_B != 1 || READ_DATA_WIDTH_A != WRITE_DATA_WIDTH_A || READ_DATA_WIDTH_B != WRITE_DATA_WIDTH_A) begin
        $display("xpm_memory_tdpram: only a latency of 1, and one width"); $finish;
    end
    assign {sbiterra, dbiterra, sbiterrb, dbiterrb} = 0;
    always @(posedge clka) begin
        if (ena && wea) mem[addra] <= dina;
        if (rsta) douta <= 0;
        else if (ena) douta <= wea ? dina : mem[addra];
        if (rstb) doutb <= 0;
        else if (enb) doutb <= mem[addrb];
        if (web) begin
            $display("xpm_memory_tdpram: port B is not written"); $finish;
        end
    end
endmodule
