/* Exercise the scalar-slice exports of the emitted Crank modules. */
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
