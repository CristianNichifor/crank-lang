/* One flipped bit in each position must make the whole vector unequal. */
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define CHECK(T, NAME, N) do { \
    extern int32_t NAME(const T *, size_t, const T *, size_t); \
    T a[N], b[N]; \
    for (unsigned i = 0; i < sizeof a; ++i) ((unsigned char *)a)[i] = (unsigned char)(i * 43); \
    memcpy(b, a, sizeof a); \
    assert(NAME(a, N, b, N) == 1); \
    for (unsigned bit = 0; bit < 128; ++bit) { \
        ((unsigned char *)b)[bit / 8] ^= 1u << (bit % 8); \
        assert(NAME(a, N, b, N) == 0); \
        memcpy(b, a, sizeof a); \
    } \
} while (0)

int main(void) {
    CHECK(int8_t, compare_i8, 16);
    CHECK(uint8_t, compare_u8, 16);
    CHECK(int16_t, compare_i16, 8);
    CHECK(uint16_t, compare_u16, 8);
    CHECK(int32_t, compare_i32, 4);
    CHECK(uint32_t, compare_u32, 4);
    CHECK(int64_t, compare_i64, 2);
    CHECK(uint64_t, compare_u64, 2);
    return 0;
}
