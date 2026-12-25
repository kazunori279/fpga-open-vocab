// Clean-room C implementation of encoder_fast.h: tiled im2col + blocked int8
// GEMM with optional Cortex-M33 DSP (SXTB16/UXTB16/SMLAD) inner loop.

#include "encoder_fast.h"

#include <string.h>

#if defined(__ARM_FEATURE_DSP) && __ARM_FEATURE_DSP
  #include <arm_acle.h>
  #define FGX_HAVE_DSP 1
#elif defined(FGX_DSP_SHIM)
  #include "dsp_shim.h"
  #define FGX_HAVE_DSP 1
#else
  #define FGX_HAVE_DSP 0
#endif

bool fgx_fast_have_dsp(void)
{
    return FGX_HAVE_DSP != 0;
}

size_t fgx_fast_col_bytes(const fgx_model_t *m)
{
    size_t worst = 0;
    const uint32_t n_conv = m->hdr->n_layers - 1u;

    for (uint32_t i = 0; i < n_conv; i++) {
        const fgx_desc_t *d = &m->desc[i];
        const size_t k = (size_t)d->cin * d->ksize * d->ksize;
        const size_t kpad = (k + 3u) & ~(size_t)3u;
        const size_t bytes = kpad * FGX_TILE;
        if (bytes > worst) worst = bytes;
    }
    return worst;
}

// Builds `tlen` im2col columns starting at linear output index `p0`, each
// stored contiguously at stride `kpad` bytes (4-byte aligned per column).
static void im2col_tile(const fgx_desc_t *d, const uint8_t *in,
                        size_t p0, int tlen, size_t kpad, uint8_t *col)
{
    const int k = d->ksize;
    const int pad = (k - 1) / 2;
    const int st = (d->h == d->oh) ? 1 : 2;
    const int h = d->h;
    const int w = d->w;
    const int ow = d->ow;
    const int cin = d->cin;
    const size_t hw = (size_t)h * (size_t)w;

    for (int t = 0; t < tlen; t++) {
        const size_t pos = p0 + (size_t)t;
        const int oy = (int)(pos / (size_t)ow);
        const int ox = (int)(pos % (size_t)ow);
        const int iy0 = oy * st - pad;
        const int ix0 = ox * st - pad;

        uint8_t *dst = col + (size_t)t * kpad;

        for (int ic = 0; ic < cin; ic++) {
            const uint8_t *plane = in + (size_t)ic * hw;
            for (int ky = 0; ky < k; ky++) {
                const int iy = iy0 + ky;
                if (iy < 0 || iy >= h) {
                    for (int kx = 0; kx < k; kx++) *dst++ = 0;
                } else {
                    const uint8_t *row = plane + (size_t)iy * (size_t)w;
                    for (int kx = 0; kx < k; kx++) {
                        const int ix = ix0 + kx;
                        *dst++ = (ix >= 0 && ix < w) ? row[ix] : 0;
                    }
                }
            }
        }

        const size_t used = (size_t)cin * (size_t)k * (size_t)k;
        for (size_t z = used; z < kpad; z++)
            col[(size_t)t * kpad + z] = 0;
    }
}

static inline int32_t dot_portable_u8(const uint8_t *x, const int8_t *w, size_t n)
{
    int32_t acc = 0;
    size_t k = 0;
    for (; k + 4u <= n; k += 4u) {
        acc += (int32_t)x[k + 0u] * (int32_t)w[k + 0u]
             + (int32_t)x[k + 1u] * (int32_t)w[k + 1u]
             + (int32_t)x[k + 2u] * (int32_t)w[k + 2u]
             + (int32_t)x[k + 3u] * (int32_t)w[k + 3u];
    }
    for (; k < n; k++)
        acc += (int32_t)x[k] * (int32_t)w[k];
    return acc;
}

static inline int32_t dot_portable_i8(const int8_t *x, const int8_t *w, size_t n)
{
    int32_t acc = 0;
    size_t k = 0;
    for (; k + 4u <= n; k += 4u) {
        acc += (int32_t)x[k + 0u] * (int32_t)w[k + 0u]
             + (int32_t)x[k + 1u] * (int32_t)w[k + 1u]
             + (int32_t)x[k + 2u] * (int32_t)w[k + 2u]
             + (int32_t)x[k + 3u] * (int32_t)w[k + 3u];
    }
    for (; k < n; k++)
        acc += (int32_t)x[k] * (int32_t)w[k];
    return acc;
}

#if FGX_HAVE_DSP
static inline int32_t dot_dsp_u8(const uint8_t *x, const int8_t *w, size_t n)
{
    int32_t acc = 0;
    size_t k = 0;
    for (; k + 4u <= n; k += 4u) {
        uint32_t xv, wv;
        memcpy(&xv, x + k, 4u);
        memcpy(&wv, w + k, 4u);

        const int16x2_t x_lo = (int16x2_t)__uxtb16((uint8x4_t)xv);
        const int16x2_t w_lo = __sxtb16((int8x4_t)wv);
        acc = __smlad(x_lo, w_lo, acc);

        const int16x2_t x_hi = (int16x2_t)__uxtb16((uint8x4_t)__ror(xv, 8u));
        const int16x2_t w_hi = __sxtb16((int8x4_t)__ror(wv, 8u));
        acc = __smlad(x_hi, w_hi, acc);
    }
    for (; k < n; k++)
        acc += (int32_t)x[k] * (int32_t)w[k];
    return acc;
}

static inline int32_t dot_dsp_i8(const int8_t *x, const int8_t *w, size_t n)
{
    int32_t acc = 0;
    size_t k = 0;
    for (; k + 4u <= n; k += 4u) {
        uint32_t xv, wv;
        memcpy(&xv, x + k, 4u);
        memcpy(&wv, w + k, 4u);

        const int16x2_t x_lo = __sxtb16((int8x4_t)xv);
        const int16x2_t w_lo = __sxtb16((int8x4_t)wv);
        acc = __smlad(x_lo, w_lo, acc);

        const int16x2_t x_hi = __sxtb16((int8x4_t)__ror(xv, 8u));
        const int16x2_t w_hi = __sxtb16((int8x4_t)__ror(wv, 8u));
        acc = __smlad(x_hi, w_hi, acc);
    }
    for (; k < n; k++)
        acc += (int32_t)x[k] * (int32_t)w[k];
    return acc;
}
#endif

void fgx_conv_fast(const fgx_model_t *m, const fgx_desc_t *d,
                   const void *in, void *out, bool out_float,
                   void *col, bool use_dsp)
{
    const size_t K = (size_t)d->cin * d->ksize * d->ksize;
    const size_t kpad = (K + 3u) & ~(size_t)3u;
    const size_t npix = (size_t)d->oh * (size_t)d->ow;
    const int32_t *biases = (const int32_t *)((const uint8_t *)m->biases + d->b_off);
    const float *mults = (const float *)((const uint8_t *)m->mults + d->m_off);
    const bool relu = d->relu != 0u;
    const bool uin = d->unsigned_in != 0u;
    uint8_t *col_u8 = (uint8_t *)col;
    int8_t wbuf[FGX_MAX_WCHAN];

#if !FGX_HAVE_DSP
    (void)use_dsp;
#endif

    for (size_t p0 = 0; p0 < npix; p0 += FGX_TILE) {
        const size_t rem = npix - p0;
        const int tlen = (rem < FGX_TILE) ? (int)rem : FGX_TILE;

        im2col_tile(d, (const uint8_t *)in, p0, tlen, kpad, col_u8);

        for (int oc = 0; oc < d->cout; oc++) {
            const int8_t *woc = fgx_wchan(m, d, oc, K, wbuf);
            const int32_t bias = biases[oc];
            const float mult = mults[oc];

            int32_t M = 0;
            int s = 1;
            if (!out_float)
                s = fgx_rq_pick(mult, &M);

            float *dst_f = out_float ? ((float *)out + (size_t)oc * npix + p0) : NULL;
            uint8_t *dst_u = out_float ? NULL : ((uint8_t *)out + (size_t)oc * npix + p0);

            for (int t = 0; t < tlen; t++) {
                const uint8_t *xt = col_u8 + (size_t)t * kpad;
                int32_t acc;
#if FGX_HAVE_DSP
                if (use_dsp) {
                    acc = uin ? dot_dsp_u8(xt, woc, K)
                              : dot_dsp_i8((const int8_t *)xt, woc, K);
                } else
#endif
                {
                    acc = uin ? dot_portable_u8(xt, woc, K)
                              : dot_portable_i8((const int8_t *)xt, woc, K);
                }

                if (out_float)
                    dst_f[t] = fgx_requant(acc, bias, mult, relu);
                else
                    dst_u[t] = fgx_code_fixed(acc, bias, M, s);
            }
        }
    }
}

void fgx_run_fast(const fgx_model_t *m, const int8_t *input, float *embed,
                  void *a, void *b, void *col, bool use_dsp)
{
    const uint32_t last_conv = m->hdr->n_layers - 2u;
    const void *src = input;
    void *dst = a;
    void *other = b;

    for (uint32_t i = 0; i <= last_conv; i++) {
        fgx_layer_mark(i, true);
        fgx_conv_fast(m, &m->desc[i], src, dst, fgx_emits_float(m, i),
                      col, use_dsp);
        fgx_layer_mark(i, false);
        src = dst;
        void *tmp = dst;
        dst = other;
        other = tmp;
    }

    fgx_layer_mark(m->hdr->n_layers - 1u, true);
    fgx_pool_head(m, (const float *)src, (uint8_t *)dst, embed);
    fgx_layer_mark(m->hdr->n_layers - 1u, false);
}
