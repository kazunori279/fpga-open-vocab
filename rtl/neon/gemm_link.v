// Clean-room Verilog-2005 framing and CRC-32 link controller for gemm_tile.
// Supports WIDTH=1 (Configuration A) and WIDTH=3 (Configuration C) forward
// lanes with a 1-bit return lane, LSB-first on link_clk.

`timescale 1ns / 1ps
`default_nettype none

module gemm_link #(
    parameter integer WIDTH  = 1,
    parameter integer AW     = 11,
    parameter integer CW     = 10,
    parameter integer PW     = 8,
    parameter integer GW     = 5,
    parameter integer KW     = 10,
    parameter integer ACTMAX = 2048,
    parameter integer WGTMAX = 2048
) (
    input  wire                 clk,
    input  wire [WIDTH-1:0]     rx,
    output wire                 tx,

    // Tile configuration outputs
    output reg  signed [CW-1:0] cfg_H,
    output reg  signed [CW-1:0] cfg_W,
    output reg  signed [CW-1:0] cfg_OW,
    output reg                  cfg_stride2,
    output reg         [AW-1:0] cfg_strip_rw,
    output reg         [AW-1:0] cfg_strip_ch,
    output reg         [CW-1:0] cfg_oy0,
    output reg         [CW-1:0] cfg_ox0,
    output reg                  cfg_unsigned_in,
    output reg                  cfg_w4,
    output reg                  cfg_rq,
    output reg         [PW-1:0] cfg_P,
    output reg         [GW-1:0] cfg_QG,
    output reg         [KW-1:0] cfg_K,

    // Tile buffer & control interface
    output reg                  act_we,
    output reg         [AW-1:0] act_addr,
    output reg         [7:0]    act_data,
    output reg                  wgt_we,
    output reg         [7:0]    wgt_data,
    output reg                  wgt_rst,
    output reg                  run,
    output reg                  run_init,
    input  wire                 busy,
    output reg                  drain,
    input  wire        [31:0]   dout,
    input  wire                 dout_valid,
    output wire                 dout_ready,

    // Diagnostics & LED control
    output reg                  dbg_seen   = 1'b0,
    output wire                 dbg_err,
    output reg  [7:0]           led_r_duty = 8'h00,
    output reg  [7:0]           led_g_duty = 8'h00,
    output reg                  led_own    = 1'b0
);

    generate
        if (WIDTH != 1 && WIDTH != 3) begin : gen_bad_width
            unsupported_link_width u_err();
        end
    endgenerate

    localparam integer HUNTW  = 16 + WIDTH - 1;
    localparam integer SRW    =  8 + WIDTH - 1;
    localparam integer RQBASE = ACTMAX - 256;
    localparam integer RQMAXB = 192;
    localparam integer CFGB   = 20;
    localparam integer CFGW   = 8 * CFGB;

    localparam [15:0] SYNC_WORD = 16'h5aa5;      // wire order: 0xa5, 0x5a
    localparam [31:0] PREAMBLE  = 32'h3c5ac3a5;  // wire order: a5 c3 5a 3c
    localparam [31:0] CRC_POLY  = 32'hedb88320;  // reflected CRC-32

    localparam [7:0] CMD_CFG   = 8'h01,
                     CMD_ACT   = 8'h02,
                     CMD_WGT   = 8'h03,
                     CMD_RUN   = 8'h04,
                     CMD_DRAIN = 8'h05,
                     CMD_NOP   = 8'h06,
                     CMD_LED   = 8'h07,
                     CMD_RQP   = 8'h08;

    // Reflected CRC-32 helpers
    function [31:0] crc_bit;
        input [31:0] c;
        input        b;
        begin
            crc_bit = (c >> 1) ^ ({32{c[0] ^ b}} & CRC_POLY);
        end
    endfunction

    function [31:0] crc_byte;
        input [31:0] c;
        input [7:0]  d;
        integer k;
        reg [31:0] tmp;
        begin
            tmp = c;
            for (k = 0; k < 8; k = k + 1)
                tmp = (tmp >> 1) ^ ({32{tmp[0] ^ d[k]}} & CRC_POLY);
            crc_byte = tmp;
        end
    endfunction

    // Receiver & transmitter FSM states
    localparam [2:0] RX_HUNT = 3'd0,
                     RX_HDR  = 3'd1,
                     RX_CHK  = 3'd2,
                     RX_PAY  = 3'd3,
                     RX_EXEC = 3'd4,
                     RX_WAIT = 3'd5,
                     RX_TX   = 3'd6;

    localparam [2:0] TX_PRE  = 3'd0,
                     TX_STAT = 3'd1,
                     TX_RXC  = 3'd2,
                     TX_DATA = 3'd3,
                     TX_TXC  = 3'd4;

    reg [2:0] state = RX_HUNT;
    reg [2:0] tph   = TX_PRE;

    // ------------------------------------------------------------------------
    // Front-end: SYNC hunter and variable-width byte regrouper
    // ------------------------------------------------------------------------
    reg  [HUNTW-1:0] hunt_sr = {HUNTW{1'b0}};
    wire [HUNTW-1:0] hunt_nx = {rx, hunt_sr[HUNTW-1:WIDTH]};

    wire [WIDTH-1:0] sync_hit;
    genvar gj;
    generate
        for (gj = 0; gj < WIDTH; gj = gj + 1) begin : gen_sync_cmp
            assign sync_hit[gj] = (hunt_nx[gj +: 16] == SYNC_WORD);
        end
    endgenerate

    wire sync_any = |sync_hit;

    reg [2:0] sync_rem;
    integer   si;
    always @* begin
        sync_rem = 3'd0;
        for (si = WIDTH - 1; si >= 0; si = si - 1)
            if (sync_hit[si]) sync_rem = (WIDTH - 1) - si[2:0];
    end

    reg  [SRW-1:0] rx_sr;
    wire [SRW-1:0] rx_sr_nx = {rx, rx_sr[SRW-1:WIDTH]};
    reg  [2:0]     rx_bc    = 3'd0;
    wire [3:0]     rx_bn    = rx_bc + WIDTH[3:0];

    wire           rx_active = (state == RX_HDR) || (state == RX_CHK) || (state == RX_PAY);
    wire           rx_go     = rx_active && rx_bn[3];

    wire [3:0]     rx_off4 = SRW[3:0] - rx_bn;
    wire [1:0]     rx_off  = rx_bn[3] ? rx_off4[1:0] : 2'd0;
    wire [SRW+2:0] rx_win  = {3'b000, rx_sr_nx};
    wire [7:0]     rx_byte = rx_win[rx_off +: 8];

    always @(posedge clk) begin
        dbg_seen <= 1'b1;
        rx_sr    <= rx_sr_nx;
        if (rx_active)                          rx_bc <= rx_bn[2:0];
        else if ((state == RX_HUNT) && sync_any) rx_bc <= sync_rem;
        else                                    rx_bc <= 3'd0;
    end

    // ------------------------------------------------------------------------
    // Forward CRC-32 (payload bytes)
    // ------------------------------------------------------------------------
    reg  [31:0] rxcrc;
    wire        rxcrc_en = rx_go && (state == RX_PAY);
    wire [31:0] rxcrc_nx = rxcrc_en ? crc_byte(rxcrc, rx_byte) : rxcrc;
    reg  [31:0] rxcrc_out;

    // ------------------------------------------------------------------------
    // Header / payload state and pipelined length policing
    // ------------------------------------------------------------------------
    reg [7:0]      cmd;
    reg [7:0]      len_lo;
    reg [15:0]     pcnt;
    reg [15:0]     rem;
    reg            pay_last;
    reg            has_pay;
    reg [1:0]      hcnt;
    reg [CFGW-1:0] cfg_sr;
    reg            seen_busy;
    reg            underrun  = 1'b0;
    reg            bad_frame = 1'b0;

    assign dbg_err = underrun | bad_frame;

    wire [15:0] len_full = {rx_byte, len_lo};

    reg [15:0] len_lim;
    reg        len_exact;
    reg        cmd_valid;
    reg        lo_eq, lo_le;
    reg        frame_ok;

    wire hi_eq  = (rx_byte == len_lim[15:8]);
    wire hi_lt  = (rx_byte <  len_lim[15:8]);
    wire len_ok = len_exact ? (hi_eq && lo_eq) : (hi_lt || (hi_eq && lo_le));

    reg is_run   = 1'b0;
    reg is_drain = 1'b0;
    reg is_wgt   = 1'b0;

    // ------------------------------------------------------------------------
    // Return serializer and TX CRC-32
    // ------------------------------------------------------------------------
    reg        tx_en = 1'b0;
    reg [7:0]  tx_sr;
    reg [2:0]  tx_bc;
    reg [31:0] tx_sh;
    reg [1:0]  tx_idx;

    assign tx = tx_en & tx_sr[0];
    wire tx_byte_done = tx_en && (tx_bc == 3'd7);

    wire        txcrc_en = (tph == TX_STAT) || (tph == TX_RXC) || (tph == TX_DATA);
    reg  [31:0] txcrc;
    wire [31:0] txcrc_nx = (tx_en && txcrc_en) ? crc_bit(txcrc, tx_sr[0]) : txcrc;
    wire [31:0] txcrc_fin = ~txcrc_nx;

    wire [7:0] status_now = {cmd[3:0], busy, bad_frame, underrun, 1'b1};
    reg  [7:0] status_lat;

    // Drain word prefetch (latched on rising edge of dout_valid)
    reg        dv_prev = 1'b0;
    wire       dv_rise = dout_valid && !dv_prev;
    reg [31:0] drain_buf;
    reg        have_word = 1'b0;
    reg        drdy      = 1'b0;

    assign dout_ready = drdy;

    always @(posedge clk) begin
        dv_prev <= dout_valid;
    end

    // ------------------------------------------------------------------------
    // Main link control FSM
    // ------------------------------------------------------------------------
    always @(posedge clk) begin
        act_we  <= 1'b0;
        wgt_we  <= 1'b0;
        wgt_rst <= 1'b0;
        run     <= 1'b0;
        drain   <= 1'b0;
        drdy    <= 1'b0;

        hunt_sr <= hunt_nx;
        rxcrc   <= rxcrc_nx;
        if (tx_en)
            txcrc <= txcrc_nx;

        if (dv_rise) begin
            drain_buf <= dout;
            have_word <= 1'b1;
        end

        case (state)
        RX_HUNT: begin
            if (sync_any) begin
                hcnt  <= 2'd0;
                state <= RX_HDR;
            end
        end

        RX_HDR: if (rx_go) begin
            hcnt <= hcnt + 2'd1;
            case (hcnt)
            2'd0: begin
                cmd       <= rx_byte;
                is_run    <= (rx_byte == CMD_RUN);
                is_drain  <= (rx_byte == CMD_DRAIN);
                is_wgt    <= (rx_byte == CMD_WGT);
                cmd_valid <= (rx_byte == CMD_CFG)   || (rx_byte == CMD_ACT) ||
                             (rx_byte == CMD_WGT)   || (rx_byte == CMD_RUN) ||
                             (rx_byte == CMD_DRAIN) || (rx_byte == CMD_NOP) ||
                             (rx_byte == CMD_LED)   || (rx_byte == CMD_RQP);
                case (rx_byte)
                CMD_ACT: begin len_lim <= ACTMAX[15:0]; len_exact <= 1'b0; end
                CMD_WGT: begin len_lim <= WGTMAX[15:0]; len_exact <= 1'b0; end
                CMD_CFG: begin len_lim <= CFGB[15:0];   len_exact <= 1'b1; end
                CMD_RUN: begin len_lim <= 16'd1;        len_exact <= 1'b1; end
                CMD_LED: begin len_lim <= 16'd2;        len_exact <= 1'b1; end
                CMD_RQP: begin len_lim <= RQMAXB[15:0]; len_exact <= 1'b0; end
                default: begin len_lim <= 16'd0;        len_exact <= 1'b1; end
                endcase
            end
            2'd1: begin
                len_lo <= rx_byte;
                lo_eq  <= (rx_byte == len_lim[7:0]);
                lo_le  <= (rx_byte <= len_lim[7:0]);
            end
            default: begin
                pcnt     <= 16'd0;
                rem      <= len_full;
                pay_last <= (len_full == 16'd1);
                has_pay  <= (len_full != 16'd0);
                rxcrc    <= 32'hffff_ffff;
                frame_ok <= cmd_valid && len_ok;
                state    <= RX_CHK;
            end
            endcase
        end

        RX_CHK: begin
            if (!frame_ok) begin
                bad_frame <= 1'b1;
                hunt_sr   <= {HUNTW{1'b0}};
                state     <= RX_HUNT;
            end else begin
                if (is_wgt)
                    wgt_rst <= 1'b1;
                state <= has_pay ? RX_PAY : RX_EXEC;
            end
        end

        RX_PAY: if (rx_go) begin
            pcnt     <= pcnt + 16'd1;
            rem      <= rem - 16'd1;
            pay_last <= (rem == 16'd2);
            cfg_sr   <= {rx_byte, cfg_sr[CFGW-1:8]};

            case (cmd)
            CMD_ACT: begin
                act_we   <= 1'b1;
                act_addr <= pcnt[AW-1:0];
                act_data <= rx_byte;
            end
            CMD_RQP: begin
                act_we   <= 1'b1;
                act_addr <= {RQBASE[AW-1:8], pcnt[7:0]};
                act_data <= rx_byte;
            end
            CMD_WGT: begin
                wgt_we   <= 1'b1;
                wgt_data <= rx_byte;
            end
            CMD_RUN: begin
                run_init <= rx_byte[0];
            end
            CMD_LED: begin
                if (pcnt[0]) begin
                    led_g_duty <= rx_byte;
                    led_own    <= 1'b1;
                end else begin
                    led_r_duty <= rx_byte;
                end
            end
            default: ;
            endcase

            if (pay_last)
                state <= RX_EXEC;
        end

        RX_EXEC: begin
            rxcrc_out  <= ~rxcrc;
            status_lat <= status_now;

            case (cmd)
            CMD_CFG: begin
                cfg_H           <= cfg_sr[  0 +: CW];
                cfg_W           <= cfg_sr[ 16 +: CW];
                cfg_OW          <= cfg_sr[ 32 +: CW];
                cfg_strip_rw    <= cfg_sr[ 48 +: AW];
                cfg_strip_ch    <= cfg_sr[ 64 +: AW];
                cfg_oy0         <= cfg_sr[ 80 +: CW];
                cfg_ox0         <= cfg_sr[ 96 +: CW];
                cfg_K           <= cfg_sr[112 +: KW];
                cfg_P           <= cfg_sr[128 +: PW];
                cfg_QG          <= cfg_sr[136 +: GW];
                cfg_stride2     <= cfg_sr[144];
                cfg_unsigned_in <= cfg_sr[145];
                cfg_w4          <= cfg_sr[146];
                cfg_rq          <= cfg_sr[147];
            end
            CMD_NOP: begin
                underrun  <= 1'b0;
                bad_frame <= 1'b0;
            end
            default: ;
            endcase

            if (is_run) begin
                run       <= 1'b1;
                seen_busy <= 1'b0;
                state     <= RX_WAIT;
            end else begin
                if (is_drain) begin
                    drain     <= 1'b1;
                    have_word <= 1'b0;
                end
                tx_en  <= 1'b1;
                tx_bc  <= 3'd0;
                tph    <= TX_PRE;
                tx_idx <= 2'd0;
                tx_sr  <= PREAMBLE[7:0];
                tx_sh  <= PREAMBLE >> 8;
                txcrc  <= 32'hffff_ffff;
                state  <= RX_TX;
            end
        end

        RX_WAIT: begin
            if (busy) begin
                seen_busy <= 1'b1;
            end else if (seen_busy) begin
                tx_en  <= 1'b1;
                tx_bc  <= 3'd0;
                tph    <= TX_PRE;
                tx_idx <= 2'd0;
                tx_sr  <= PREAMBLE[7:0];
                tx_sh  <= PREAMBLE >> 8;
                txcrc  <= 32'hffff_ffff;
                state  <= RX_TX;
            end
        end

        RX_TX: begin
            if (tx_byte_done) begin
                tx_bc <= 3'd0;
                case (tph)
                TX_PRE: begin
                    if (tx_idx == 2'd3) begin
                        tph   <= TX_STAT;
                        tx_sr <= status_lat;
                    end else begin
                        tx_idx <= tx_idx + 2'd1;
                        tx_sr  <= tx_sh[7:0];
                        tx_sh  <= tx_sh >> 8;
                    end
                end

                TX_STAT: begin
                    tph    <= TX_RXC;
                    tx_idx <= 2'd0;
                    tx_sr  <= rxcrc_out[7:0];
                    tx_sh  <= rxcrc_out >> 8;
                end

                TX_RXC: begin
                    if (tx_idx == 2'd3) begin
                        if (is_drain) begin
                            tph    <= TX_DATA;
                            tx_idx <= 2'd0;
                            if (have_word) begin
                                tx_sr     <= drain_buf[7:0];
                                tx_sh     <= drain_buf >> 8;
                                have_word <= dv_rise;
                                drdy      <= 1'b1;
                            end else begin
                                underrun <= 1'b1;
                                tph      <= TX_TXC;
                                tx_sr    <= txcrc_fin[7:0];
                                tx_sh    <= txcrc_fin >> 8;
                            end
                        end else begin
                            tph    <= TX_TXC;
                            tx_idx <= 2'd0;
                            tx_sr  <= txcrc_fin[7:0];
                            tx_sh  <= txcrc_fin >> 8;
                        end
                    end else begin
                        tx_idx <= tx_idx + 2'd1;
                        tx_sr  <= tx_sh[7:0];
                        tx_sh  <= tx_sh >> 8;
                    end
                end

                TX_DATA: begin
                    if (cfg_rq || (tx_idx == 2'd3)) begin
                        if (have_word) begin
                            tx_idx    <= 2'd0;
                            tx_sr     <= drain_buf[7:0];
                            tx_sh     <= drain_buf >> 8;
                            have_word <= dv_rise;
                            drdy      <= 1'b1;
                        end else begin
                            if (busy)
                                underrun <= 1'b1;
                            tph    <= TX_TXC;
                            tx_idx <= 2'd0;
                            tx_sr  <= txcrc_fin[7:0];
                            tx_sh  <= txcrc_fin >> 8;
                        end
                    end else begin
                        tx_idx <= tx_idx + 2'd1;
                        tx_sr  <= tx_sh[7:0];
                        tx_sh  <= tx_sh >> 8;
                    end
                end

                TX_TXC: begin
                    if (tx_idx == 2'd3) begin
                        tx_en   <= 1'b0;
                        hunt_sr <= {HUNTW{1'b0}};
                        state   <= RX_HUNT;
                    end else begin
                        tx_idx <= tx_idx + 2'd1;
                        tx_sr  <= tx_sh[7:0];
                        tx_sh  <= tx_sh >> 8;
                    end
                end

                default: begin
                    tx_en <= 1'b0;
                    state <= RX_HUNT;
                end
                endcase
            end else if (tx_en) begin
                tx_sr <= {1'b0, tx_sr[7:1]};
                tx_bc <= tx_bc + 3'd1;
            end
        end

        default: state <= RX_HUNT;
        endcase
    end

endmodule

`default_nettype wire
