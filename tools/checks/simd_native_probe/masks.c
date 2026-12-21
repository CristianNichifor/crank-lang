/* Independent scalar oracle for packed comparison bits and lane selection. */
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#ifdef NDEBUG
#error Assertions required
#endif

/* Exhaust the active mask bits. Every call also sets all inactive bits. */
#define CHECK(T, U, NAME, N) do { \
    extern T NAME(const T *, size_t, const T *, size_t, uint32_t, uint32_t *, size_t, T *, size_t); \
    T a[N], b[N], result[N]; \
    const U top = ((U)1 << (sizeof(T) * 8 - 1)); \
    const U edges[] = {0, 1, (U)(top - 1), top, (U)(top + 1), (U)-1}; \
    const uint32_t full = (1u << N) - 1; \
    for (uint32_t trial = 0; trial <= full + 40; ++trial) { \
        uint32_t mask = trial & full; \
        uint32_t expected[3] = {0}, actual[3]; \
        for (unsigned i = 0; i < N; ++i) { \
            U left = edges[i % 6]; \
            U right = edges[(i + 3) % 6]; \
            if (trial > full) { \
                uint32_t pair = trial - full - 1; \
                left = edges[(i + pair / 6) % 6]; \
                right = edges[(i + pair % 6) % 6]; \
                if (pair >= 36) { \
                    left = top; \
                    right = i == N - 1 ? edges[pair - 36] : top; \
                    if (pair & 1) { U swap = left; left = right; right = swap; } \
                } \
            } \
            memcpy(&a[i], &left, sizeof left); \
            memcpy(&b[i], &right, sizeof right); \
            expected[0] |= (uint32_t)(a[i] == b[i]) << i; \
            expected[1] |= (uint32_t)(a[i] < b[i]) << i; \
            expected[2] |= (uint32_t)(a[i] <= b[i]) << i; \
        } \
        T last = NAME(a, N, b, N, mask | ~full, actual, 3, result, N); \
        for (unsigned op = 0; op < 3; ++op) assert(actual[op] == expected[op]); \
        for (unsigned i = 0; i < N; ++i) { \
            T *lane = (mask & (1u << i)) ? &a[i] : &b[i]; \
            assert(memcmp(&result[i], lane, sizeof(T)) == 0); \
        } \
        assert(memcmp(&last, &result[N - 1], sizeof(T)) == 0); \
    } \
} while (0)

int main(void) {
    CHECK(int8_t, uint8_t, mask_i8, 16);
    CHECK(uint8_t, uint8_t, mask_u8, 16);
    CHECK(int16_t, uint16_t, mask_i16, 8);
    CHECK(uint16_t, uint16_t, mask_u16, 8);
    CHECK(int32_t, uint32_t, mask_i32, 4);
    CHECK(uint32_t, uint32_t, mask_u32, 4);
    CHECK(int64_t, uint64_t, mask_i64, 2);
    CHECK(uint64_t, uint64_t, mask_u64, 2);
    CHECK(float, uint32_t, mask_f32, 4);
    CHECK(double, uint64_t, mask_f64, 2);

    extern float sum_pairs(const float *, size_t);
    /* A left fold gives one, adding adjacent pairs gives zero. */
    const float cancel[4] = {0x1p30f, 1, -0x1p30f, 1};
    const float ordinary[4] = {1, 2, 4, 8};
    assert(sum_pairs(cancel, 4) == 0);
    assert(sum_pairs(ordinary, 4) == 15);
    puts("Mask and pairwise sum oracles passed");
    return 0;
}
