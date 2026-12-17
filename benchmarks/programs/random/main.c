#include <stdint.h>
#include <stdio.h>

/* C port of benchmarks/programs/random/main.crk: xoshiro256** seeded through
   splitmix64, Lemire bounded draws, [0, 1) floats and a 64-card shuffle. */
static int64_t parse_rounds(void) {
    char data[16];
    size_t size = fread(data, 1, sizeof data, stdin);
    if (size > 0 && data[size - 1] == '\n') size -= 1;
    if (size == 0 || size > 9) return -1;
    int64_t n = 0;
    for (size_t i = 0; i < size; i++) {
        if (data[i] < '0' || data[i] > '9') return -1;
        n = n * 10 + (data[i] - '0');
    }
    return n > 100000000 ? -1 : n;
}

typedef struct { uint64_t s0, s1, s2, s3; } Random;

static uint64_t splitmix(uint64_t *seed) {
    uint64_t z = (*seed += 0x9E3779B97F4A7C15ULL);
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
    z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
    return z ^ (z >> 31);
}

static inline uint64_t rotl(uint64_t x, int k) { return (x << k) | (x >> (64 - k)); }

static inline uint64_t next_u64(Random *r) {
    uint64_t result = rotl(r->s1 * 5, 7) * 9, t = r->s1 << 17;
    r->s2 ^= r->s0; r->s3 ^= r->s1; r->s1 ^= r->s2; r->s0 ^= r->s3;
    r->s2 ^= t; r->s3 = rotl(r->s3, 45);
    return result;
}

static inline uint64_t below(Random *r, uint64_t bound) {
    __uint128_t m = (__uint128_t)next_u64(r) * bound;
    if ((uint64_t)m < bound) {
        uint64_t threshold = (0 - bound) % bound;
        while ((uint64_t)m < threshold) m = (__uint128_t)next_u64(r) * bound;
    }
    return (uint64_t)(m >> 64);
}

static inline double next_f64(Random *r) { return (double)(next_u64(r) >> 11) * 0x1.0p-53; }

int main(void) {
    int64_t n = parse_rounds();
    if (n < 0) { puts("error"); return 1; }
    uint64_t seed = 2024;
    Random rng;
    rng.s0 = splitmix(&seed); rng.s1 = splitmix(&seed); rng.s2 = splitmix(&seed); rng.s3 = splitmix(&seed);
    uint32_t deck[64];
    for (uint32_t i = 0; i < 64; i++) deck[i] = i;
    uint64_t bits = 0, bounded = 0, fractions = 0, cards = 0;
    for (int64_t i = 0; i < n; i++) {
        bits ^= next_u64(&rng);
        bounded += below(&rng, 1000003);
        fractions += (uint64_t)(next_f64(&rng) * 1048576.0);
        if (i % 1024 == 1023) {
            for (size_t k = 64; k > 1;) {
                size_t j = (size_t)below(&rng, k);
                k -= 1;
                uint32_t held = deck[k]; deck[k] = deck[j]; deck[j] = held;
            }
            cards = cards * 31 + deck[0];
        }
    }
    printf("%llu %llu %llu %llu\n", (unsigned long long)bits, (unsigned long long)bounded,
           (unsigned long long)fractions, (unsigned long long)cards);
    return 0;
}
