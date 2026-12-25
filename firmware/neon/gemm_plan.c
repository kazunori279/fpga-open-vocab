// Clean-room C implementation of gemm_plan.h: per-layer P/Q/Cb blocking
// planner and wire/CPU cost model.

#include "gemm_plan.h"
#include "gemm_wire.h"

#include <limits.h>
#include <string.h>

// Framing constants mirroring gemm_host.c: 13 fixed response bytes + 32 slack.
#define GP_RESP_FIX  13L
#define GP_SLACK     32L
#define GP_IDLE_BASE (GP_RESP_FIX + GP_SLACK)

static long tx_wire_bytes(long pay_len, long extra_idle, int w)
{
    const long hdr = (long)GW_WIRE_HDR((unsigned)w);
    const long idle = GP_IDLE_BASE + extra_idle;
    const long gran = 4L * (long)w;
    const long n = hdr + pay_len + idle * (long)w;
    return ((n + gran - 1L) / gran) * gran;
}

void gp_block_parts_kw(const gb_geom_t *g, int w, int kpack, gp_parts_t *p)
{
    const long sweep = gp_sweep_cycles_k(g, kpack);
    const long run_idle = (sweep + 7L) / 8L;
    const long drain_pay = g->rq ? (long)g->nacc : (4L * (long)g->nacc);
    const long rqp_pay = g->rqp_send ? ((long)g->Q * (long)GW_RQP_BYTES) : 0L;

    p->act     = (long)g->npass * tx_wire_bytes(g->a_len, 0L, w);
    p->wgt     = (long)g->npass * tx_wire_bytes(g->w_len, 0L, w);
    p->run     = (long)g->npass * tx_wire_bytes(1L, run_idle, w);
    p->drain   = tx_wire_bytes(0L, drain_pay, w);
    p->rqp     = g->rqp_send ? tx_wire_bytes(rqp_pay, 0L, w) : 0L;
    p->framing = tx_wire_bytes((long)GW_CFG_BYTES, 0L, w)
               + 2L * tx_wire_bytes(0L, 0L, w);

    const long act_total = (long)g->npass * (long)g->a_len;
    const long wgt_total = (long)g->npass * (long)g->w_len;
    const long tx_hashed = (long)GW_CFG_BYTES + act_total + wgt_total
                         + (long)g->npass + rqp_pay;
    const long n_tx_empty = 3L + 3L * (long)g->npass + (g->rqp_send ? 1L : 0L);
    const long rx_body = n_tx_empty * (long)GW_BODY_B(0u)
                       + (long)GW_BODY_B((size_t)drain_pay);

    p->us_act_build = (act_total * GP_NS_BUILD) / 1000L;
    p->us_wgt_build = (wgt_total * GP_NS_BUILD) / 1000L;
    p->us_crc       = (tx_hashed * GP_NS_CRC)   / 1000L;
    p->us_decode    = (rx_body   * GP_NS_DECODE) / 1000L;
}

void gp_block_parts_w(const gb_geom_t *g, int w, gp_parts_t *p)
{
    gp_block_parts_kw(g, w, GP_KPACK, p);
}

void gp_block_parts(const gb_geom_t *g, gp_parts_t *p)
{
    gp_block_parts_kw(g, 1, GP_KPACK, p);
}

void gp_block_cost_w(const gb_geom_t *g, int w, gp_cost_t *c)
{
    gp_parts_t p;
    gp_block_parts_kw(g, w, GP_KPACK, &p);
    c->bytes   = p.act + p.wgt + p.run + p.drain + p.rqp + p.framing;
    c->us_wire = (c->bytes * GP_NS_WIRE) / (1000L * (long)w);
    c->us_cpu  = p.us_act_build + p.us_wgt_build + p.us_crc + p.us_decode;
}

void gp_block_cost(const gb_geom_t *g, gp_cost_t *c)
{
    gp_block_cost_w(g, 1, c);
}

static bool gp_p_ok(int P, int oh, int ow)
{
    const int npix = oh * ow;
    if (P <= 0 || P > 255 || (npix % P) != 0) return false;
    return (P <= ow && (ow % P) == 0) || ((P % ow) == 0);
}

static void layer_cost_for_geom(const gb_geom_t *g0, int nposblk, int nchblk,
                                int w, gp_cost_t *out)
{
    gp_cost_t c_plain;
    gp_block_cost_w(g0, w, &c_plain);

    gb_geom_t g_rqp = *g0;
    g_rqp.rqp_send = g0->rq;
    gp_cost_t c_rqp;
    gp_block_cost_w(&g_rqp, w, &c_rqp);

    const long n_rqp = (long)nchblk;
    const long n_plain = (long)nchblk * (long)(nposblk - 1);

    out->bytes   = n_rqp * c_rqp.bytes   + n_plain * c_plain.bytes;
    out->us_wire = n_rqp * c_rqp.us_wire + n_plain * c_plain.us_wire;
    out->us_cpu  = n_rqp * c_rqp.us_cpu  + n_plain * c_plain.us_cpu;
}

const char *gp_choose(const fgx_desc_t *d, int layer, int rq, gp_layer_t *pl)
{
    if (!d || !pl) return "null argument";
    if (d->kind != FGX_KIND_CONV || d->ksize != 3u) return "not a 3x3 conv";
    if ((d->cout % GB_NMAC) != 0) return "COUT not a multiple of GB_NMAC";

    const int npix = (int)d->oh * (int)d->ow;
    const int max_qg = d->cout / GB_NMAC;

    bool found = false;
    long best_total = LONG_MAX;
    long best_bytes = LONG_MAX;
    gp_layer_t best;
    memset(&best, 0, sizeof best);

    for (int P = 1; P <= 255 && P <= npix; P++) {
        if (!gp_p_ok(P, d->oh, d->ow)) continue;
        const int nposblk = npix / P;

        for (int QG = 1; QG <= max_qg; QG++) {
            const int Q = QG * GB_NMAC;
            if ((d->cout % Q) != 0) continue;
            if (P * QG > GB_ADEPTH) break;
            const int nchblk = d->cout / Q;

            for (int Cb = 1; Cb <= d->cin; Cb++) {
                if ((d->cin % Cb) != 0) continue;
                if (Cb * 9 * QG > GB_WDEPTH) break;

                gb_spec_t s;
                memset(&s, 0, sizeof s);
                s.layer = layer;
                s.P     = P;
                s.QG    = QG;
                s.Cb    = Cb;
                s.rq    = rq ? 1 : 0;

                gb_geom_t g;
                if (gb_geom(d, &s, &g) != NULL) continue;

                gp_cost_t c1;
                layer_cost_for_geom(&g, nposblk, nchblk, 1, &c1);
                const long tot = c1.us_wire + c1.us_cpu;

                if (!found || tot < best_total ||
                    (tot == best_total && c1.bytes < best_bytes)) {
                    found = true;
                    best_total = tot;
                    best_bytes = c1.bytes;

                    s.rq = g.rq;
                    best.base    = s;
                    best.Q       = Q;
                    best.npass   = g.npass;
                    best.nposblk = nposblk;
                    best.nchblk  = nchblk;
                    best.nblocks = nposblk * nchblk;
                    best.cost    = c1;
                    layer_cost_for_geom(&g, nposblk, nchblk, 3, &best.cost3);
                }
            }
        }
    }

    if (!found) return "no legal blocking fits tile limits";
    *pl = best;
    return NULL;
}

int gp_blocks(const fgx_desc_t *d, const gp_layer_t *pl, gb_spec_t *out,
              int max)
{
    if (!d || !pl || !out) return -1;
    if (max < pl->nblocks) return -1;

    int idx = 0;
    for (int q0 = 0; q0 < d->cout; q0 += pl->Q) {
        for (int b = 0; b < pl->nposblk; b++) {
            const int pos0 = b * pl->base.P;
            gb_spec_t s = pl->base;
            s.q0       = q0;
            s.oy0      = pos0 / d->ow;
            s.ox0      = pos0 % d->ow;
            s.rqp_send = (pl->base.rq && b == 0) ? 1 : 0;
            out[idx++] = s;
        }
    }
    return idx;
}
