// Clean-room C implementation of gemm_wire.h: CRC-32, framing, 3-lane packing,
// dirty-mark staging, preamble hunt, and response realignment/decoding.

#include "gemm_wire.h"

#include <string.h>

#if defined(GW_PICO) && GW_PICO
  #include "pico.h"
  #define GW_HOT(f) __not_in_flash_func(f)
#else
  #define GW_HOT(f) f
#endif

static uint32_t crc_tab[256];
static bool crc_ready = false;

void gw_crc_init(void)
{
    if (crc_ready) return;
    for (uint32_t i = 0; i < 256u; i++) {
        uint32_t c = i;
        for (int b = 0; b < 8; b++)
            c = (c & 1u) ? ((c >> 1) ^ GW_CRCPOLY) : (c >> 1);
        crc_tab[i] = c;
    }
    crc_ready = true;
}

uint32_t GW_HOT(gw_crc)(uint32_t c, const uint8_t *p, size_t n)
{
    if (!crc_ready) gw_crc_init();
    for (size_t i = 0; i < n; i++)
        c = crc_tab[(c ^ p[i]) & 0xffu] ^ (c >> 8);
    return c;
}

uint32_t gw_crc_slow(uint32_t c, const uint8_t *p, size_t n)
{
    for (size_t i = 0; i < n; i++) {
        c ^= p[i];
        for (int b = 0; b < 8; b++)
            c = (c & 1u) ? ((c >> 1) ^ GW_CRCPOLY) : (c >> 1);
    }
    return c;
}

void GW_HOT(gw_hdr)(uint8_t *tx, uint8_t cmd, size_t len)
{
    tx[0] = 0xa5u;
    tx[1] = 0x5au;
    tx[2] = cmd;
    tx[3] = (uint8_t)(len & 0xffu);
    tx[4] = (uint8_t)((len >> 8) & 0xffu);
}

void GW_HOT(gw_pack3)(uint8_t *dst, const uint8_t *src, size_t len)
{
    uint32_t *out = (uint32_t *)dst;
    size_t i = 0;

    for (; i + 12u <= len; i += 12u) {
        uint32_t w0, w1, w2;
        memcpy(&w0, src + i + 0u, 4u);
        memcpy(&w1, src + i + 4u, 4u);
        memcpy(&w2, src + i + 8u, 4u);

        *out++ = w0 & 0x00ffffffu;
        *out++ = ((w0 >> 24) | (w1 << 8)) & 0x00ffffffu;
        *out++ = ((w1 >> 16) | (w2 << 16)) & 0x00ffffffu;
        *out++ = (w2 >> 8) & 0x00ffffffu;
    }

    for (; i + 3u <= len; i += 3u) {
        *out++ = (uint32_t)src[i]
               | ((uint32_t)src[i + 1u] << 8)
               | ((uint32_t)src[i + 2u] << 16);
    }

    const size_t rem = len - i;
    if (rem == 1u) {
        *out++ = (uint32_t)src[i];
    } else if (rem == 2u) {
        *out++ = (uint32_t)src[i] | ((uint32_t)src[i + 1u] << 8);
    }
}

size_t GW_HOT(gw_stage)(uint8_t *tx, uint8_t cmd, const void *pay, size_t len,
                        size_t nbuf, size_t dirty, unsigned width)
{
    size_t end;

    if (width == 1u) {
        gw_hdr(tx, cmd, len);
        if (len) memcpy(tx + GW_HDR_BYTES, pay, len);
        end = GW_HDR_BYTES + len;
    } else {
        uint8_t hdr6[6];
        hdr6[0] = 0u;
        gw_hdr(hdr6 + 1u, cmd, len);
        gw_pack3(tx, hdr6, 6u);
        if (len) gw_pack3(tx + 8u, (const uint8_t *)pay, len);
        end = 8u + GW_BUFB(3u, len);
    }

    const size_t clear_to = (dirty < nbuf) ? dirty : nbuf;
    if (end < clear_to)
        memset(tx + end, 0, clear_to - end);

    return (dirty > nbuf && dirty > end) ? dirty : end;
}

static inline void put_u16_le(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)(v & 0xffu);
    p[1] = (uint8_t)((v >> 8) & 0xffu);
}

void gw_cfg_pack(uint8_t p[GW_CFG_BYTES], const gh_cfg_t *g)
{
    put_u16_le(p +  0u, g->H);
    put_u16_le(p +  2u, g->W);
    put_u16_le(p +  4u, g->OW);
    put_u16_le(p +  6u, g->strip_rw);
    put_u16_le(p +  8u, g->strip_ch);
    put_u16_le(p + 10u, g->oy0);
    put_u16_le(p + 12u, g->ox0);
    put_u16_le(p + 14u, g->K);
    p[16] = g->P;
    p[17] = g->QG;
    p[18] = (uint8_t)((g->stride2     ? 1u : 0u)
                    | (g->unsigned_in ? 2u : 0u)
                    | (g->w4          ? 4u : 0u)
                    | (g->rq          ? 8u : 0u));
    p[19] = 0u;
}

bool gw_rqp_pack(uint8_t p[GW_RQP_BYTES], int32_t bias, int32_t m, int s)
{
    if (bias < -(1 << 23) || bias > ((1 << 23) - 1)) return false;
    if (m < 0 || m >= (1 << 18)) return false;
    if (s < 1 || s > 63) return false;

    const uint32_t ub = (uint32_t)bias;
    const uint32_t um = (uint32_t)m;
    const uint32_t us = (uint32_t)s;

    p[0] = (uint8_t)(ub & 0xffu);
    p[1] = (uint8_t)((ub >> 8) & 0xffu);
    p[2] = (uint8_t)((ub >> 16) & 0xffu);
    p[3] = (uint8_t)(um & 0xffu);
    p[4] = (uint8_t)((um >> 8) & 0xffu);
    p[5] = (uint8_t)((us << 2) | ((um >> 16) & 0x03u));
    return true;
}

// Safely reads a 32-bit LSB-first window starting at bit `b` without reading
// past `rx + ncap`. Caller guarantees `b + 32 <= ncap * 8`.
static inline uint32_t peek32_safe(const uint8_t *rx, size_t ncap, size_t b)
{
    const size_t bi = b >> 3;
    const unsigned sh = (unsigned)(b & 7u);

    if (sh == 0u) {
        uint32_t v;
        memcpy(&v, rx + bi, 4u);
        return v;
    }
    if (bi + 8u <= ncap) {
        uint64_t w;
        memcpy(&w, rx + bi, 8u);
        return (uint32_t)(w >> sh);
    }
    uint32_t lo;
    memcpy(&lo, rx + bi, 4u);
    const uint32_t hi = rx[bi + 4u];
    return (lo >> sh) | (hi << (32u - sh));
}

size_t gw_scan_slow(const uint8_t *rx, size_t ncap)
{
    const size_t nbits = ncap * 8u;
    uint32_t sr = 0;

    for (size_t i = 0; i < nbits; i++) {
        const uint32_t bit = (rx[i >> 3] >> (i & 7u)) & 1u;
        sr = (sr >> 1) | (bit << 31);
        if (i >= 31u && sr == GW_PREAMBLE)
            return i + 1u;
    }
    return GW_NOPOS;
}

size_t GW_HOT(gw_scan)(const uint8_t *rx, size_t ncap)
{
    if (ncap < 4u) return GW_NOPOS;

    size_t bi = 0;
    for (; bi + 8u <= ncap; bi += 4u) {
        uint64_t w;
        memcpy(&w, rx + bi, 8u);
        for (unsigned s = 0; s < 32u; s++) {
            if ((uint32_t)(w >> s) == GW_PREAMBLE)
                return bi * 8u + (size_t)s + 32u;
        }
    }

    const size_t nbits = ncap * 8u;
    for (size_t b = bi * 8u; b + 32u <= nbits; b++) {
        if (peek32_safe(rx, ncap, b) == GW_PREAMBLE)
            return b + 32u;
    }
    return GW_NOPOS;
}

size_t GW_HOT(gw_locate)(const uint8_t *rx, size_t ncap, size_t ref,
                         gw_hint_t *h)
{
    if (h && h->valid) {
        const ptrdiff_t pred = (ptrdiff_t)ref + h->delta;
        if (pred >= 32 && (size_t)pred <= ncap * 8u) {
            if (peek32_safe(rx, ncap, (size_t)pred - 32u) == GW_PREAMBLE) {
                h->hits++;
                return (size_t)pred;
            }
        }
        h->misses++;
    }

    const size_t pos = gw_scan(rx, ncap);
    if (pos != GW_NOPOS && h) {
        h->valid = true;
        h->delta = (ptrdiff_t)pos - (ptrdiff_t)ref;
    }
    return pos;
}

void GW_HOT(gw_align)(uint8_t *rx, size_t ncap, size_t bit, size_t nbytes)
{
    const size_t bi = bit >> 3;
    const unsigned sh = (unsigned)(bit & 7u);

    if (sh == 0u) {
        const size_t avail = (bi < ncap) ? (ncap - bi) : 0u;
        const size_t copy = (nbytes < avail) ? nbytes : avail;
        if (copy) memmove(rx, rx + bi, copy);
        if (copy < nbytes) memset(rx + copy, 0, nbytes - copy);
        return;
    }

    size_t j = 0;
    const unsigned rsh = 32u - sh;
    for (; j + 4u <= nbytes && bi + j + 5u <= ncap; j += 4u) {
        uint32_t lo;
        memcpy(&lo, rx + bi + j, 4u);
        const uint32_t hi = rx[bi + j + 4u];
        const uint32_t out_w = (lo >> sh) | (hi << rsh);
        memcpy(rx + j, &out_w, 4u);
    }

    const unsigned bsh = 8u - sh;
    for (; j < nbytes; j++) {
        const uint8_t b0 = (bi + j < ncap) ? rx[bi + j] : 0u;
        const uint8_t b1 = (bi + j + 1u < ncap) ? rx[bi + j + 1u] : 0u;
        rx[j] = (uint8_t)((b0 >> sh) | (b1 << bsh));
    }
}

gh_err_t GW_HOT(gw_decode_n)(uint8_t *rx, size_t ncap, size_t bit, uint8_t cmd,
                             uint32_t want_rxcrc, void *out, size_t nbytes,
                             uint8_t *status_out)
{
    const size_t body = GW_BODY_B(nbytes);
    gw_align(rx, ncap, bit, body);

    uint32_t got_txcrc;
    memcpy(&got_txcrc, rx + 5u + nbytes, 4u);
    const uint32_t want_txcrc = ~gw_crc(0xffffffffu, rx, 5u + nbytes);
    if (got_txcrc != want_txcrc)
        return GH_ERR_TXCRC;

    const uint8_t status = rx[0];
    if (status_out) *status_out = status;
    if ((status & GH_ST_MARK) == 0u || (status >> 4) != (cmd & 0x0fu))
        return GH_ERR_STATUS;

    uint32_t got_rxcrc;
    memcpy(&got_rxcrc, rx + 1u, 4u);
    if (got_rxcrc != want_rxcrc)
        return GH_ERR_RXCRC;

    if (out && nbytes)
        memcpy(out, rx + 5u, nbytes);
    return GH_OK;
}

gh_err_t GW_HOT(gw_decode)(uint8_t *rx, size_t ncap, size_t bit, uint8_t cmd,
                           uint32_t want_rxcrc, int32_t *out, size_t nwords,
                           uint8_t *status_out)
{
    return gw_decode_n(rx, ncap, bit, cmd, want_rxcrc,
                       out, 4u * nwords, status_out);
}

static inline uint8_t read_byte_bit(const uint8_t *rx, size_t ncap, size_t bit)
{
    const size_t nbits = ncap * 8u;
    uint8_t v = 0;
    for (unsigned k = 0; k < 8u; k++) {
        const size_t p = bit + k;
        if (p < nbits)
            v |= (uint8_t)(((rx[p >> 3] >> (p & 7u)) & 1u) << k);
    }
    return v;
}

static inline uint32_t read_u32_bit(const uint8_t *rx, size_t ncap, size_t bit)
{
    uint32_t v = 0;
    for (unsigned i = 0; i < 4u; i++)
        v |= (uint32_t)read_byte_bit(rx, ncap, bit + 8u * i) << (8u * i);
    return v;
}

gh_err_t gw_decode_slow_n(const uint8_t *rx, size_t ncap, size_t bit,
                          uint8_t cmd, uint32_t want_rxcrc, void *out,
                          size_t nbytes, uint8_t *status_out)
{
    uint32_t crc = 0xffffffffu;
    const size_t hashed = 5u + nbytes;
    for (size_t i = 0; i < hashed; i++) {
        const uint8_t b = read_byte_bit(rx, ncap, bit + 8u * i);
        crc = gw_crc_slow(crc, &b, 1u);
    }

    const uint32_t got_txcrc = read_u32_bit(rx, ncap, bit + 8u * hashed);
    if (got_txcrc != ~crc)
        return GH_ERR_TXCRC;

    const uint8_t status = read_byte_bit(rx, ncap, bit);
    if (status_out) *status_out = status;
    if ((status & GH_ST_MARK) == 0u || (status >> 4) != (cmd & 0x0fu))
        return GH_ERR_STATUS;

    const uint32_t got_rxcrc = read_u32_bit(rx, ncap, bit + 8u);
    if (got_rxcrc != want_rxcrc)
        return GH_ERR_RXCRC;

    if (out && nbytes) {
        uint8_t *dst = (uint8_t *)out;
        for (size_t i = 0; i < nbytes; i++)
            dst[i] = read_byte_bit(rx, ncap, bit + 8u * (5u + i));
    }
    return GH_OK;
}

gh_err_t gw_decode_slow(const uint8_t *rx, size_t ncap, size_t bit, uint8_t cmd,
                        uint32_t want_rxcrc, int32_t *out, size_t nwords,
                        uint8_t *status_out)
{
    return gw_decode_slow_n(rx, ncap, bit, cmd, want_rxcrc,
                            out, 4u * nwords, status_out);
}
