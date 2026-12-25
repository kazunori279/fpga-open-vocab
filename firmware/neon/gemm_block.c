// Clean-room C implementation of gemm_block.h: block geometry validation,
// activation strip builder, weight interleaver (int8/int4), RQP packing,
// and golden accumulator/code helpers.

#include "gemm_block.h"
#include "gemm_wire.h"

#include <string.h>

#if defined(GW_PICO) && GW_PICO
  #include "pico.h"
  #define GB_HOT(f) __not_in_flash_func(f)
#else
  #define GB_HOT(f) f
#endif

const char *gb_geom(const fgx_desc_t *d, const gb_spec_t *s, gb_geom_t *g)
{
    if (!d || !s || !g) return "null argument";
    if (d->kind != FGX_KIND_CONV || d->ksize != 3u) return "not a 3x3 conv";
    if (d->wbits != 8u && d->wbits != 4u) return "unsupported wbits";
    if (s->P <= 0 || s->QG <= 0 || s->Cb <= 0) return "non-positive blocking";
    if (s->P > 255) return "P exceeds 8-bit CFG field";

    const int st = (d->h == d->oh) ? 1 : 2;
    if ((d->h + 2 - 3) / st + 1 != d->oh || (d->w + 2 - 3) / st + 1 != d->ow)
        return "stride mismatch";

    const int Q = s->QG * GB_NMAC;
    const int K = s->Cb * 9;
    if (d->cin % s->Cb != 0) return "Cb does not divide CIN";
    if (s->q0 < 0 || s->q0 + Q > d->cout) return "channel block out of range";
    if (s->oy0 < 0 || s->ox0 < 0 || s->oy0 >= d->oh || s->ox0 >= d->ow)
        return "origin out of range";

    const int pos_last = s->ox0 + s->P - 1;
    const int rowspan = pos_last / d->ow;
    if (s->oy0 + rowspan >= d->oh) return "position block out of range";

    const int SROWS = rowspan * st + 3;
    const int strip_rw = d->w;
    const int strip_ch = SROWS * d->w;
    const int iy_base = s->oy0 * st - 1;
    const int a_len = s->Cb * strip_ch;
    const int w4 = (d->wbits == 4u) ? 1 : 0;
    const int w_len = K * s->QG * (w4 ? (GB_NMAC / 2) : GB_NMAC);

    if (s->P * s->QG > GB_ADEPTH) return "P*QG exceeds GB_ADEPTH";
    if (K * s->QG > GB_WDEPTH) return "K*QG exceeds GB_WDEPTH";
    if (a_len > GB_STRIPD || a_len > GB_ACTMAX) return "strip exceeds GB_ACTMAX";
    if (w_len > GB_WGTMAX) return "weights exceed GB_WGTMAX";

    const int rq = (s->rq && Q <= (int)GW_RQP_MAXQ && a_len <= GB_RQBASE) ? 1 : 0;

    g->layer       = s->layer;
    g->H           = d->h;
    g->W           = d->w;
    g->OW          = d->ow;
    g->OH          = d->oh;
    g->CIN         = d->cin;
    g->COUT        = d->cout;
    g->st          = st;
    g->P           = s->P;
    g->Q           = Q;
    g->QG          = s->QG;
    g->Cb          = s->Cb;
    g->K           = K;
    g->npass       = d->cin / s->Cb;
    g->q0          = s->q0;
    g->oy0         = s->oy0;
    g->ox0         = s->ox0;
    g->rowspan     = rowspan;
    g->SROWS       = SROWS;
    g->strip_rw    = strip_rw;
    g->strip_ch    = strip_ch;
    g->iy_base     = iy_base;
    g->a_len       = a_len;
    g->w_len       = w_len;
    g->nacc        = s->P * Q;
    g->unsigned_in = d->unsigned_in ? 1 : 0;
    g->w4          = w4;
    g->rq          = rq;
    g->rqp_send    = (rq && s->rqp_send) ? 1 : 0;
    return NULL;
}

void GB_HOT(gb_strip)(const gb_geom_t *g, const uint8_t *in, int pass,
                      uint8_t *out)
{
    const int c0 = pass * g->Cb;
    const size_t plane_sz = (size_t)g->H * (size_t)g->W;
    const size_t w = (size_t)g->W;

    for (int c = 0; c < g->Cb; c++) {
        const uint8_t *plane = in + (size_t)(c0 + c) * plane_sz;
        uint8_t *dst_c = out + (size_t)c * (size_t)g->strip_ch;
        for (int sr = 0; sr < g->SROWS; sr++) {
            const int iy = g->iy_base + sr;
            uint8_t *dst = dst_c + (size_t)sr * (size_t)g->strip_rw;
            if (iy < 0 || iy >= g->H)
                memset(dst, GB_STRIP_POISON, w);
            else
                memcpy(dst, plane + (size_t)iy * w, w);
        }
    }
}

static inline uint8_t get_nib(const uint8_t *base, size_t idx)
{
    const uint8_t b = base[idx >> 1];
    return (idx & 1u) ? (uint8_t)(b >> 4) : (uint8_t)(b & 0x0fu);
}

void gb_weights_slow(const gb_geom_t *g, const int8_t *wb, int pass,
                     int8_t *out)
{
    const size_t ch_taps = (size_t)g->CIN * 9u;
    const size_t k0 = (size_t)pass * (size_t)g->K;

    if (!g->w4) {
        size_t o = 0;
        for (int k = 0; k < g->K; k++) {
            for (int gg = 0; gg < g->QG; gg++) {
                const int oc0 = g->q0 + gg * GB_NMAC;
                for (int j = 0; j < GB_NMAC; j++) {
                    const size_t oc = (size_t)(oc0 + j);
                    out[o++] = wb[oc * ch_taps + k0 + (size_t)k];
                }
            }
        }
    } else {
        const uint8_t *wbu = (const uint8_t *)wb;
        const size_t ch_bytes = ch_taps >> 1;
        size_t o = 0;
        for (int k = 0; k < g->K; k++) {
            const size_t tap = k0 + (size_t)k;
            for (int gg = 0; gg < g->QG; gg++) {
                const int oc0 = g->q0 + gg * GB_NMAC;
                for (int p = 0; p < GB_NMAC / 2; p++) {
                    const uint8_t *c_lo = wbu + (size_t)(oc0 + 2 * p) * ch_bytes;
                    const uint8_t *c_hi = wbu + (size_t)(oc0 + 2 * p + 1) * ch_bytes;
                    const uint8_t lo = get_nib(c_lo, tap);
                    const uint8_t hi = get_nib(c_hi, tap);
                    out[o++] = (int8_t)(lo | (hi << 4));
                }
            }
        }
    }
}

void GB_HOT(gb_weights)(const gb_geom_t *g, const int8_t *wb, int pass,
                        int8_t *out)
{
    const size_t ch_taps = (size_t)g->CIN * 9u;
    const size_t k0 = (size_t)pass * (size_t)g->K;
    const int K = g->K;
    const int QG = g->QG;

    if (!g->w4) {
        const size_t stride = (size_t)QG * GB_NMAC;
        for (int gg = 0; gg < QG; gg++) {
            const int oc0 = g->q0 + gg * GB_NMAC;
            for (int j = 0; j < GB_NMAC; j++) {
                const int8_t *src = wb + (size_t)(oc0 + j) * ch_taps + k0;
                int8_t *dst = out + (size_t)gg * GB_NMAC + (size_t)j;
                for (int k = 0; k < K; k++, dst += stride)
                    *dst = src[k];
            }
        }
    } else {
        const uint8_t *wbu = (const uint8_t *)wb;
        const size_t ch_bytes = ch_taps >> 1;
        const size_t stride = (size_t)QG * (GB_NMAC / 2u);
        for (int gg = 0; gg < QG; gg++) {
            const int oc0 = g->q0 + gg * GB_NMAC;
            for (int p = 0; p < GB_NMAC / 2; p++) {
                const uint8_t *c_lo = wbu + (size_t)(oc0 + 2 * p) * ch_bytes;
                const uint8_t *c_hi = wbu + (size_t)(oc0 + 2 * p + 1) * ch_bytes;
                int8_t *dst = out + (size_t)gg * (GB_NMAC / 2u) + (size_t)p;

                int k = 0;
                if ((k0 & 1u) != 0u && k < K) {
                    const uint8_t lo = c_lo[(k0 + (size_t)k) >> 1] >> 4;
                    const uint8_t hi = c_hi[(k0 + (size_t)k) >> 1] >> 4;
                    *dst = (int8_t)(lo | (hi << 4));
                    dst += stride;
                    k++;
                }
                for (; k + 1 < K; k += 2) {
                    const size_t bi = (k0 + (size_t)k) >> 1;
                    const uint8_t bl = c_lo[bi];
                    const uint8_t bh = c_hi[bi];
                    *dst = (int8_t)((bl & 0x0fu) | ((bh & 0x0fu) << 4));
                    dst += stride;
                    *dst = (int8_t)((bl >> 4) | (bh & 0xf0u));
                    dst += stride;
                }
                if (k < K) {
                    const size_t bi = (k0 + (size_t)k) >> 1;
                    const uint8_t lo = c_lo[bi] & 0x0fu;
                    const uint8_t hi = c_hi[bi] & 0x0fu;
                    *dst = (int8_t)(lo | (hi << 4));
                }
            }
        }
    }
}

void gb_golden(const fgx_model_t *m, const fgx_desc_t *d, const gb_geom_t *g,
               const void *in, int32_t *out)
{
    for (int gg = 0; gg < g->QG; gg++) {
        for (int j = 0; j < GB_NMAC; j++) {
            const int oc = g->q0 + gg * GB_NMAC + j;
            for (int p = 0; p < g->P; p++) {
                const int pos = g->ox0 + p;
                const int oy  = g->oy0 + pos / g->OW;
                const int ox  = pos % g->OW;
                *out++ = fgx_conv_acc(m, d, in, oc, oy, ox);
            }
        }
    }
}

size_t gb_rqp(const fgx_model_t *m, const fgx_desc_t *d, const gb_geom_t *g,
              uint8_t *out)
{
    if (!g->rq) return 0u;
    if (fgx_emits_float(m, (uint32_t)g->layer)) return 0u;
    if (g->Q > (int)GW_RQP_MAXQ || g->a_len > GB_RQBASE) return 0u;

    const int32_t *biases = (const int32_t *)((const uint8_t *)m->biases + d->b_off);
    const float *mults = (const float *)((const uint8_t *)m->mults + d->m_off);

    size_t idx = 0;
    for (int gg = 0; gg < g->QG; gg++) {
        for (int j = 0; j < GB_NMAC; j++) {
            const int oc = g->q0 + gg * GB_NMAC + j;
            int32_t M;
            const int s = fgx_rq_pick(mults[oc], &M);
            if (!gw_rqp_pack(out + idx * GW_RQP_BYTES, biases[oc], M, s))
                return 0u;
            idx++;
        }
    }
    return idx * GW_RQP_BYTES;
}

void gb_golden_code(const fgx_model_t *m, const fgx_desc_t *d,
                    const gb_geom_t *g, const int32_t *acc, uint8_t *out)
{
    const int32_t *biases = (const int32_t *)((const uint8_t *)m->biases + d->b_off);
    const float *mults = (const float *)((const uint8_t *)m->mults + d->m_off);

    for (int gg = 0; gg < g->QG; gg++) {
        for (int j = 0; j < GB_NMAC; j++) {
            const int oc = g->q0 + gg * GB_NMAC + j;
            const int32_t bias = biases[oc];
            int32_t M;
            const int s = fgx_rq_pick(mults[oc], &M);
            for (int p = 0; p < g->P; p++)
                *out++ = fgx_code_fixed(*acc++, bias, M, s);
        }
    }
}
