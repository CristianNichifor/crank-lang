/* Exercise the scalar-slice exports of the emitted Crank modules. */
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define DECLARE(T, NAME) \
    void NAME(const T *a, size_t an, const T *b, size_t bn, T *out, size_t n)
DECLARE(int8_t, add_i8);
DECLARE(uint8_t, add_u8);
DECLARE(int16_t, add_i16);
DECLARE(uint16_t, add_u16);
DECLARE(int32_t, add_i32);
DECLARE(uint32_t, add_u32);
DECLARE(int64_t, add_i64);
DECLARE(uint64_t, add_u64);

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

/* Compare independently computed unsigned lane bits, including signed
   extrema, maximum unsigned values and deterministic runtime inputs. */
#define TEST(T, U, FN, N) do { \
    T a[N], b[N], result[N]; \
    U left, right, expected[N], actual; \
    for (unsigned j = 0; j < 256; ++j) { \
        for (unsigned i = 0; i < N; ++i) { \
            left = (U)next_bits(&state); \
            right = (U)next_bits(&state); \
            if (j == 0) { left = (U)((U)1 << (sizeof(U)*8-1)); right = (U)-1; } \
            if (j == 1) { left = (U)(((U)1 << (sizeof(U)*8-1))-1); right = (U)1; } \
            if (j == 2) { left = (U)-1; right = (U)1; } \
            expected[i] = (U)EXPECTED(left, right); \
            memcpy(&a[i], &left, sizeof left); \
            memcpy(&b[i], &right, sizeof right); \
        } \
        FN(a, N, b, N, result, N); \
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
    return 0;
}
