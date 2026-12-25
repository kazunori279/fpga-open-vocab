// Clean-room Verilog-2005 top level for Configuration A (1 forward lane, 1 back).
// Target: Efinix Trion T8F49C2.

`timescale 1ns / 1ps
`default_nettype none

module gemm_top #(
    parameter integer NMAC     = 8,
    parameter integer ADEPTH   = 256,
    parameter integer WDEPTH   = 256,
    parameter integer STRIPD   = 2048,
    parameter integer AW       = 11,
    parameter integer CW       = 10,
    parameter integer PW       = 8,
    parameter integer GW       = 5,
    parameter integer KW       = 10,
    parameter integer RQ       = 0,
    parameter integer KPACK    = 0,
    parameter integer LED_DIV  = 22,
    parameter integer FLAG_DIV = 15
) (
    input  wire clk_32m,
    input  wire link_clk,
    input  wire link_mosi,
    output wire link_miso,
    output wire link_flag,
    output wire led_r_n,
    output wire led_g_n,
    output wire led_b_n
);

    wire signed [CW-1:0] cfg_H, cfg_W, cfg_OW, cfg_oy0, cfg_ox0;
    wire        [AW-1:0] cfg_strip_rw, cfg_strip_ch;
    wire        [PW-1:0] cfg_P;
    wire        [GW-1:0] cfg_QG;
    wire        [KW-1:0] cfg_K;
    wire                 cfg_stride2, cfg_unsigned_in, cfg_w4, cfg_rq;

    wire          act_we, wgt_we, wgt_rst, run, run_init, drain;
    wire [AW-1:0] act_addr;
    wire [7:0]    act_data, wgt_data;
    wire          busy, dout_valid, dout_ready;
    wire [31:0]   dout;
    wire          dbg_seen, dbg_err;
    wire [7:0]    led_r_duty, led_g_duty;
    wire          led_own;

    gemm_link #(
        .WIDTH(1), .AW(AW), .CW(CW), .PW(PW), .GW(GW), .KW(KW),
        .ACTMAX(STRIPD), .WGTMAX(WDEPTH * NMAC)
    ) u_link (
        .clk            (link_clk),
        .rx             (link_mosi),
        .tx             (link_miso),
        .cfg_H          (cfg_H),
        .cfg_W          (cfg_W),
        .cfg_OW         (cfg_OW),
        .cfg_stride2    (cfg_stride2),
        .cfg_strip_rw   (cfg_strip_rw),
        .cfg_strip_ch   (cfg_strip_ch),
        .cfg_oy0        (cfg_oy0),
        .cfg_ox0        (cfg_ox0),
        .cfg_unsigned_in(cfg_unsigned_in),
        .cfg_w4         (cfg_w4),
        .cfg_rq         (cfg_rq),
        .cfg_P          (cfg_P),
        .cfg_QG         (cfg_QG),
        .cfg_K          (cfg_K),
        .act_we         (act_we),
        .act_addr       (act_addr),
        .act_data       (act_data),
        .wgt_we         (wgt_we),
        .wgt_data       (wgt_data),
        .wgt_rst        (wgt_rst),
        .run            (run),
        .run_init       (run_init),
        .busy           (busy),
        .drain          (drain),
        .dout           (dout),
        .dout_valid     (dout_valid),
        .dout_ready     (dout_ready),
        .dbg_seen       (dbg_seen),
        .dbg_err        (dbg_err),
        .led_r_duty     (led_r_duty),
        .led_g_duty     (led_g_duty),
        .led_own        (led_own)
    );

    gemm_tile #(
        .NMAC(NMAC), .ADEPTH(ADEPTH), .WDEPTH(WDEPTH), .STRIPD(STRIPD),
        .AW(AW), .CW(CW), .PW(PW), .GW(GW), .KW(KW),
        .RQ(RQ), .KPACK(KPACK)
    ) u_tile (
        .clk            (link_clk),
        .cfg_H          (cfg_H),
        .cfg_W          (cfg_W),
        .cfg_OW         (cfg_OW),
        .cfg_stride2    (cfg_stride2),
        .cfg_strip_rw   (cfg_strip_rw),
        .cfg_strip_ch   (cfg_strip_ch),
        .cfg_oy0        (cfg_oy0),
        .cfg_ox0        (cfg_ox0),
        .cfg_unsigned_in(cfg_unsigned_in),
        .cfg_w4         (cfg_w4),
        .cfg_rq         (cfg_rq),
        .cfg_P          (cfg_P),
        .cfg_QG         (cfg_QG),
        .cfg_K          (cfg_K),
        .act_we         (act_we),
        .act_addr       (act_addr),
        .act_data       (act_data),
        .wgt_we         (wgt_we),
        .wgt_data       (wgt_data),
        .wgt_rst        (wgt_rst),
        .run            (run),
        .run_init       (run_init),
        .busy           (busy),
        .drain          (drain),
        .dout           (dout),
        .dout_valid     (dout_valid),
        .dout_ready     (dout_ready)
    );

    // Free-running 32 MHz domain: heartbeat + D1 status/PWM score meter
    reg [LED_DIV:0] hb     = {(LED_DIV+1){1'b0}};
    reg [1:0]       seen_s = 2'b00;
    reg [1:0]       err_s  = 2'b00;
    reg [1:0]       own_s  = 2'b00;
    reg [7:0]       r_s0   = 8'h00, r_s1 = 8'h00;
    reg [7:0]       g_s0   = 8'h00, g_s1 = 8'h00;
    reg [7:0]       r_cur  = 8'h00, g_cur = 8'h00;

    wire slew_tick = ~|hb[14:0];

    always @(posedge clk_32m) begin
        hb     <= hb + 1'b1;
        seen_s <= {seen_s[0], dbg_seen};
        err_s  <= {err_s[0],  dbg_err};
        own_s  <= {own_s[0],  led_own};
        r_s0   <= led_r_duty;
        r_s1   <= r_s0;
        g_s0   <= led_g_duty;
        g_s1   <= g_s0;

        if (slew_tick) begin
            if (r_cur != r_s1) r_cur <= r_cur + ((r_cur < r_s1) ? 8'd1 : 8'hff);
            if (g_cur != g_s1) g_cur <= g_cur + ((g_cur < g_s1) ? 8'd1 : 8'hff);
        end
    end

    assign link_flag = hb[FLAG_DIV];

    wire r_pwm = (hb[7:0] < r_cur);
    wire g_pwm = (hb[7:0] < g_cur);

    assign led_r_n = own_s[1] ? (err_s[1] ? hb[LED_DIV] : ~r_pwm) : ~err_s[1];
    assign led_g_n = own_s[1] ? (err_s[1] ? 1'b1        : ~g_pwm) : hb[LED_DIV];
    assign led_b_n = own_s[1] ? 1'b1                              : ~seen_s[1];

endmodule

`default_nettype wire
