// Clean-room Verilog-2005 im2col address generator for Trion T8F49.
// Computes activation strip byte address and padding flag for a 3x3 convolution
// tap (ic_local, ky, kx) across a sequence of output positions, using adders
// and shifts only (zero hard multipliers).

`timescale 1ns / 1ps
`default_nettype none

module im2col_feed #(
    parameter integer AW = 11,
    parameter integer CW = 10
) (
    input  wire                 clk,

    // Layer geometry (stable across a block)
    input  wire signed [CW-1:0] cfg_H,
    input  wire signed [CW-1:0] cfg_W,
    input  wire signed [CW-1:0] cfg_OW,
    input  wire                 cfg_stride2,
    input  wire        [AW-1:0] cfg_strip_rw,

    // Sweep initialization
    input  wire                 load,
    input  wire        [CW-1:0] ld_oy,
    input  wire        [CW-1:0] ld_ox,
    input  wire        [1:0]    ld_ky,
    input  wire        [1:0]    ld_kx,
    input  wire        [AW-1:0] ld_base,

    // Sweep advance and combinational output for current position
    input  wire                 step,
    output wire        [AW-1:0] addr,
    output wire                 zero
);

    // Pre-computed output-width bounds (keeps subtraction off the sweep path)
    reg signed [CW-1:0] ow_last;
    reg signed [CW-1:0] ow_penult;
    reg                 ow_is_one;

    always @(posedge clk) begin
        ow_last   <= cfg_OW - 1;
        ow_penult <= cfg_OW - 2;
        ow_is_one <= (cfg_OW == 1);
    end

    // Active sweep coordinates (signed so pad=-1 compares cleanly against 0)
    reg signed [CW-1:0] cur_oy;
    reg signed [CW-1:0] cur_ox;
    reg signed [CW-1:0] cur_iy;
    reg signed [CW-1:0] cur_ix;
    reg signed [CW-1:0] row_start_ix;
    reg        [AW-1:0] row_base;
    reg        [AW-1:0] row_stride;
    reg                 at_row_end;

    wire signed [CW-1:0] ky_ext = {{(CW-2){1'b0}}, ld_ky};
    wire signed [CW-1:0] kx_ext = {{(CW-2){1'b0}}, ld_kx};
    wire signed [CW-1:0] ld_oy_s = $signed(ld_oy);
    wire signed [CW-1:0] ld_ox_s = $signed(ld_ox);

    wire signed [CW-1:0] oy_strided = cfg_stride2 ? {ld_oy_s[CW-2:0], 1'b0} : ld_oy_s;
    wire signed [CW-1:0] ox_strided = cfg_stride2 ? {ld_ox_s[CW-2:0], 1'b0} : ld_ox_s;
    wire signed [CW-1:0] step_delta = cfg_stride2 ? 2 : 1;

    always @(posedge clk) begin
        if (load) begin
            cur_oy       <= ld_oy_s;
            cur_ox       <= ld_ox_s;
            cur_iy       <= oy_strided + ky_ext - 1;
            cur_ix       <= ox_strided + kx_ext - 1;
            row_start_ix <= kx_ext - 1;
            row_base     <= ld_base;
            row_stride   <= cfg_stride2 ? {cfg_strip_rw[AW-2:0], 1'b0} : cfg_strip_rw;
            at_row_end   <= (ld_ox_s == ow_last);
        end else if (step) begin
            at_row_end <= at_row_end ? ow_is_one : (cur_ox == ow_penult);
            if (at_row_end) begin
                cur_ox   <= 0;
                cur_oy   <= cur_oy + 1;
                cur_ix   <= row_start_ix;
                cur_iy   <= cur_iy + step_delta;
                row_base <= row_base + row_stride;
            end else begin
                cur_ox <= cur_ox + 1;
                cur_ix <= cur_ix + step_delta;
            end
        end
    end

    wire iy_in_bounds = (cur_iy >= 0) && (cur_iy < cfg_H);
    wire ix_in_bounds = (cur_ix >= 0) && (cur_ix < cfg_W);

    assign zero = !(iy_in_bounds && ix_in_bounds);
    assign addr = row_base + {{(AW-CW){1'b0}}, cur_ix};

endmodule

`default_nettype wire
