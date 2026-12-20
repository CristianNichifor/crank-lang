/* Exercise the scalar-slice exports of the emitted Crank modules. */
#ifdef PROBE_TIMING
#define _POSIX_C_SOURCE 200809L
#endif
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#ifdef NDEBUG
#error Assertions required
#endif

#define DECLARE(T, NAME) \
    void NAME(const T *a, size_t an, const T *b, size_t bn, T *out, size_t n)

#ifdef PROBE_DIFFERENTIAL
#define DECLARE_PROBE(T, NAME) DECLARE(T, NAME); DECLARE(T, vector_##NAME)
#define CHECK_BOTH(T, FN, N) do { \
    T vector_result[N]; \
    vector_##FN(a, N, b, N, vector_result, N); \
    assert(memcmp(result, vector_result, sizeof result) == 0); \
} while (0)
#else
#define DECLARE_PROBE(T, NAME) DECLARE(T, NAME)
#define CHECK_BOTH(T, FN, N)
#endif

DECLARE_PROBE(int8_t, add_i8);
DECLARE_PROBE(uint8_t, add_u8);
DECLARE_PROBE(int16_t, add_i16);
DECLARE_PROBE(uint16_t, add_u16);
DECLARE_PROBE(int32_t, add_i32);
DECLARE_PROBE(uint32_t, add_u32);
DECLARE_PROBE(int64_t, add_i64);
DECLARE_PROBE(uint64_t, add_u64);

static uint64_t next_bits(uint64_t *state) {
    *state ^= *state << 13;
    *state ^= *state >> 7;
    *state ^= *state << 17;
    return *state;
}

/* Widen before multiplying so u16 values never promote to signed int. */
#if defined(PROBE_WRAPPING_SUB)
#define EXPECTED(a, b) ((uint64_t)(a) - (uint64_t)(b))
#elif defined(PROBE_WRAPPING_MUL)
#define EXPECTED(a, b) ((uint64_t)(a) * (uint64_t)(b))
#else
#define EXPECTED(a, b) ((uint64_t)(a) + (uint64_t)(b))
#endif

#ifdef PROBE_TIMING
/* Separate translation units and no LTO keep every call observable. Use
   the same generated input for both modes and check each batch result. */
#ifdef _WIN32
#include <windows.h>
static uint64_t now_ns(void) {
    LARGE_INTEGER ticks, hz;
    assert(QueryPerformanceFrequency(&hz) && QueryPerformanceCounter(&ticks));
    return (uint64_t)((double)ticks.QuadPart * 1e9 / hz.QuadPart);
}
#else
#include <time.h>
static uint64_t now_ns(void) {
    struct timespec t;
    assert(clock_gettime(CLOCK_MONOTONIC, &t) == 0);
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}
#endif

#define TIME_BATCH(FN, N, MODE) do { \
    uint64_t start = now_ns(); \
    for (unsigned k = 0; k < PROBE_CALLS; ++k) FN(a, N, b, N, result, N); \
    uint64_t stop = now_ns(); \
    assert(stop > start && memcmp(result, expected, sizeof result) == 0); \
    elapsed[MODE] = stop - start; \
} while (0)

#define TIME_BOTH(FN, N) do { \
    uint64_t elapsed[2]; \
    for (unsigned j = 0; j < PROBE_PAIRS + 2; ++j) { \
        if (j % 2 == 0) { \
            TIME_BATCH(FN, N, 0); \
            TIME_BATCH(vector_##FN, N, 1); \
        } else { \
            TIME_BATCH(vector_##FN, N, 1); \
            TIME_BATCH(FN, N, 0); \
        } \
        if (j >= 2) printf("timing %s %llu %llu\n", #FN, \
            (unsigned long long)elapsed[0], (unsigned long long)elapsed[1]); \
    } \
} while (0)
#else
#define TIME_BOTH(FN, N)
#endif

/* Rotate the edge operands through every lane. These include borrows
   across half-lanes and products with only one nonzero cross term. */
#define TEST(T, U, FN, N) do { \
    T a[N], b[N], result[N]; \
    U left, right, expected[N], actual; \
    const uint64_t sign = UINT64_C(1) << (sizeof(U) * 8 - 1); \
    const uint64_t edges[][2] = { \
        {sign, UINT64_MAX}, {sign - 1, 1}, {UINT64_MAX, 1}, {0, 1}, {1, 0}, \
        {0x10000, 1}, {0x10000, 3}, {3, 0x10000}, {0x10001, 0x10001}, \
        {0x100000000, 1}, {0x100000000, 3}, {3, 0x100000000}, \
        {0x100000001, 0x100000001}, {0xffffffff, 0xffffffff}, \
        {0x100000000, 0x100000000}, \
    }; \
    const unsigned edge_count = sizeof edges / sizeof edges[0]; \
    for (unsigned j = 0; j < 256; ++j) { \
        for (unsigned i = 0; i < N; ++i) { \
            if (j < edge_count) { \
                const unsigned k = (j + i) % edge_count; \
                left = (U)edges[k][0]; \
                right = (U)edges[k][1]; \
            } else { \
                left = (U)next_bits(&state); \
                right = (U)next_bits(&state); \
            } \
            expected[i] = (U)EXPECTED(left, right); \
            memcpy(&a[i], &left, sizeof left); \
            memcpy(&b[i], &right, sizeof right); \
        } \
        FN(a, N, b, N, result, N); \
        CHECK_BOTH(T, FN, N); \
        for (unsigned i = 0; i < N; ++i) { \
            memcpy(&actual, &result[i], sizeof actual); \
            assert(actual == expected[i]); \
        } \
    } \
    TIME_BOTH(FN, N); \
} while (0)

int main(void) {
    uint64_t state = 42;
    TEST(int8_t, uint8_t, add_i8, 16);
    TEST(uint8_t, uint8_t, add_u8, 16);
    TEST(int16_t, uint16_t, add_i16, 8);
    TEST(uint16_t, uint16_t, add_u16, 8);
    TEST(int32_t, uint32_t, add_i32, 4);
    TEST(uint32_t, uint32_t, add_u32, 4);
    TEST(int64_t, uint64_t, add_i64, 2);
    TEST(uint64_t, uint64_t, add_u64, 2);
    puts("256 runtime cases per shape: all wrapping results matched");
#ifdef PROBE_DIFFERENTIAL
    puts("scalar and opt-in wrapping results matched");
#endif
    return 0;
}
