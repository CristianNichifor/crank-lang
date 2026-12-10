#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* B1 hash-mix C twin: FNV-1a and an xxhash-style round at u32 and u64 over
   the byte stream 0, 1, 2, ...; the round count arrives on stdin. */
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

static inline uint64_t rotl64(uint64_t x, unsigned r) { return (x << r) | (x >> (64 - r)); }
static inline uint32_t rotl32(uint32_t x, unsigned r) { return (x << r) | (x >> (32 - r)); }

int main(void) {
    int64_t n = parse_rounds();
    if (n < 0) { puts("error"); return 1; }
    uint64_t fnv64 = 14695981039346656037ULL, h64 = 0;
    uint32_t fnv32 = 2166136261u, h32 = 0;
    for (int64_t i = 0; i < n; i++) {
        uint64_t word = (uint64_t)i, byte = word & 255;
        uint32_t word32 = (uint32_t)word;
        fnv64 = (fnv64 ^ byte) * 1099511628211ULL;
        fnv32 = (fnv32 ^ (uint32_t)byte) * 16777619u;
        h64 = rotl64(h64 + word * 14029467366897019727ULL, 31) * 11400714785074694791ULL;
        h32 = rotl32(h32 + word32 * 2246822519u, 13) * 2654435761u;
    }
    printf("%llu %u %llu %u\n", (unsigned long long)fnv64, fnv32, (unsigned long long)h64, h32);
    return 0;
}
