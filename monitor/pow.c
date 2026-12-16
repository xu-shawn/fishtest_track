/*
 * Proof of work for fishtest's browser check, done natively.
 *
 * Finds a nonce below CAP for which SHA-256("<CHALLENGE>:<nonce>") starts with
 * BITS zero bits and prints it; prints nothing and exits with status 1 when
 * there is none. machines.py builds this file with the system C compiler the
 * first time it needs it, and solves with hashlib when it cannot.
 *
 * Only the block holding the nonce changes from one nonce to the next, so the
 * state after the blocks before it is computed once, and each nonce costs one
 * compression (two when its digits run into another block). The digits are
 * counted up in place, as text. On x86 CPUs with the SHA extensions, LANES
 * nonces are hashed side by side so their instructions overlap; elsewhere a
 * portable compression is used. Threads take chunks of nonces from a shared
 * counter until one of them finds an answer.
 *
 * usage: pow CHALLENGE BITS CAP THREADS
 * POW_PORTABLE=1 in the environment skips the SHA extensions (for tests).
 */

#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(__x86_64__) || defined(__i386__)
#include <cpuid.h>
#include <immintrin.h>
#define HAVE_X86 1
#endif

#ifndef LANES
#define LANES 4 /* 1: 18, 2: 35, 4: 39 million hashes a second on one EPYC 7713 core */
#endif
#define CHUNK ((uint64_t)1 << 16) /* nonces a thread takes at a time */
#define MAX_CAP 1000000000000000000ULL /* 10^18: nonces of at most 18 digits */

static const uint32_t K[64] = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
};

static const uint32_t H0[8] = {
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
};

/* What every thread shares. */
static struct {
    uint32_t mid[8];  /* state after the whole blocks of "CHALLENGE:" */
    uint8_t tail[64]; /* the bytes of "CHALLENGE:" after those blocks */
    int tail_len;
    uint64_t hashed;  /* bytes the whole blocks hold */
    uint64_t cap;
    int bits;
    int shani;
} job;

static atomic_uint_fast64_t next_chunk;
static atomic_int found;
static uint64_t answer;

/* ------------------------------------------------------------ compression */

#define ROR(x, n) (((x) >> (n)) | ((x) << (32 - (n))))

static void compress_portable(uint32_t s[8], const uint8_t *p) {
    uint32_t w[64];
    for (int i = 0; i < 16; i++)
        w[i] = (uint32_t)p[4 * i] << 24 | (uint32_t)p[4 * i + 1] << 16 |
               (uint32_t)p[4 * i + 2] << 8 | (uint32_t)p[4 * i + 3];
    for (int i = 16; i < 64; i++) {
        uint32_t s0 = ROR(w[i - 15], 7) ^ ROR(w[i - 15], 18) ^ (w[i - 15] >> 3);
        uint32_t s1 = ROR(w[i - 2], 17) ^ ROR(w[i - 2], 19) ^ (w[i - 2] >> 10);
        w[i] = w[i - 16] + s0 + w[i - 7] + s1;
    }
    uint32_t a = s[0], b = s[1], c = s[2], d = s[3], e = s[4], f = s[5], g = s[6], h = s[7];
    for (int i = 0; i < 64; i++) {
        uint32_t t1 = h + (ROR(e, 6) ^ ROR(e, 11) ^ ROR(e, 25)) + ((e & f) ^ (~e & g)) + K[i] + w[i];
        uint32_t t2 = (ROR(a, 2) ^ ROR(a, 13) ^ ROR(a, 22)) + ((a & b) ^ (a & c) ^ (b & c));
        h = g; g = f; f = e; e = d + t1; d = c; c = b; b = a; a = t1 + t2;
    }
    s[0] += a; s[1] += b; s[2] += c; s[3] += d; s[4] += e; s[5] += f; s[6] += g; s[7] += h;
}

#ifdef HAVE_X86
static int cpu_has_sha(void) {
    unsigned a, b, c, d;
    if (!__get_cpuid(1, &a, &b, &c, &d) || !(c & bit_SSSE3) || !(c & bit_SSE4_1))
        return 0;
    return __get_cpuid_count(7, 0, &a, &b, &c, &d) && (b & (1u << 29)); /* SHA */
}

/* Hashes LANES messages of nblocks blocks each, all starting from job.mid, and
   returns the first two words of each digest. */
__attribute__((target("sha,sse4.1,ssse3")))
static void compress_shani(const uint8_t *const msg[LANES], int nblocks,
                           uint32_t out0[LANES], uint32_t out1[LANES]) {
    const __m128i order = _mm_set_epi64x(0x0c0d0e0f08090a0bULL, 0x0405060700010203ULL);
    __m128i t = _mm_shuffle_epi32(_mm_loadu_si128((const __m128i *)&job.mid[0]), 0xB1); /* CDAB */
    __m128i u = _mm_shuffle_epi32(_mm_loadu_si128((const __m128i *)&job.mid[4]), 0x1B); /* EFGH */
    __m128i abef[LANES], cdgh[LANES];
    for (int l = 0; l < LANES; l++) {
        abef[l] = _mm_alignr_epi8(t, u, 8);    /* ABEF */
        cdgh[l] = _mm_blend_epi16(u, t, 0xF0); /* CDGH */
    }
    for (int blk = 0; blk < nblocks; blk++) {
        __m128i abef0[LANES], cdgh0[LANES], w[LANES][4];
        for (int l = 0; l < LANES; l++) {
            abef0[l] = abef[l];
            cdgh0[l] = cdgh[l];
        }
#pragma GCC unroll 16
        for (int i = 0; i < 16; i++) {
            const __m128i k = _mm_loadu_si128((const __m128i *)&K[4 * i]);
            for (int l = 0; l < LANES; l++) {
                __m128i m;
                if (i < 4) {
                    m = _mm_shuffle_epi8(_mm_loadu_si128((const __m128i *)(msg[l] + 64 * blk + 16 * i)), order);
                } else { /* words 4i..4i+3 of the schedule from the four groups before them */
                    m = _mm_sha256msg1_epu32(w[l][i % 4], w[l][(i + 1) % 4]);
                    m = _mm_add_epi32(m, _mm_alignr_epi8(w[l][(i + 3) % 4], w[l][(i + 2) % 4], 4));
                    m = _mm_sha256msg2_epu32(m, w[l][(i + 3) % 4]);
                }
                w[l][i % 4] = m;
                m = _mm_add_epi32(m, k);
                cdgh[l] = _mm_sha256rnds2_epu32(cdgh[l], abef[l], m);
                abef[l] = _mm_sha256rnds2_epu32(abef[l], cdgh[l], _mm_shuffle_epi32(m, 0x0E));
            }
        }
        for (int l = 0; l < LANES; l++) {
            abef[l] = _mm_add_epi32(abef[l], abef0[l]);
            cdgh[l] = _mm_add_epi32(cdgh[l], cdgh0[l]);
        }
    }
    for (int l = 0; l < LANES; l++) {
        out0[l] = (uint32_t)_mm_extract_epi32(abef[l], 3); /* A */
        out1[l] = (uint32_t)_mm_extract_epi32(abef[l], 2); /* B */
    }
}
#endif

/* ------------------------------------------------------------ search */

static int meets(uint32_t h0, uint32_t h1) {
    int bits = job.bits;
    if (bits <= 32)
        return bits == 32 ? h0 == 0 : (h0 >> (32 - bits)) == 0;
    return h0 == 0 && (bits == 64 ? h1 == 0 : (h1 >> (64 - bits)) == 0);
}

static void report(uint64_t nonce) {
    int expected = 0;
    if (atomic_compare_exchange_strong(&found, &expected, 1))
        answer = nonce;
}

/* The final blocks for a nonce of d digits: the tail of "CHALLENGE:", room for
   the digits, the 0x80 end marker, zeros and the message length in bits. */
static int layout(uint8_t buf[128], int d) {
    int len = job.tail_len + d;
    int nblocks = (len + 9 + 63) / 64;
    uint64_t bits = (job.hashed + (uint64_t)len) * 8;
    memset(buf, 0, 128);
    memcpy(buf, job.tail, (size_t)job.tail_len);
    buf[len] = 0x80;
    for (int i = 0; i < 8; i++)
        buf[nblocks * 64 - 1 - i] = (uint8_t)(bits >> (8 * i));
    return nblocks;
}

static void write_digits(uint8_t *p, int d, uint64_t n) {
    for (int i = d - 1; i >= 0; i--, n /= 10)
        p[i] = (uint8_t)('0' + n % 10);
}

static void add_digits(uint8_t *p, int d, unsigned k) {
    for (int i = d - 1; k && i >= 0; i--) {
        unsigned v = (unsigned)(p[i] - '0') + k;
        p[i] = (uint8_t)('0' + v % 10);
        k = v / 10;
    }
}

/* Scans [lo, hi), every nonce of which has d digits. Returns 1 once an answer is in. */
static int scan(uint64_t lo, uint64_t hi, int d) {
#ifdef HAVE_X86
    if (job.shani) {
        uint8_t buf[LANES][128];
        const uint8_t *msg[LANES];
        int nblocks = 0;
        for (int l = 0; l < LANES; l++) {
            nblocks = layout(buf[l], d);
            write_digits(buf[l] + job.tail_len, d, lo + (uint64_t)l);
            msg[l] = buf[l];
        }
        for (uint64_t n = lo; n < hi; n += LANES) {
            uint32_t h0[LANES], h1[LANES];
            compress_shani(msg, nblocks, h0, h1);
            for (int l = 0; l < LANES; l++)
                if (n + (uint64_t)l < hi && meets(h0[l], h1[l])) {
                    report(n + (uint64_t)l);
                    return 1;
                }
            for (int l = 0; l < LANES; l++)
                add_digits(buf[l] + job.tail_len, d, LANES);
        }
        return 0;
    }
#endif
    uint8_t buf[128];
    int nblocks = layout(buf, d);
    write_digits(buf + job.tail_len, d, lo);
    for (uint64_t n = lo; n < hi; n++) {
        uint32_t s[8];
        memcpy(s, job.mid, sizeof s);
        compress_portable(s, buf);
        if (nblocks == 2)
            compress_portable(s, buf + 64);
        if (meets(s[0], s[1])) {
            report(n);
            return 1;
        }
        add_digits(buf + job.tail_len, d, 1);
    }
    return 0;
}

static int digits_of(uint64_t n) {
    int d = 1;
    while (n >= 10) {
        n /= 10;
        d++;
    }
    return d;
}

static void *worker(void *unused) {
    (void)unused;
    while (!atomic_load_explicit(&found, memory_order_relaxed)) {
        uint64_t lo = atomic_fetch_add(&next_chunk, 1) * CHUNK;
        if (lo >= job.cap)
            break;
        uint64_t hi = job.cap - lo < CHUNK ? job.cap : lo + CHUNK;
        while (lo < hi) { /* split where the nonces gain a digit */
            int d = digits_of(lo);
            uint64_t next_power = 1;
            for (int i = 0; i < d; i++)
                next_power *= 10;
            uint64_t end = next_power < hi ? next_power : hi;
            if (scan(lo, end, d))
                return NULL;
            lo = end;
        }
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc != 5) {
        fprintf(stderr, "usage: %s CHALLENGE BITS CAP THREADS\n", argv[0]);
        return 2;
    }
    const char *challenge = argv[1];
    job.bits = atoi(argv[2]);
    job.cap = strtoull(argv[3], NULL, 10);
    int threads = atoi(argv[4]);
    if (job.bits < 1 || job.bits > 64 || job.cap > MAX_CAP || threads < 1 || threads > 1024) {
        fprintf(stderr, "%s: BITS must be 1-64, CAP at most 10^18, THREADS 1-1024\n", argv[0]);
        return 2;
    }

    size_t clen = strlen(challenge), plen = clen + 1;
    uint8_t *prefix = malloc(plen);
    if (!prefix)
        return 2;
    memcpy(prefix, challenge, clen);
    prefix[clen] = ':';
    memcpy(job.mid, H0, sizeof H0);
    size_t whole = plen / 64;
    for (size_t i = 0; i < whole; i++)
        compress_portable(job.mid, prefix + 64 * i);
    job.hashed = (uint64_t)whole * 64;
    job.tail_len = (int)(plen % 64);
    memcpy(job.tail, prefix + 64 * whole, (size_t)job.tail_len);
    free(prefix);

#ifdef HAVE_X86
    const char *portable = getenv("POW_PORTABLE");
    job.shani = !(portable && *portable && strcmp(portable, "0")) && cpu_has_sha();
#endif
    fprintf(stderr, "%s\n", job.shani ? "sha-ni" : "portable");

    pthread_t ids[1024];
    int started = 0;
    for (; started < threads - 1; started++)
        if (pthread_create(&ids[started], NULL, worker, NULL) != 0)
            break;
    worker(NULL);
    for (int i = 0; i < started; i++)
        pthread_join(ids[i], NULL);

    if (!atomic_load(&found))
        return 1;
    printf("%llu\n", (unsigned long long)answer);
    return 0;
}
