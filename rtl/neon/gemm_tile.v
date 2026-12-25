// Clean-room Verilog-2005 8-lane int8/int4 GEMM accelerator tile for Trion T8F49.
//
// Features:
//   - NMAC=8 parallel lanes mapped to the T8F49's 8 hard 18x18 multipliers
//   - Runtime cfg_w4: int8 (1 byte/lane) or int4 (2 sign-extended nibbles/byte)
//   - Parameter RQ=0/1 + runtime cfg_rq: dual-lane radix-8 CSA requantize
//     epilogue reading 6-byte {bias, M, s} entries from strip[STRIPD-256..1983]
//   - Parameter KPACK=0/1: two kx taps per cycle (DSP for tap0, 2-stage LE
//     shift-add multiplier for tap1, even/odd banked activation strip)

`timescale 1ns / 1ps
`default_nettype none

module gemm_tile #(
    parameter integer NMAC   = 8,
    parameter integer ADEPTH = 256,
    parameter integer WDEPTH = 256,
    parameter integer STRIPD = 2048,
    parameter integer AW     = 11,
    parameter integer CW     = 10,
    parameter integer PW     = 8,
    parameter integer GW     = 5,
    parameter integer KW     = 10,
    parameter integer DPIPE  = 0,
    parameter integer APACK  = 1,
    parameter integer WNIB   = 0,
    parameter integer RQ     = 0,
    parameter integer KPACK  = 0
) (
    input  wire                 clk,

    // Geometry configuration
    input  wire signed [CW-1:0] cfg_H,
    input  wire signed [CW-1:0] cfg_W,
    input  wire signed [CW-1:0] cfg_OW,
    input  wire                 cfg_stride2,
    input  wire        [AW-1:0] cfg_strip_rw,
    input  wire        [AW-1:0] cfg_strip_ch,
    input  wire        [CW-1:0] cfg_oy0,
    input  wire        [CW-1:0] cfg_ox0,
    input  wire                 cfg_unsigned_in,
    input  wire                 cfg_w4,
    input  wire                 cfg_rq,

    // Blocking configuration
    input  wire        [PW-1:0] cfg_P,
    input  wire        [GW-1:0] cfg_QG,
    input  wire        [KW-1:0] cfg_K,

    // Activation / RQP strip write port
    input  wire                 act_we,
    input  wire        [AW-1:0] act_addr,
    input  wire        [7:0]    act_data,

    // Weight stream write port
    input  wire                 wgt_we,
    input  wire        [7:0]    wgt_data,
    input  wire                 wgt_rst,

    // Execution control
    input  wire                 run,
    input  wire                 run_init,
    output wire                 busy,

    // Drain interface
    input  wire                 drain,
    output reg         [31:0]   dout,
    output reg                  dout_valid,
    input  wire                 dout_ready
);

    function integer clog2;
        input integer val;
        integer k;
        begin
            clog2 = 0;
            for (k = val - 1; k > 0; k = k >> 1)
                clog2 = clog2 + 1;
        end
    endfunction

    localparam integer AA     = clog2(ADEPTH);
    localparam integer WA     = clog2(WDEPTH);
    localparam integer JW     = clog2(NMAC);
    localparam integer ACCT   = 32 * NMAC;
    localparam integer WGTT   = 8 * NMAC;
    localparam integer WBYTES = NMAC;
    localparam integer BW     = clog2(WBYTES);
    localparam [BW-1:0] BLAST8 = WBYTES - 1;
    localparam [BW-1:0] BLAST4 = (WBYTES / 2) - 1;
    localparam [JW-1:0] JLAST  = NMAC - 1;

    localparam integer FLUSH_CYC = (KPACK == 0) ? 5 : 6;
    localparam integer RQBASE    = STRIPD - 256;
    localparam integer RQB       = 6;

    // Main tile FSM states
    localparam [2:0] ST_IDLE  = 3'd0,
                     ST_LOAD  = 3'd1,
                     ST_SWEEP = 3'd2,
                     ST_FLUSH = 3'd3,
                     ST_DISS  = 3'd4,
                     ST_DWAIT = 3'd5,
                     ST_DHOLD = 3'd6,
                     ST_DMUX  = 3'd7;

    reg [2:0] state = ST_IDLE;

    // ------------------------------------------------------------------------
    // Memories (inferred as Trion RAM_5K simple dual-port blocks)
    // ------------------------------------------------------------------------
    reg [ACCT-1:0] acc_mem [0:ADEPTH-1];
    reg [WGTT-1:0] wgt_mem [0:WDEPTH-1];

    // ------------------------------------------------------------------------
    // Weight stream loader (int8 or int4 nibble sign-extension on write)
    // ------------------------------------------------------------------------
    reg [WGTT-1:0] wgt_sr;
    reg [BW-1:0]   wgt_bidx = {BW{1'b0}};
    reg [WA-1:0]   wgt_wa   = {WA{1'b0}};

    wire [7:0] nib_lo = {{4{wgt_data[3]}}, wgt_data[3:0]};
    wire [7:0] nib_hi = {{4{wgt_data[7]}}, wgt_data[7:4]};

    wire [BW-1:0]   wgt_last_b = cfg_w4 ? BLAST4 : BLAST8;
    wire [WGTT-1:0] wgt_word_nx = cfg_w4 ? {nib_hi, nib_lo, wgt_sr[WGTT-1:16]}
                                         : {wgt_data,       wgt_sr[WGTT-1:8]};
    wire            wgt_commit = wgt_we && !wgt_rst && (wgt_bidx == wgt_last_b);

    always @(posedge clk) begin
        if (wgt_rst) begin
            wgt_bidx <= {BW{1'b0}};
            wgt_wa   <= {WA{1'b0}};
        end else if (wgt_we) begin
            wgt_sr <= wgt_word_nx;
            if (wgt_bidx == wgt_last_b) begin
                wgt_bidx <= {BW{1'b0}};
                wgt_wa   <= wgt_wa + 1'b1;
            end else begin
                wgt_bidx <= wgt_bidx + 1'b1;
            end
        end
    end

    // ------------------------------------------------------------------------
    // Loop counters and pre-registered bounds
    // ------------------------------------------------------------------------
    reg [KW-1:0] t_k;
    reg [1:0]    t_kx, t_ky;
    reg [GW-1:0] t_g;
    reg [PW-1:0] t_p;
    reg [WA-1:0] wgt_ptr;
    reg [2:0]    flush_cnt;
    reg          init_pass;

    reg [AW-1:0] base_ic, base_ky;
    wire [AW-1:0] tap_base = base_ic + base_ky;
    wire          kp_tail  = (t_kx == 2'd2);

    reg [KW-1:0] k_m1;
    reg [GW-1:0] qg_m1;
    reg [GW:0]   qg2;
    reg [PW-1:0] p_m1, p_m2;
    reg          p_one;

    reg last_tap, last_grp, last_pos;
    reg fl_now = 1'b0;
    reg fl_g, fl_k, fl_ky, fl_ic;

    // ------------------------------------------------------------------------
    // im2col address generators
    // ------------------------------------------------------------------------
    wire          feed_load = (state == ST_LOAD);
    wire          feed_step = (state == ST_SWEEP);
    wire [AW-1:0] feed_addr0;
    wire          feed_zero0;

    im2col_feed #(.AW(AW), .CW(CW)) u_feed0 (
        .clk          (clk),
        .cfg_H        (cfg_H),
        .cfg_W        (cfg_W),
        .cfg_OW       (cfg_OW),
        .cfg_stride2  (cfg_stride2),
        .cfg_strip_rw (cfg_strip_rw),
        .load         (feed_load),
        .ld_oy        (cfg_oy0),
        .ld_ox        (cfg_ox0),
        .ld_ky        (t_ky),
        .ld_kx        (t_kx),
        .ld_base      (tap_base),
        .step         (feed_step),
        .addr         (feed_addr0),
        .zero         (feed_zero0)
    );

    wire [AW-1:0] feed_addr1;
    wire          feed_zero1;

    generate
    if (KPACK != 0) begin : gen_feed1
        im2col_feed #(.AW(AW), .CW(CW)) u_feed1 (
            .clk          (clk),
            .cfg_H        (cfg_H),
            .cfg_W        (cfg_W),
            .cfg_OW       (cfg_OW),
            .cfg_stride2  (cfg_stride2),
            .cfg_strip_rw (cfg_strip_rw),
            .load         (feed_load),
            .ld_oy        (cfg_oy0),
            .ld_ox        (cfg_ox0),
            .ld_ky        (t_ky),
            .ld_kx        (t_kx + 2'd1),
            .ld_base      (tap_base),
            .step         (feed_step),
            .addr         (feed_addr1),
            .zero         (feed_zero1)
        );
    end else begin : gen_no_feed1
        assign feed_addr1 = {AW{1'b0}};
        assign feed_zero1 = 1'b1;
    end
    endgenerate

    // ------------------------------------------------------------------------
    // MAC pipeline registers
    // ------------------------------------------------------------------------
    reg [AA-1:0]   acc_ptr;

    reg            s1_val = 1'b0, s1_zero0, s1_zero1, s1_init;
    reg [AW-1:0]   s1_saddr0, s1_saddr1;
    reg [AA-1:0]   s1_aaddr;

    reg            s2_val = 1'b0, s2_zero0, s2_zero1, s2_init, s2_par;
    reg [AA-1:0]   s2_aaddr;
    reg [7:0]      strip_q_a, strip_q_b;
    reg [ACCT-1:0] acc_rd_q;
    reg [WGTT-1:0] wgt_tap0_q;
    reg [WGTT-1:0] wgt_rd_q;
    reg [WGTT-1:0] wgt_tap1_q;

    reg               s2b_val = 1'b0, s2b_init;
    reg [AA-1:0]      s2b_aaddr;
    reg [ACCT-1:0]    s2b_acc_q;
    reg signed [9:0]  a_q0, a_q1;

    reg               s2c_val = 1'b0, s2c_init;
    reg [AA-1:0]      s2c_aaddr;

    reg               s3_val = 1'b0;
    reg [AA-1:0]      s3_aaddr;
    reg [ACCT-1:0]    s3_acc;
    reg [ACCT-1:0]    s3_prod;

    reg               s4_val = 1'b0;
    reg [AA-1:0]      s4_aaddr;
    reg [ACCT-1:0]    s4_wr;

    wire [7:0] strip_byte0 = (KPACK == 0) ? strip_q_a : (s2_par ? strip_q_b : strip_q_a);
    wire [7:0] strip_byte1 = s2_par ? strip_q_a : strip_q_b;

    // ------------------------------------------------------------------------
    // Drain walk state
    // ------------------------------------------------------------------------
    reg [GW-1:0] d_g;
    reg [JW-1:0] d_j;
    reg [PW-1:0] d_p;
    reg [AA-1:0] d_addr;
    reg [AA-1:0] d_addr2;
    reg          d_end = 1'b0;

    wire last_pos_d  = (d_p == p_m1);
    wire last_pair_d = (d_p == p_m2);

    wire drain_mode = (state == ST_DISS) || (state == ST_DWAIT) ||
                      (state == ST_DHOLD) || ((DPIPE != 0) && (state == ST_DMUX));

    wire rq_second;
    wire [AA-1:0] acc_rd_addr = drain_mode ? (rq_second ? d_addr2 : d_addr)
                              : (KPACK == 0) ? s1_aaddr : s2_aaddr;

    reg [ACCT-1:0] acc_q2    = {ACCT{1'b0}};
    reg            r_last_p  = 1'b0;
    reg            r_last_pp = 1'b0;
    reg            r_last_j  = 1'b0;
    reg            r_last_g  = 1'b0;

    wire [ACCT-1:0] d_src   = (DPIPE != 0) ? acc_q2   : acc_rd_q;
    wire            d_lastp = (DPIPE != 0) ? r_last_p : last_pos_d;
    wire            d_lastj = (DPIPE != 0) ? r_last_j : (d_j == JLAST);
    wire            d_lastg = (DPIPE != 0) ? r_last_g : (d_g == qg_m1);

    // ------------------------------------------------------------------------
    // Requantize epilogue (RQ=1, runtime cfg_rq)
    // ------------------------------------------------------------------------
    localparam [4:0] RQ_FRESH = 5'd0,
                     RQ_PSEL  = 5'd4,
                     RQ_PADV  = 5'd6,
                     RQ_BIAS  = 5'd8,
                     RQ_PRE   = 5'd9,
                     RQ_MUX0  = 5'd10,
                     RQ_MUL0  = 5'd11,
                     RQ_PF0   = 5'd16,
                     RQ_RND   = 5'd17,
                     RQ_RES   = 5'd18,
                     RQ_SH1   = 5'd19,
                     RQ_SEL   = 5'd20,
                     RQ_SH2   = 5'd20,
                     RQ_LAST  = 5'd21,
                     RQ_DONE  = 5'd22;

    localparam integer RQE_ACC  = 0,
                       RQE_BIAS = 1,
                       RQE_PRE  = 2,
                       RQE_MUX  = 3,
                       RQE_MUL  = 4,
                       RQE_RND  = 5,
                       RQE_RES  = 6,
                       RQE_SH1  = 7,
                       RQE_SH2  = 8;

    wire rq_on   = (RQ != 0) && cfg_rq;
    wire rq_busy = (state == ST_DISS) || (state == ST_DWAIT) || (state == ST_DHOLD);
    wire rq_run  = rq_on && rq_busy;

    reg  [4:0]    rq_step  = RQ_DONE;
    reg  [47:0]   rq_par   = 48'd0;
    reg  [5:0]    rq_s     = 6'd0;
    reg  [49:0]   rq_rcq   = 50'd0;
    reg  [50:0]   rq_limq  = 51'd0;
    reg  [AW-1:0] rq_qb    = RQBASE[AW-1:0];
    reg           rq_newch = 1'b0;

    reg  [15:0]   rq_slot [0:1];
    reg  [1:0]    rq_sf    = 2'd0;
    reg  [1:0]    rq_se    = 2'd0;
    reg           rq_wsel  = 1'b0;
    reg           rq_rsel  = 1'b0;
    reg           rq_half  = 1'b0;
    reg           rq_end_c = 1'b0;

    wire          rq_pf = rq_newch && (rq_step >= RQ_PF0) && (rq_step < RQ_DONE);
    wire          rq_ld = rq_run && ((rq_step < 5'd6) || rq_pf);
    reg           rq_ldq = 1'b0;

    wire [AW-1:0] rq_pa = rq_qb + {{(AW-3){1'b0}}, rq_step[2:0]};

    reg rq_sec_q = 1'b0;
    assign rq_second = rq_sec_q;

    wire [AW-1:0] strip_rd_addr = rq_ld ? rq_pa : s1_saddr0;

    wire signed [27:0] rq_bias = {{4{rq_par[23]}}, rq_par[23:0]};
    wire signed [31:0] rq_accw = $signed(acc_rd_q[32*d_j +: 32]);

    reg  [8:0] rq_e0 = 9'd0;
    reg  [8:0] rq_e1 = 9'd0;
    wire [7:0] rq_code0, rq_code1;

    generate
    if (RQ != 0) begin : gen_rq_lanes
        neon_rq_lane u_rq0 (
            .clk(clk), .e(rq_e0),
            .acc_w(rq_accw), .bias(rq_bias), .mm(rq_par[41:24]), .ss(rq_s),
            .rcq(rq_rcq), .limq(rq_limq), .code(rq_code0)
        );
        neon_rq_lane u_rq1 (
            .clk(clk), .e(rq_e1),
            .acc_w(rq_accw), .bias(rq_bias), .mm(rq_par[41:24]), .ss(rq_s),
            .rcq(rq_rcq), .limq(rq_limq), .code(rq_code1)
        );
    end else begin : gen_no_rq_lanes
        assign rq_code0 = 8'd0;
        assign rq_code1 = 8'd0;
    end
    endgenerate

    // ------------------------------------------------------------------------
    // Activation sign/zero extension and MAC array
    // ------------------------------------------------------------------------
    wire signed [9:0] a_ext0 =
        s2_zero0        ? 10'sd0 :
        cfg_unsigned_in ? $signed({2'b00, strip_byte0})
                        : $signed({{2{strip_byte0[7]}}, strip_byte0});

    wire signed [9:0] a_ext1 =
        s2_zero1        ? 10'sd0 :
        cfg_unsigned_in ? $signed({2'b00, strip_byte1})
                        : $signed({{2{strip_byte1[7]}}, strip_byte1});

    // Two-half shift-add multiplier for KPACK=1 second tap (avoids DSP inference)
    function signed [17:0] shift_add_lo;
        input signed [9:0] a;
        input signed [7:0] w;
        reg signed [17:0] b0, b1, b2, b3;
        begin
            b0 = w[0] ? {{8{a[9]}}, a}       : 18'sd0;
            b1 = w[1] ? {{7{a[9]}}, a, 1'b0} : 18'sd0;
            b2 = w[2] ? {{6{a[9]}}, a, 2'b0} : 18'sd0;
            b3 = w[3] ? {{5{a[9]}}, a, 3'b0} : 18'sd0;
            shift_add_lo = (b0 + b1) + (b2 + b3);
        end
    endfunction

    function signed [17:0] shift_add_hi;
        input signed [9:0] a;
        input signed [7:0] w;
        reg signed [17:0] b4, b5, b6, b7;
        begin
            b4 = w[4] ? {{4{a[9]}}, a, 4'b0}  : 18'sd0;
            b5 = w[5] ? {{3{a[9]}}, a, 5'b0}  : 18'sd0;
            b6 = w[6] ? {{2{a[9]}}, a, 6'b0}  : 18'sd0;
            b7 = w[7] ? -{{1{a[9]}}, a, 7'b0} : 18'sd0;
            shift_add_hi = (b4 + b5) + (b6 + b7);
        end
    endfunction

    genvar j;
    generate
        for (j = 0; j < NMAC; j = j + 1) begin : gen_lane
            wire signed [7:0]  w0_j = $signed(wgt_tap0_q[8*j +: 8]);
            wire signed [17:0] p0_j = a_q0 * w0_j;

            if (KPACK == 0) begin : gen_k1
                always @(posedge clk) begin
                    if (s2b_val)
                        s3_prod[32*j +: 32] <= {{14{p0_j[17]}}, p0_j};
                end
            end else begin : gen_k2
                wire signed [7:0] w1_j = $signed(wgt_tap1_q[8*j +: 8]);

                reg signed [17:0] lo1_r, hi1_r;
                reg signed [17:0] p0_r;

                always @(posedge clk) begin
                    lo1_r <= shift_add_lo(a_q1, w1_j);
                    hi1_r <= shift_add_hi(a_q1, w1_j);
                    p0_r  <= p0_j;
                end

                wire signed [17:0] p1_j = lo1_r + hi1_r;
                wire signed [18:0] psum = {p0_r[17], p0_r} + {p1_j[17], p1_j};

                always @(posedge clk) begin
                    if (s2c_val)
                        s3_prod[32*j +: 32] <= {{13{psum[18]}}, psum};
                end
            end
        end
    endgenerate

    // Accumulate adder
    reg [ACCT-1:0] acc_sum;
    integer lane_i;
    always @* begin
        acc_sum = {ACCT{1'b0}};
        for (lane_i = 0; lane_i < NMAC; lane_i = lane_i + 1)
            acc_sum[32*lane_i +: 32] = s3_acc[32*lane_i +: 32] + s3_prod[32*lane_i +: 32];
    end

    // ------------------------------------------------------------------------
    // Activation strip memory (flat at KPACK=0, even/odd banked at KPACK=1)
    // ------------------------------------------------------------------------
    wire [AW-2:0] odd_raddr  = strip_rd_addr[AW-1:1];
    wire [AW-2:0] even_raddr = strip_rd_addr[0] ? s1_saddr1[AW-1:1] : strip_rd_addr[AW-1:1];

    generate
    if (KPACK == 0) begin : gen_strip_flat
        reg [7:0] strip_mem [0:STRIPD-1];
        always @(posedge clk) begin
            if (act_we)
                strip_mem[act_addr] <= act_data;
            strip_q_a <= strip_mem[strip_rd_addr];
        end
    end else begin : gen_strip_banked
        reg [7:0] strip_even [0:STRIPD/2-1];
        reg [7:0] strip_odd  [0:STRIPD/2-1];

        wire we_even = act_we && !act_addr[0];
        wire we_odd  = act_we &&  act_addr[0];

        always @(posedge clk) begin
            if (we_even)
                strip_even[act_addr[AW-1:1]] <= act_data;
            strip_q_a <= strip_even[even_raddr];
        end

        always @(posedge clk) begin
            if (we_odd)
                strip_odd[act_addr[AW-1:1]] <= act_data;
            strip_q_b <= strip_odd[odd_raddr];
        end
    end
    endgenerate

    // Accumulator BRAM
    always @(posedge clk) begin
        acc_rd_q <= acc_mem[acc_rd_addr];
        if (s4_val)
            acc_mem[s4_aaddr] <= s4_wr;
    end

    // Weight BRAM (single synchronous read register for clean RAM_5K inference)
    reg  [WA-1:0] wpair_addr;
    reg           wpair_req = 1'b0;
    reg           wcap_tap0 = 1'b0;
    wire          wpair_ph  = (KPACK != 0) && wpair_req;
    wire [WA-1:0] wgt_rd_addr = wpair_ph ? wpair_addr : wgt_ptr;
    wire          wgt_rd_en   = (state == ST_LOAD) || wpair_ph;

    generate
    if (KPACK == 0) begin : gen_wgt_single
        always @(posedge clk) begin
            if (wgt_commit)
                wgt_mem[wgt_wa] <= wgt_word_nx;
            if (state == ST_LOAD)
                wgt_tap0_q <= wgt_mem[wgt_ptr];
        end
    end else begin : gen_wgt_pair
        always @(posedge clk) begin
            if (wgt_commit)
                wgt_mem[wgt_wa] <= wgt_word_nx;
            if (wgt_rd_en)
                wgt_rd_q <= wgt_mem[wgt_rd_addr];
        end
        always @(posedge clk) begin
            wcap_tap0  <= (state == ST_LOAD);
            wgt_tap1_q <= wgt_rd_q;
            if (wcap_tap0)
                wgt_tap0_q <= wgt_rd_q;
        end
    end
    endgenerate

    // ------------------------------------------------------------------------
    // Requantize scheduler and 2-slot output buffer
    // ------------------------------------------------------------------------
    wire rq_pop = rq_on && (state == ST_DHOLD) && dout_ready;
    reg  rq_done_q = 1'b0;

    wire rq_take = rq_done_q &&
                   (!rq_sf[rq_wsel] ||
                    (rq_pop && rq_half && (rq_wsel == rq_rsel)));

    wire rq_adv = rq_run && ((rq_step == RQ_PADV) || rq_take);

    always @(posedge clk) begin
        if (RQ != 0) begin
            rq_ldq <= rq_ld;

            if (rq_ldq)
                rq_par <= {strip_byte0, rq_par[47:8]};

            rq_e0 <= 9'd0;
            if (rq_run) begin
                rq_e0[RQE_ACC]  <= (rq_step == RQ_PSEL - 5'd1) || (rq_step == RQ_SEL - 5'd1);
                rq_e0[RQE_BIAS] <= (rq_step == RQ_BIAS - 5'd1) || rq_take;
                rq_e0[RQE_PRE]  <= (rq_step == RQ_PRE  - 5'd1);
                rq_e0[RQE_MUX]  <= (rq_step >= RQ_MUX0 - 5'd1) && (rq_step < RQ_RND - 5'd1);
                rq_e0[RQE_MUL]  <= (rq_step >= RQ_MUL0 - 5'd1) && (rq_step < RQ_RND - 5'd1);
                rq_e0[RQE_RND]  <= (rq_step == RQ_RND  - 5'd1);
                rq_e0[RQE_RES]  <= (rq_step == RQ_RES  - 5'd1);
                rq_e0[RQE_SH1]  <= (rq_step == RQ_SH1  - 5'd1);
                rq_e0[RQE_SH2]  <= (rq_step == RQ_SH2  - 5'd1);
            end
            rq_e1    <= rq_e0;
            rq_sec_q <= rq_run && ((rq_step == RQ_PSEL - 5'd1) || (rq_step == RQ_SEL - 5'd1));

            if (rq_run) begin
                if (rq_step != RQ_DONE)
                    rq_step <= rq_step + 5'd1;

                if (rq_step == RQ_LAST)
                    rq_done_q <= 1'b1;

                if (rq_step == RQ_BIAS)
                    rq_s <= rq_par[47:42];
                else if (rq_step == RQ_PRE) begin
                    rq_rcq  <= 50'd1   << (rq_s - 6'd1);
                    rq_limq <= 51'd256 << rq_s;
                end

                if (rq_pop) begin
                    if (rq_half) begin
                        rq_half        <= 1'b0;
                        rq_sf[rq_rsel] <= 1'b0;
                        rq_rsel        <= ~rq_rsel;
                    end else begin
                        rq_half <= 1'b1;
                    end
                end

                if (rq_take) begin
                    rq_slot[rq_wsel] <= {rq_code1, rq_code0};
                    rq_sf[rq_wsel]   <= 1'b1;
                    rq_se[rq_wsel]   <= rq_end_c;
                    rq_wsel          <= ~rq_wsel;
                    rq_step          <= RQ_BIAS;
                    rq_done_q        <= 1'b0;
                end
            end

            if (rq_adv) begin
                rq_end_c <= r_last_pp && r_last_j && r_last_g;
                if (r_last_pp) begin
                    rq_qb    <= rq_qb + RQB[AW-1:0];
                    rq_newch <= 1'b1;
                end
            end
            if (rq_run && (rq_step == RQ_LAST))
                rq_newch <= 1'b0;

            if ((state == ST_IDLE) && !run && drain) begin
                rq_step   <= RQ_FRESH;
                rq_qb     <= RQBASE[AW-1:0];
                rq_newch  <= 1'b0;
                rq_wsel   <= 1'b0;
                rq_rsel   <= 1'b0;
                rq_half   <= 1'b0;
                rq_sf     <= 2'd0;
                rq_se     <= 2'd0;
                rq_done_q <= 1'b0;
                rq_e0     <= 9'd0;
            end
        end
    end

    wire       rq_avail = rq_sf[rq_rsel];
    wire [7:0] rq_byte  = rq_half ? rq_slot[rq_rsel][15:8] : rq_slot[rq_rsel][7:0];
    wire       rq_lastb = rq_se[rq_rsel] && rq_half;

    // ------------------------------------------------------------------------
    // Main control FSM and pipeline advance
    // ------------------------------------------------------------------------
    assign busy = (state != ST_IDLE);

    always @(posedge clk) begin
        // Pre-computed bounds
        k_m1  <= cfg_K  - 1'b1;
        qg_m1 <= cfg_QG - 1'b1;
        p_m1  <= cfg_P  - 1'b1;
        p_m2  <= cfg_P  - 2'd2;
        p_one <= (cfg_P == {{(PW-1){1'b0}}, 1'b1});
        qg2   <= {cfg_QG, 1'b0};

        last_tap <= (t_k == k_m1);
        last_grp <= (t_g == qg_m1);
        last_pos <= (t_p == p_m2) || p_one;

        fl_now <= (state == ST_FLUSH) && (flush_cnt == 3'd1);
        fl_g   <= !last_grp;
        fl_k   <=  last_grp && !last_tap;
        fl_ky  <=  last_grp && !last_tap && (t_kx == 2'd2) && (t_ky != 2'd2);
        fl_ic  <=  last_grp && !last_tap && (t_kx == 2'd2) && (t_ky == 2'd2);

        // Datapath pipeline progression
        s1_val    <= 1'b0;
        s2_val    <= s1_val;
        s2_zero0  <= s1_zero0;
        s2_zero1  <= s1_zero1;
        s2_init   <= s1_init;
        s2_aaddr  <= s1_aaddr;
        s2_par    <= strip_rd_addr[0];

        s2b_val   <= s2_val;
        s2b_init  <= s2_init;
        s2b_aaddr <= s2_aaddr;
        s2b_acc_q <= acc_rd_q;
        a_q0      <= a_ext0;
        a_q1      <= a_ext1;

        s2c_val   <= s2b_val;
        s2c_init  <= s2b_init;
        s2c_aaddr <= s2b_aaddr;

        s3_val    <= (KPACK == 0) ? s2b_val   : s2c_val;
        s3_aaddr  <= (KPACK == 0) ? s2b_aaddr : s2c_aaddr;
        s3_acc    <= ((KPACK == 0) ? s2b_init : s2c_init) ? {ACCT{1'b0}} : s2b_acc_q;

        s4_val    <= s3_val;
        s4_aaddr  <= s3_aaddr;
        s4_wr     <= acc_sum;

        // Hoisted ky / ic base updates
        if (fl_now && fl_ky) begin
            t_ky    <= t_ky + 2'd1;
            base_ky <= base_ky + cfg_strip_rw;
        end
        if (fl_now && fl_ic) begin
            t_ky    <= 2'd0;
            base_ky <= {AW{1'b0}};
            base_ic <= base_ic + cfg_strip_ch;
        end

        // RQ drain walk (pair-stepping, decoupled from link accept)
        if ((RQ != 0) && rq_on && drain_mode) begin
            r_last_p  <= last_pos_d;
            r_last_pp <= last_pair_d;
            r_last_j  <= (d_j == JLAST);
            r_last_g  <= (d_g == qg_m1);

            if (rq_adv) begin
                if (!r_last_pp) begin
                    d_p     <= d_p + 2'd2;
                    d_addr  <= d_addr  + {{(AA-GW-1){1'b0}}, qg2};
                    d_addr2 <= d_addr2 + {{(AA-GW-1){1'b0}}, qg2};
                end else begin
                    d_p <= {PW{1'b0}};
                    if (!r_last_j) begin
                        d_j     <= d_j + 1'b1;
                        d_addr  <= {{(AA-GW){1'b0}}, d_g};
                        d_addr2 <= {{(AA-GW){1'b0}}, d_g} + {{(AA-GW){1'b0}}, cfg_QG};
                    end else begin
                        d_j <= {JW{1'b0}};
                        if (!r_last_g) begin
                            d_g     <= d_g + 1'b1;
                            d_addr  <= {{(AA-GW){1'b0}}, d_g} + 1'b1;
                            d_addr2 <= {{(AA-GW){1'b0}}, d_g} + 1'b1 + {{(AA-GW){1'b0}}, cfg_QG};
                        end
                    end
                end
            end
        end

        case (state)
        ST_IDLE: begin
            dout_valid <= 1'b0;
            if (run) begin
                t_k       <= {KW{1'b0}};
                t_kx      <= 2'd0;
                t_ky      <= 2'd0;
                t_g       <= {GW{1'b0}};
                t_p       <= {PW{1'b0}};
                wgt_ptr   <= {WA{1'b0}};
                base_ic   <= {AW{1'b0}};
                base_ky   <= {AW{1'b0}};
                init_pass <= run_init;
                state     <= ST_LOAD;
            end else if (drain) begin
                d_g     <= {GW{1'b0}};
                d_j     <= {JW{1'b0}};
                d_p     <= {PW{1'b0}};
                d_addr  <= {AA{1'b0}};
                d_addr2 <= {{(AA-GW){1'b0}}, cfg_QG};
                d_end   <= 1'b0;
                state   <= ST_DISS;
            end
        end

        ST_LOAD: begin
            acc_ptr    <= {{(AA-GW){1'b0}}, t_g};
            t_p        <= {PW{1'b0}};
            last_pos   <= p_one;
            wgt_ptr    <= wgt_ptr + 1'b1;
            wpair_addr <= wgt_ptr + {{(WA-GW){1'b0}}, cfg_QG};
            wpair_req  <= 1'b1;
            state      <= ST_SWEEP;
        end

        ST_SWEEP: begin
            s1_val    <= 1'b1;
            s1_saddr0 <= feed_addr0;
            s1_zero0  <= feed_zero0;
            s1_saddr1 <= feed_addr1;
            s1_zero1  <= feed_zero1 || kp_tail;
            s1_aaddr  <= acc_ptr;
            s1_init   <= init_pass && (t_k == {KW{1'b0}});

            wpair_req <= 1'b0;
            acc_ptr   <= acc_ptr + {{(AA-GW){1'b0}}, cfg_QG};
            t_p       <= t_p + 1'b1;

            if (last_pos) begin
                flush_cnt <= FLUSH_CYC[2:0] - 3'd1;
                state     <= ST_FLUSH;
            end
        end

        ST_FLUSH: begin
            if (!fl_now) begin
                flush_cnt <= flush_cnt - 3'd1;
            end else if (fl_g) begin
                t_g   <= t_g + 1'b1;
                state <= ST_LOAD;
            end else if (fl_k) begin
                t_g  <= {GW{1'b0}};
                t_k  <= t_k + ((KPACK == 0) ? 1'b1 : (kp_tail ? 1'b1 : 2'd2));
                t_kx <= (KPACK == 0) ? ((t_kx != 2'd2) ? (t_kx + 2'd1) : 2'd0)
                                     : (kp_tail ? 2'd0 : 2'd2);
                if ((KPACK != 0) && !kp_tail)
                    wgt_ptr <= wgt_ptr + {{(WA-GW){1'b0}}, cfg_QG};
                state <= ST_LOAD;
            end else begin
                state <= ST_IDLE;
            end
        end

        ST_DISS: begin
            r_last_p  <= last_pos_d;
            r_last_pp <= last_pair_d;
            r_last_j  <= (d_j == JLAST);
            r_last_g  <= (d_g == qg_m1);
            state     <= ST_DWAIT;
        end

        ST_DWAIT: begin
            if (rq_on) begin
                if (rq_avail) begin
                    dout       <= {24'd0, rq_byte};
                    dout_valid <= 1'b1;
                    d_end      <= rq_lastb;
                    state      <= ST_DHOLD;
                end
            end else if (DPIPE != 0) begin
                acc_q2 <= acc_rd_q;
                state  <= ST_DMUX;
            end else begin
                dout       <= acc_rd_q[32*d_j +: 32];
                dout_valid <= 1'b1;
                state      <= ST_DHOLD;
            end
        end

        ST_DMUX: begin
            if (DPIPE != 0) begin
                dout       <= d_src[32*d_j +: 32];
                dout_valid <= 1'b1;
                state      <= ST_DHOLD;
            end else begin
                state <= ST_IDLE;
            end
        end

        ST_DHOLD: begin
            if (dout_ready) begin
                dout_valid <= 1'b0;
                if (rq_on) begin
                    state <= d_end ? ST_IDLE : ST_DWAIT;
                end else if (!d_lastp) begin
                    d_p    <= d_p + 1'b1;
                    d_addr <= d_addr + {{(AA-GW){1'b0}}, cfg_QG};
                    state  <= ST_DISS;
                end else begin
                    d_p <= {PW{1'b0}};
                    if (!d_lastj) begin
                        d_j    <= d_j + 1'b1;
                        d_addr <= {{(AA-GW){1'b0}}, d_g};
                        state  <= ST_DISS;
                    end else begin
                        d_j <= {JW{1'b0}};
                        if (!d_lastg) begin
                            d_g    <= d_g + 1'b1;
                            d_addr <= {{(AA-GW){1'b0}}, d_g} + 1'b1;
                            state  <= ST_DISS;
                        end else begin
                            state <= ST_IDLE;
                        end
                    end
                end
            end
        end

        default: state <= ST_IDLE;
        endcase
    end

endmodule

// ----------------------------------------------------------------------------
// Serial radix-8 carry-save requantize lane:
//   code = clamp(((acc + bias) * M + 2^(s-1)) >> s, 0, 255)
// ----------------------------------------------------------------------------
module neon_rq_lane (
    input  wire               clk,
    input  wire        [8:0]  e,
    input  wire signed [31:0] acc_w,
    input  wire signed [27:0] bias,
    input  wire        [17:0] mm,
    input  wire        [5:0]  ss,
    input  wire        [49:0] rcq,
    input  wire        [50:0] limq,
    output wire        [7:0]  code
);
    localparam integer E_ACC  = 0,
                       E_BIAS = 1,
                       E_PRE  = 2,
                       E_MUX  = 3,
                       E_MUL  = 4,
                       E_RND  = 5,
                       E_RES  = 6,
                       E_SH1  = 7,
                       E_SH2  = 8;

    reg signed [31:0] asel = 32'sd0;
    reg signed [27:0] a    = 28'sd0;
    reg signed [30:0] a3   = 31'sd0, a5 = 31'sd0, a7 = 31'sd0;
    reg signed [30:0] pp   = 31'sd0;
    reg        [17:0] m    = 18'd0;
    reg        [49:0] ps   = 50'd0, pc = 50'd0;
    reg        [49:0] p    = 50'd0;
    reg        [14:0] c15  = 15'd0;
    reg        [7:0]  f8   = 8'd0;
    reg               neg  = 1'b0, sat = 1'b0;

    // Radix-8 partial product mux (runs 1 cycle ahead of compressor)
    reg signed [30:0] pp_nx;
    always @* begin
        case (m[17:15])
        3'd0:    pp_nx = 31'sd0;
        3'd1:    pp_nx = {{3{a[27]}}, a};
        3'd2:    pp_nx = {{2{a[27]}}, a, 1'b0};
        3'd3:    pp_nx = a3;
        3'd4:    pp_nx = {a[27], a, 2'b0};
        3'd5:    pp_nx = a5;
        3'd6:    pp_nx = {a3[29:0], 1'b0};
        default: pp_nx = a7;
        endcase
    end

    // 3:2 Carry-Save Compressors
    wire [49:0] ps_sh = {ps[46:0], 3'b0};
    wire [49:0] pc_sh = {pc[46:0], 3'b0};
    wire [49:0] pp_ex = {{19{pp[30]}}, pp};

    wire [49:0] mul_sum   = ps_sh ^ pc_sh ^ pp_ex;
    wire [49:0] mul_carry = {((ps_sh & pc_sh) | (ps_sh & pp_ex) | (pc_sh & pp_ex)), 1'b0};

    wire [49:0] rnd_sum   = ps ^ pc ^ rcq;
    wire [49:0] rnd_carry = {((ps & pc) | (ps & rcq) | (pc & rcq)), 1'b0};

    wire over = !p[49] && ({1'b0, p} >= limq);
    wire signed [49:0] p_signed = $signed(p);
    wire        [14:0] coarse   = p_signed >>> {ss[5:3], 3'b0};

    assign code = neg ? 8'd0 : (sat ? 8'd255 : f8);

    always @(posedge clk) begin
        if (e[E_ACC])
            asel <= acc_w;

        if (e[E_BIAS]) begin
            a  <= $signed(asel[27:0]) + bias;
            m  <= mm;
            ps <= 50'd0;
            pc <= 50'd0;
        end else if (e[E_PRE]) begin
            a3 <= {{3{a[27]}}, a} + {{2{a[27]}}, a, 1'b0};
            a5 <= {{3{a[27]}}, a} + {a[27], a, 2'b0};
            a7 <= {a, 3'b0}       - {{3{a[27]}}, a};
        end

        if (e[E_MUX]) begin
            pp <= pp_nx;
            m  <= {m[14:0], 3'b0};
        end

        if (e[E_MUL]) begin
            ps <= mul_sum;
            pc <= mul_carry;
        end else if (e[E_RND]) begin
            ps <= rnd_sum;
            pc <= rnd_carry;
        end else if (e[E_RES]) begin
            p  <= ps + pc;
        end

        if (e[E_SH1]) begin
            c15 <= coarse;
            neg <= p[49];
            sat <= over;
        end
        if (e[E_SH2]) begin
            f8 <= c15 >> ss[2:0];
        end
    end

endmodule

`default_nettype wire
