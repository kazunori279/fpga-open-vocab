// Clean-room C implementation of encoder.h (M5/M14/M15 integer contract).
// Portable C11, free of Pico SDK headers.

#include "encoder.h"

#include <string.h>

_Static_assert(sizeof(fgx_desc_t) == 32, "fgx_desc_t must be 32 bytes");

static inline uint32_t read_u32_le(const uint8_t *p)
{
    uint32_t v;
    memcpy(&v, p, sizeof v);
    return v;
}

static inline int8_t sext4(uint8_t nib)
{
    return (nib & 0x08u) ? (int8_t)(nib | 0xf0u) : (int8_t)nib;
}

bool fgx_emits_float(const fgx_model_t *m, uint32_t i)
{
    return i + 2u >= m->hdr->n_layers;
}

size_t fgx_scratch_bytes(const fgx_model_t *m)
{
    size_t worst = 0;
    const uint32_t n_conv = m->hdr->n_layers - 1u;

    for (uint32_t i = 0; i < n_conv; i++) {
        const fgx_desc_t *d = &m->desc[i];
        const size_t elems = (size_t)d->cout * d->oh * d->ow;
        const size_t bytes = fgx_emits_float(m, i)
            ? elems * sizeof(float)
            : elems;
        if (bytes > worst) worst = bytes;
    }

    const size_t pool_codes = m->desc[n_conv - 1u].cout;
    if (pool_codes > worst) worst = pool_codes;

    return (worst + 3u) & ~(size_t)3u;
}

bool fgx_open(fgx_model_t *m, const void *blob, size_t len)
{
    if (!m || !blob) return false;
    if (len < sizeof(fgx_header_t) + 12u) return false;

    const uint8_t *base = (const uint8_t *)blob;
    const fgx_header_t *hdr = (const fgx_header_t *)blob;

    if (hdr->magic != FGX_MAGIC) return false;
    if (hdr->version != FGX_VERSION) return false;
    if (hdr->desc_size != sizeof(fgx_desc_t)) return false;
    if (hdr->n_layers < 2u) return false;

    const uint8_t *sec_p = base + sizeof(fgx_header_t);
    const size_t w_bytes = read_u32_le(sec_p + 0u);
    const size_t b_bytes = read_u32_le(sec_p + 4u);
    const size_t m_bytes = read_u32_le(sec_p + 8u);

    const size_t desc_off = sizeof(fgx_header_t) + 12u;
    const size_t desc_len = (size_t)hdr->n_layers * sizeof(fgx_desc_t);
    if (desc_len / sizeof(fgx_desc_t) != hdr->n_layers) return false;
    if (desc_off > len || desc_len > len - desc_off) return false;

    const size_t w_off = desc_off + desc_len;
    if (w_bytes > len - w_off) return false;
    const size_t b_off = w_off + w_bytes;
    if (b_bytes > len - b_off) return false;
    const size_t m_off = b_off + b_bytes;
    if (m_bytes > len - m_off) return false;

    if ((b_bytes & 3u) != 0u || (m_bytes & 3u) != 0u) return false;

    const fgx_desc_t *desc = (const fgx_desc_t *)(base + desc_off);
    for (uint32_t i = 0; i < hdr->n_layers; i++) {
        const fgx_desc_t *d = &desc[i];
        if (d->kind != FGX_KIND_CONV && d->kind != FGX_KIND_LINEAR)
            return false;
        if (d->wbits != 8u && d->wbits != 4u)
            return false;
        if (d->kind == FGX_KIND_CONV && (d->ksize == 0u || d->oh == 0u || d->ow == 0u))
            return false;

        const size_t nchan = (d->kind == FGX_KIND_CONV)
            ? (size_t)d->cin * d->ksize * d->ksize
            : (size_t)d->cin;
        if (nchan == 0u || nchan > FGX_MAX_WCHAN) return false;
        if (d->wbits == 4u && (nchan & 1u) != 0u) return false;

        const size_t w_need = (d->wbits == 4u)
            ? ((size_t)d->cout * (nchan / 2u))
            : ((size_t)d->cout * nchan);
        if (d->w_off > w_bytes || w_need > w_bytes - d->w_off) return false;

        const size_t c_bytes = (size_t)d->cout * 4u;
        if ((d->b_off & 3u) != 0u || d->b_off > b_bytes || c_bytes > b_bytes - d->b_off)
            return false;
        if ((d->m_off & 3u) != 0u || d->m_off > m_bytes || c_bytes > m_bytes - d->m_off)
            return false;
    }

    fgx_model_t tmp;
    tmp.hdr     = hdr;
    tmp.desc    = desc;
    tmp.weights = (const int8_t *)(base + w_off);
    tmp.biases  = (const int32_t *)(base + b_off);
    tmp.mults   = (const float *)(base + m_off);
    tmp.scratch = fgx_scratch_bytes(&tmp);

    *m = tmp;
    return true;
}

__attribute__((weak))
void fgx_layer_mark(uint32_t layer, bool entering)
{
    (void)layer;
    (void)entering;
}

const int8_t *fgx_wchan(const fgx_model_t *m, const fgx_desc_t *d,
                        int oc, size_t n, int8_t *buf)
{
    if (d->wbits == 8u)
        return m->weights + d->w_off + (size_t)oc * n;

    const size_t half = n >> 1;
    const uint8_t *src = (const uint8_t *)m->weights + d->w_off + (size_t)oc * half;
    for (size_t i = 0; i < half; i++) {
        const uint8_t byte = src[i];
        buf[2u * i]      = sext4(byte & 0x0fu);
        buf[2u * i + 1u] = sext4(byte >> 4);
    }
    return buf;
}

static inline int32_t conv_acc_one(const fgx_desc_t *d, const void *in,
                                   const int8_t *woc, int oy, int ox)
{
    const int k = d->ksize;
    const int pad = (k - 1) / 2;
    const int st = (d->h == d->oh) ? 1 : 2;
    const int h = d->h;
    const int w = d->w;
    const int cin = d->cin;
    const int iy0 = oy * st - pad;
    const int ix0 = ox * st - pad;

    int32_t acc = 0;
    size_t wi = 0;

    if (d->unsigned_in) {
        const uint8_t *xin = (const uint8_t *)in;
        for (int ic = 0; ic < cin; ic++) {
            const uint8_t *plane = xin + (size_t)ic * (size_t)h * (size_t)w;
            for (int ky = 0; ky < k; ky++) {
                const int iy = iy0 + ky;
                if (iy < 0 || iy >= h) {
                    wi += (size_t)k;
                    continue;
                }
                const uint8_t *row = plane + (size_t)iy * (size_t)w;
                for (int kx = 0; kx < k; kx++, wi++) {
                    const int ix = ix0 + kx;
                    if (ix >= 0 && ix < w)
                        acc += (int32_t)row[ix] * (int32_t)woc[wi];
                }
            }
        }
    } else {
        const int8_t *xin = (const int8_t *)in;
        for (int ic = 0; ic < cin; ic++) {
            const int8_t *plane = xin + (size_t)ic * (size_t)h * (size_t)w;
            for (int ky = 0; ky < k; ky++) {
                const int iy = iy0 + ky;
                if (iy < 0 || iy >= h) {
                    wi += (size_t)k;
                    continue;
                }
                const int8_t *row = plane + (size_t)iy * (size_t)w;
                for (int kx = 0; kx < k; kx++, wi++) {
                    const int ix = ix0 + kx;
                    if (ix >= 0 && ix < w)
                        acc += (int32_t)row[ix] * (int32_t)woc[wi];
                }
            }
        }
    }
    return acc;
}

int32_t fgx_conv_acc(const fgx_model_t *m, const fgx_desc_t *d,
                     const void *in, int oc, int oy, int ox)
{
    int8_t wbuf[FGX_MAX_WCHAN];
    const size_t n = (size_t)d->cin * d->ksize * d->ksize;
    const int8_t *woc = fgx_wchan(m, d, oc, n, wbuf);
    return conv_acc_one(d, in, woc, oy, ox);
}

void fgx_conv_ref(const fgx_model_t *m, const fgx_desc_t *d,
                  const void *in, void *out, bool out_float)
{
    int8_t wbuf[FGX_MAX_WCHAN];
    const size_t n = (size_t)d->cin * d->ksize * d->ksize;
    const int32_t *biases = (const int32_t *)((const uint8_t *)m->biases + d->b_off);
    const float *mults = (const float *)((const uint8_t *)m->mults + d->m_off);
    const bool relu = d->relu != 0u;
    const int oh = d->oh;
    const int ow = d->ow;
    const size_t npix = (size_t)oh * (size_t)ow;

    for (int oc = 0; oc < d->cout; oc++) {
        const int8_t *woc = fgx_wchan(m, d, oc, n, wbuf);
        const int32_t bias = biases[oc];
        const float mult = mults[oc];

        if (out_float) {
            float *dst = (float *)out + (size_t)oc * npix;
            for (int oy = 0; oy < oh; oy++) {
                for (int ox = 0; ox < ow; ox++) {
                    const int32_t acc = conv_acc_one(d, in, woc, oy, ox);
                    *dst++ = fgx_requant(acc, bias, mult, relu);
                }
            }
        } else {
            int32_t M;
            const int s = fgx_rq_pick(mult, &M);
            uint8_t *dst = (uint8_t *)out + (size_t)oc * npix;
            for (int oy = 0; oy < oh; oy++) {
                for (int ox = 0; ox < ow; ox++) {
                    const int32_t acc = conv_acc_one(d, in, woc, oy, ox);
                    *dst++ = fgx_code_fixed(acc, bias, M, s);
                }
            }
        }
    }
}

void fgx_pool_head(const fgx_model_t *m, const float *src, uint8_t *codes,
                   float *embed)
{
    const fgx_desc_t *clast = &m->desc[m->hdr->n_layers - 2u];
    const fgx_desc_t *head  = &m->desc[m->hdr->n_layers - 1u];

    const int C = clast->cout;
    const int hw = (int)clast->oh * (int)clast->ow;
    const float inv_scale = 1.0f / m->hdr->head_in_scale;
    const float hw_f = (float)hw;

    for (int c = 0; c < C; c++) {
        const float *p = src + (size_t)c * (size_t)hw;
        float sum = 0.0f;
        for (int j = 0; j < hw; j++)
            sum += p[j];
        codes[c] = fgx_code((sum / hw_f) * inv_scale);
    }

    int8_t wbuf[FGX_MAX_WCHAN];
    const int32_t *biases = (const int32_t *)((const uint8_t *)m->biases + head->b_off);
    const float *mults = (const float *)((const uint8_t *)m->mults + head->m_off);
    const bool relu = head->relu != 0u;
    const int cin = head->cin;

    for (int oc = 0; oc < head->cout; oc++) {
        const int8_t *woc = fgx_wchan(m, head, oc, (size_t)cin, wbuf);
        int32_t acc = 0;
        for (int ic = 0; ic < cin; ic++)
            acc += (int32_t)codes[ic] * (int32_t)woc[ic];
        embed[oc] = fgx_requant(acc, biases[oc], mults[oc], relu);
    }
}

void fgx_run(const fgx_model_t *m, const int8_t *input, float *embed,
             void *a, void *b)
{
    const uint32_t last_conv = m->hdr->n_layers - 2u;
    const void *src = input;
    void *dst = a;
    void *other = b;

    for (uint32_t i = 0; i <= last_conv; i++) {
        fgx_layer_mark(i, true);
        fgx_conv_ref(m, &m->desc[i], src, dst, fgx_emits_float(m, i));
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
