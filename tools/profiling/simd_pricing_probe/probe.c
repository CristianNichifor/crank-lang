/* Isolated code-generation probes for the proposed 128-bit SIMD foundation.
 * These are stand-in C shapes matching the design, not Crank-emitted code.
 * Store vectors as 16-byte aligned lane arrays, transfer with defined copies.
 */
#define EXPORT(name) __attribute__((export_name(#name), noinline))
#define LANES_2(x) x, x
#define LANES_4(x) LANES_2(x), LANES_2(x)
#define LANES_8(x) LANES_4(x), LANES_4(x)
#define LANES_16(x) LANES_8(x), LANES_8(x)
#define MASK_2(v) ((v[0] != 0) & (v[1] != 0))
#define MASK_4(v) (MASK_2(v) & (v[2] != 0) & (v[3] != 0))
#define MASK_8(v) (MASK_4(v) & (v[4] != 0) & (v[5] != 0) & (v[6] != 0) & (v[7] != 0))
#define MASK_16(v) (MASK_8(v) & (v[8] != 0) & (v[9] != 0) & (v[10] != 0) & (v[11] != 0) &                     (v[12] != 0) & (v[13] != 0) & (v[14] != 0) & (v[15] != 0))
#define SHAPE(name, T, N) \
    typedef T name##_vec __attribute__((vector_size(16))); \
    typedef struct { _Alignas(16) T lane[N]; } name##_storage; \
    typedef struct { T lane[N]; } name##_array; \
    EXPORT(name##_from_array) void name##_from_array(name##_storage *out, const name##_array *a) { \
        __builtin_memcpy(out, a, sizeof(*out)); \
    } \
    EXPORT(name##_to_array) void name##_to_array(name##_array *out, const name##_storage *v) { \
        __builtin_memcpy(out, v, sizeof(*v)); \
    } \
    EXPORT(name##_splat) void name##_splat(name##_storage *out, T x) { \
        name##_vec v = { LANES_##N(x) }; \
        __builtin_memcpy(out, &v, sizeof(v)); \
    } \
    EXPORT(name##_extract) T name##_extract(const name##_storage *a) { \
        name##_vec v; __builtin_memcpy(&v, a, sizeof(v)); return v[N - 1]; \
    } \
    EXPORT(name##_replace) void name##_replace(name##_storage *out, const name##_storage *a, T x) { \
        name##_vec v; __builtin_memcpy(&v, a, sizeof(v)); v[N - 1] = x; \
        __builtin_memcpy(out, &v, sizeof(v)); \
    } \
    EXPORT(name##_equal) int name##_equal(const name##_storage *a, const name##_storage *b) { \
        name##_vec x, y; __builtin_memcpy(&x, a, sizeof(x)); __builtin_memcpy(&y, b, sizeof(y)); \
        __typeof__(x == y) mask = x == y; return MASK_##N(mask); \
    } \
    EXPORT(name##_unequal) int name##_unequal(const name##_storage *a, const name##_storage *b) { \
        name##_vec x, y; __builtin_memcpy(&x, a, sizeof(x)); __builtin_memcpy(&y, b, sizeof(y)); \
        __typeof__(x == y) mask = x == y; return !MASK_##N(mask); \
    }

/* Unsigned arithmetic produces defined wrapping bits for signed shapes too. */
#define INT_SHAPE(name, T, U, N) \
    SHAPE(name, T, N) \
    typedef U name##_unsigned_vec __attribute__((vector_size(16))); \
    EXPORT(name##_wrapping_add) void name##_wrapping_add(name##_storage *out, const name##_storage *a, const name##_storage *b) { \
        name##_unsigned_vec x, y, result; \
        __builtin_memcpy(&x, a, sizeof(x)); __builtin_memcpy(&y, b, sizeof(y)); \
        result = x + y; __builtin_memcpy(out, &result, sizeof(result)); \
    }

INT_SHAPE(i8x16, signed char, unsigned char, 16)
INT_SHAPE(u8x16, unsigned char, unsigned char, 16)
INT_SHAPE(i16x8, short, unsigned short, 8)
INT_SHAPE(u16x8, unsigned short, unsigned short, 8)
INT_SHAPE(i32x4, int, unsigned int, 4)
INT_SHAPE(u32x4, unsigned int, unsigned int, 4)
INT_SHAPE(i64x2, long long, unsigned long long, 2)
INT_SHAPE(u64x2, unsigned long long, unsigned long long, 2)
SHAPE(f32x4, float, 4)
SHAPE(f64x2, double, 2)

/* Unrelated scalar loops in the same module. With module-level -msimd128,
 * Clang can auto-vectorize these despite no explicit vector type here. */
EXPORT(ambient_u32_add) void ambient_u32_add(unsigned *restrict out, const unsigned *restrict a, const unsigned *restrict b, unsigned n) {
    for (unsigned i = 0; i < n; ++i) out[i] = a[i] + b[i];
}
EXPORT(ambient_f32_div) void ambient_f32_div(float *restrict out, const float *restrict a, const float *restrict b, unsigned n) {
    for (unsigned i = 0; i < n; ++i) out[i] = a[i] / b[i];
}
EXPORT(ambient_f64_div) void ambient_f64_div(double *restrict out, const double *restrict a, const double *restrict b, unsigned n) {
    for (unsigned i = 0; i < n; ++i) out[i] = a[i] / b[i];
}

/* Exercise both ordinary division loops with independent tail lengths. Keep
 * the sums ordered so their exact integer results survive every build mode. */
#define INPUT_33(x) LANES_16(x), LANES_16(x), x
#define INPUT_65(x) LANES_16(x), LANES_16(x), INPUT_33(x)
EXPORT(ambient_verify_divisions) unsigned long long ambient_verify_divisions(unsigned long long count) {
    if (count > 65) return 0;
    const unsigned n = (unsigned)count;
    const unsigned m = (n + 1) / 2;
    static const float a[] = { INPUT_65(6) }, b[] = { INPUT_65(2) };
    static const double c[] = { INPUT_33(20) }, d[] = { INPUT_33(4) };
    float single[65];
    double dual[33];
    ambient_f32_div(single, a, b, n);
    ambient_f64_div(dual, c, d, m);
    double sum = 0;
    for (unsigned i = 0; i < n; ++i) sum += single[i];
    for (unsigned i = 0; i < m; ++i) sum += dual[i];
    return (unsigned long long)sum;
}
