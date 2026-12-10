/* The small platform runtime. No allocator is used by fixed-size values. */
#ifndef UNI_RUNTIME_STORAGE
#define UNI_RUNTIME_STORAGE static
#endif
#ifndef UNI_RUNTIME_INIT
#define UNI_RUNTIME_INIT(...) __VA_ARGS__
#endif
typedef signed char uni_i8;
typedef unsigned char uni_u8;
typedef int uni_i32;
typedef unsigned int uni_u32;
typedef long long uni_i64;
typedef unsigned long long uni_u64;
typedef struct { const char *data; uni_u64 len; } uni_str;
/* Internal (non-exported) calls return scalar error results without a result
   struct; the message travels through a side slot written only on failure.
   Native returns the value and the flag in two registers. wasm32 would return
   that pair through memory, so it returns one i64: a payload of at most 32
   bits carries the flag in bit 32, a wider one raises a flag the caller
   clears. A successful return stores nothing either way. */
__attribute__((weak, visibility("hidden"))) uni_str uni_ires_error;
#ifndef __wasm__
typedef struct { uni_u64 value; uni_u64 failed; } uni_ires;
#define UNI_IRES(T) uni_ires
#define UNI_IPACK(T, x) __extension__ ({ T uni_r = (x); uni_ires uni_o = {0, 0}; \
    if (uni_r.failed) { uni_ires_error.data = uni_r.error.data; \
        uni_ires_error.len = uni_r.error.len; uni_o.failed = 1; } \
    else uni_o.value = (uni_u64)uni_r.value; uni_o; })
#define UNI_IUNPACK(T, V, x) __extension__ ({ uni_ires uni_i = (x); T uni_r = {0}; \
    if (uni_i.failed) { uni_r.failed = 1; uni_r.error.data = uni_ires_error.data; \
        uni_r.error.len = uni_ires_error.len; } \
    else uni_r.value = (V)uni_i.value; uni_r; })
#else
__attribute__((weak, visibility("hidden"))) uni_u32 uni_ires_failed;
#define UNI_IRES(T) uni_u64
#define UNI_IWIDE(r) (sizeof((r).value) > 4)
#define UNI_IPACK(T, x) __extension__ ({ T uni_r = (x); uni_u64 uni_o = 0; \
    if (uni_r.failed) { uni_ires_error.data = uni_r.error.data; \
        uni_ires_error.len = uni_r.error.len; \
        if (UNI_IWIDE(uni_r)) uni_ires_failed = 1; else uni_o = 1ULL << 32; } \
    else uni_o = UNI_IWIDE(uni_r) ? (uni_u64)uni_r.value \
                                  : (uni_u64)uni_r.value & 0xffffffffULL; uni_o; })
#define UNI_IUNPACK(T, V, x) __extension__ ({ uni_u64 uni_i = (x); T uni_r = {0}; \
    if (UNI_IWIDE(uni_r) ? uni_ires_failed : (uni_u32)(uni_i >> 32)) { \
        if (UNI_IWIDE(uni_r)) uni_ires_failed = 0; \
        uni_r.failed = 1; uni_r.error.data = uni_ires_error.data; \
        uni_r.error.len = uni_ires_error.len; } \
    else uni_r.value = (V)uni_i; uni_r; })
#endif

/* uni_format_float writes at most 48 bytes: the text core/format_float writes, from Steele-White free-format digits on
   exact 32-bit-limb big integers rather than its Ryu tables, so tests/test_format_float.py holds the two equal. */
#define UNI_BIG 40
typedef struct { uni_u64 w[UNI_BIG]; int n; } uni_big;
__attribute__((unused)) static void uni_big_set(uni_big *a, uni_u64 v) { for (int i = 0; i < a->n; ++i) a->w[i] = 0; a->w[0] = v & 0xffffffffu; a->w[1] = v >> 32; }
__attribute__((unused)) static void uni_big_shl(uni_big *a, int bits) {
    int words = bits / 32; uni_u64 shift = (uni_u64)(bits % 32);
    for (int i = a->n - 1; i >= 0; --i) {
        uni_u64 v = 0;
        if (i >= words) {
            v = (a->w[i - words] << shift) & 0xffffffffu;
            if (shift && i > words) v |= a->w[i - words - 1] >> (32 - shift);
        }
        a->w[i] = v;
    }
}
__attribute__((unused)) static void uni_big_mul(uni_big *a, uni_u64 f) {
    uni_u64 carry = 0;
    for (int i = 0; i < a->n; ++i) { uni_u64 p = a->w[i] * f + carry; a->w[i] = p & 0xffffffffu; carry = p >> 32; }
}
__attribute__((unused)) static void uni_big_mul_pow10(uni_big *a, int n) {
    while (n >= 9) { uni_big_mul(a, 1000000000u); n -= 9; }
    uni_u64 f = 1; while (n-- > 0) f *= 10;
    if (f > 1) uni_big_mul(a, f);
}
__attribute__((unused)) static void uni_big_add(uni_big *d, const uni_big *x, const uni_big *y) {
    uni_u64 carry = 0;
    for (int i = 0; i < d->n; ++i) { uni_u64 s = x->w[i] + y->w[i] + carry; d->w[i] = s & 0xffffffffu; carry = s >> 32; }
}
__attribute__((unused)) static void uni_big_sub_multiple(uni_big *a, const uni_big *b, uni_u64 f) {
    uni_u64 carry = 0, borrow = 0;
    for (int i = 0; i < a->n; ++i) {
        uni_u64 p = b->w[i] * f + carry; carry = p >> 32;
        uni_u64 sub = (p & 0xffffffffu) + borrow;
        if (a->w[i] >= sub) { a->w[i] -= sub; borrow = 0; } else { a->w[i] = a->w[i] + 4294967296u - sub; borrow = 1; }
    }
}
__attribute__((unused)) static int uni_big_cmp(const uni_big *a, const uni_big *b) {
    for (int i = a->n - 1; i >= 0; --i) { if (a->w[i] > b->w[i]) return 1; if (a->w[i] < b->w[i]) return -1; }
    return 0;
}
__attribute__((unused)) static int uni_float_integer(char *out, uni_u64 v) {
    char tmp[24]; int n = 0, at = 0;
    do { tmp[n++] = (char)('0' + v % 10); v /= 10; } while (v);
    while (n) out[at++] = tmp[--n];
    return at;
}
__attribute__((unused)) static int uni_float_finite(char *out, uni_u64 f, int e, int unequal) {
    int at = 0;
    if (e <= 0 && e >= -52) {
        uni_u64 shift = (uni_u64)-e;
        if ((f & ((1ull << shift) - 1)) == 0) {
            at = uni_float_integer(out, f >> shift); out[at++] = '.'; out[at++] = '0'; return at;
        }
    }
    int width = ((e < 0 ? -e : e) + 96) / 32 + 1, even = (f & 1) == 0;
    uni_big r, s, mp, mm, t;
    r.n = s.n = mp.n = mm.n = t.n = width;
    uni_big_set(&r, f); uni_big_set(&s, 0); uni_big_set(&mp, 1); uni_big_set(&mm, 1); uni_big_set(&t, 0);
    if (e >= 0) {
        if (unequal) { uni_big_shl(&r, e + 2); uni_big_set(&s, 4); uni_big_shl(&mp, e + 1); uni_big_shl(&mm, e); }
        else { uni_big_shl(&r, e + 1); uni_big_set(&s, 2); uni_big_shl(&mp, e); uni_big_shl(&mm, e); }
    } else {
        uni_big_set(&s, 1);
        if (unequal) { uni_big_shl(&r, 2); uni_big_shl(&s, 2 - e); uni_big_set(&mp, 2); }
        else { uni_big_shl(&r, 1); uni_big_shl(&s, 1 - e); }
    }
    int bits = 0; for (uni_u64 p = f; p; p >>= 1) ++bits;
    int k = ((e + bits - 1) * 30103) / 100000;
    if (k > 0) uni_big_mul_pow10(&s, k);
    if (k < 0) { uni_big_mul_pow10(&r, -k); uni_big_mul_pow10(&mp, -k); if (unequal) uni_big_mul_pow10(&mm, -k); }
    for (;;) {
        uni_big_add(&t, &r, &mp); int c = uni_big_cmp(&t, &s);
        if (c > 0 || (even && c == 0)) { uni_big_mul(&s, 10); ++k; } else break;
    }
    for (;;) {
        uni_big_add(&t, &r, &mp); uni_big_mul(&t, 10); int c = uni_big_cmp(&t, &s);
        if (c > 0 || (even && c == 0)) break;
        uni_big_mul(&r, 10); uni_big_mul(&mp, 10); if (unequal) uni_big_mul(&mm, 10); --k;
    }
    int top = s.n - 1; while (top > 0 && s.w[top] == 0) --top;
    uni_u64 divisor = s.w[top] + 1;
    char digits[24]; int count = 0;
    for (;;) {
        uni_big_mul(&r, 10); uni_big_mul(&mp, 10); if (unequal) uni_big_mul(&mm, 10);
        uni_u64 window = top + 1 < r.n ? (r.w[top + 1] << 32) | r.w[top] : r.w[top];
        uni_u64 estimate = window / divisor; if (estimate > 9) estimate = 9;
        if (estimate) uni_big_sub_multiple(&r, &s, estimate);
        int digit = (int)estimate;
        while (uni_big_cmp(&r, &s) >= 0) { uni_big_sub_multiple(&r, &s, 1); ++digit; }
        int low_cmp = uni_big_cmp(&r, unequal ? &mm : &mp);
        int low = low_cmp < 0 || (even && low_cmp == 0);
        uni_big_add(&t, &r, &mp); int high_cmp = uni_big_cmp(&t, &s);
        int high = high_cmp > 0 || (even && high_cmp == 0);
        int done = 1;
        if (low && high) {
            t = r; uni_big_shl(&t, 1); int half = uni_big_cmp(&t, &s);
            if (half > 0 || (half == 0 && (digit & 1))) ++digit;
        } else if (high) ++digit;
        else if (!low) done = 0;
        digits[count++] = (char)digit;
        if (done) break;
    }
    if (k > -4 && k <= 16) {
        if (k <= 0) { out[at++] = '0'; out[at++] = '.'; for (int i = 0; i < -k; ++i) out[at++] = '0';
                      for (int i = 0; i < count; ++i) out[at++] = (char)('0' + digits[i]); }
        else if (k >= count) { for (int i = 0; i < count; ++i) out[at++] = (char)('0' + digits[i]);
                               for (int i = count; i < k; ++i) out[at++] = '0';
                               out[at++] = '.'; out[at++] = '0'; }
        else for (int i = 0; i < count; ++i) { if (i == k) out[at++] = '.'; out[at++] = (char)('0' + digits[i]); }
    } else {
        for (int i = 0; i < count; ++i) { if (i == 1) out[at++] = '.'; out[at++] = (char)('0' + digits[i]); }
        int x = k - 1; out[at++] = 'e'; out[at++] = x < 0 ? '-' : '+'; if (x < 0) x = -x;
        if (x >= 100) out[at++] = (char)('0' + x / 100);
        out[at++] = (char)('0' + x / 10 % 10); out[at++] = (char)('0' + x % 10);
    }
    return at;
}
__attribute__((unused)) static int uni_format_float(char *out, double value, int precision) {
    int at = 0; uni_u64 mantissa; int biased, negative, top, bias, width;
    if (precision == 32) {
        float narrow = (float)value; uni_u32 bits; __builtin_memcpy(&bits, &narrow, 4);
        negative = (int)(bits >> 31); biased = (int)((bits >> 23) & 255); mantissa = bits & 8388607u;
        top = 255; bias = 150; width = 23;
    } else {
        uni_u64 bits; __builtin_memcpy(&bits, &value, 8);
        negative = (int)(bits >> 63); biased = (int)((bits >> 52) & 2047); mantissa = bits & 4503599627370495ull;
        top = 2047; bias = 1075; width = 52;
    }
    if (biased == top && mantissa) { out[0] = 'n'; out[1] = 'a'; out[2] = 'n'; return 3; }
    if (negative) out[at++] = '-';
    if (biased == top) { out[at++] = 'i'; out[at++] = 'n'; out[at++] = 'f'; }
    else if (!biased && !mantissa) { out[at++] = '0'; out[at++] = '.'; out[at++] = '0'; }
    else if (!biased) at += uni_float_finite(out + at, mantissa, 1 - bias, 0);
    else at += uni_float_finite(out + at, mantissa + (1ull << width), biased - bias, !mantissa && biased > 1);
    return at;
}

#ifdef __wasm__
#ifndef UNI_FREESTANDING
__attribute__((import_module("env"), import_name("write")))
extern void uni_host_write(const char *, uni_u32);
__attribute__((import_module("env"), import_name("integer")))
extern void uni_host_integer(uni_i64, int);
static void uni_write(uni_str s) { uni_host_write(s.data, (uni_u32)s.len); }
/* Floats format in the module, as natively, so no host formatter decides their text. */
static void uni_float(double x, int precision) {
    char text[48];
    uni_host_write(text, (uni_u32)uni_format_float(text, x, precision));
}
static void uni_integer(uni_i64 x, int is_unsigned) { uni_host_integer(x, is_unsigned); }
#endif
void *memcpy(void *dst, const void *src, __SIZE_TYPE__ n) {
    unsigned char *d = dst; const unsigned char *s = src;
    for (__SIZE_TYPE__ i = 0; i < n; ++i) d[i] = s[i];
    return dst;
}
void *memset(void *dst, int value, __SIZE_TYPE__ n) {
    unsigned char *d = dst;
    for (__SIZE_TYPE__ i = 0; i < n; ++i) d[i] = (unsigned char)value;
    return dst;
}
#else
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#if defined(UNI_ALLOC_PROFILE) && !defined(__wasm__)
/* Opt-in allocation profile (uni.py profile --alloc). Domain 0 is the system
   heap, 1 is arena blocks. Preprocessed away unless the flag is given. */
static uni_u64 uni_alloc_profile_counts[2][3], uni_alloc_profile_live, uni_alloc_profile_peak;
static void uni_alloc_profile_dump(void) {
    const char *path=getenv("UNI_ALLOC_PROFILE_OUT");
    FILE *f=path ? fopen(path,"w") : stderr;
    if (!f) return;
    fprintf(f,"uni-alloc-profile 1 %llu %llu %llu %llu %llu %llu %llu %llu\n",
        uni_alloc_profile_counts[0][0],uni_alloc_profile_counts[0][1],uni_alloc_profile_counts[0][2],
        uni_alloc_profile_counts[1][0],uni_alloc_profile_counts[1][1],uni_alloc_profile_counts[1][2],
        uni_alloc_profile_peak,uni_alloc_profile_live);
    if (path) fclose(f);
}
static void uni_alloc_profile_allocate(int domain, uni_u64 bytes) {
    static int registered;
    if (!registered) { registered=1; atexit(uni_alloc_profile_dump); }
    ++uni_alloc_profile_counts[domain][0]; uni_alloc_profile_counts[domain][1]+=bytes;
    uni_alloc_profile_live+=bytes;
    if (uni_alloc_profile_live>uni_alloc_profile_peak) uni_alloc_profile_peak=uni_alloc_profile_live;
}
static void uni_alloc_profile_release(int domain, uni_u64 bytes) {
    ++uni_alloc_profile_counts[domain][2]; uni_alloc_profile_live-=bytes;
}
#endif
static void uni_write(uni_str s) { fwrite(s.data, 1, (size_t)s.len, stdout); }
static void uni_float(double x, int precision) {
    char text[48];
    fwrite(text, 1, (size_t)uni_format_float(text, x, precision), stdout);
}
static void uni_integer(uni_i64 x, int is_unsigned) {
    if (is_unsigned) printf("%llu", (uni_u64)x); else printf("%lld", x);
}
#endif
#ifdef __wasm__
static void uni_trap(void) { __builtin_trap(); }
#else
/* Output printed before a trap stays observable, as in Wasm and the interpreter. */
static void uni_trap(void) { fflush(stdout); __builtin_trap(); }
#endif
/* Single-threaded runtime identity namespace; tokens never recycle. */
UNI_RUNTIME_STORAGE uni_u64 uni_identity_counter UNI_RUNTIME_INIT(= 0);
static uni_u64 uni_identity_token(void) {
    if (uni_identity_counter == ~0ULL) uni_trap();
    return ++uni_identity_counter;
}
static int uni_str_eq(uni_str a, uni_str b) {
    if (a.len != b.len) return 0;
    for (uni_u64 i = 0; i < a.len; ++i) if (a.data[i] != b.data[i]) return 0;
    return 1;
}

/* Explicit buffer allocation uses a process/instance-lifetime allocator. A
   deterministic ceiling makes allocation failure testable on every platform. */
#ifndef UNI_FREESTANDING
#define UNI_ALLOCATION_LIMIT (64ULL * 1024ULL * 1024ULL)
UNI_RUNTIME_STORAGE uni_u64 uni_live_allocations UNI_RUNTIME_INIT(= 0);
#ifdef __wasm__
extern unsigned char __heap_base;
typedef struct uni_block { uni_u64 size; struct uni_block *next; int free; } uni_block;
/* Released blocks only, so a search never walks live blocks. */
UNI_RUNTIME_STORAGE uni_block *uni_free_blocks UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE uni_u64 uni_heap_end UNI_RUNTIME_INIT(= 0);
static void *uni_allocate(uni_u64 bytes) {
    if (!bytes) return 0;
    if (bytes > UNI_ALLOCATION_LIMIT) return 0;
    bytes = (bytes + 15) & ~15ULL;
    for (uni_block **link=&uni_free_blocks; *link; link=&(*link)->next) {
        uni_block *b=*link;
        if (b->size >= bytes) { *link=b->next; b->next=0; b->free=0; ++uni_live_allocations; return b+1; }
    }
    if (!uni_heap_end) uni_heap_end = ((uni_u64)(unsigned long)&__heap_base + 15) & ~15ULL;
    uni_u64 end = uni_heap_end + sizeof(uni_block) + bytes;
    if (end > 0xffffffffULL) return 0;
    uni_u64 current = (uni_u64)__builtin_wasm_memory_size(0) * 65536ULL;
    if (end > current && __builtin_wasm_memory_grow(0, (end-current+65535)/65536) == (__SIZE_TYPE__)-1) return 0;
    uni_block *block = (uni_block *)(unsigned long)uni_heap_end;
    block->size=bytes; block->free=0; block->next=0;
    uni_heap_end=end; ++uni_live_allocations;
    return block+1;
}
static void uni_release(void *ptr) {
    if (!ptr) return;
    uni_block *block = ((uni_block *)ptr)-1;
    if (block->free) uni_trap();
    block->free=1; --uni_live_allocations;
    block->next=uni_free_blocks; uni_free_blocks=block;
}
#else
#ifdef UNI_ALLOC_PROFILE
/* The profiled build keeps the size in a 16-byte header so a release can
   subtract it; no other build contains this branch. */
static void *uni_allocate(uni_u64 bytes) {
    if (!bytes || bytes > UNI_ALLOCATION_LIMIT) return 0;
    uni_u64 *p=malloc((size_t)bytes+16);
    if (!p) return 0;
    p[0]=bytes; ++uni_live_allocations; uni_alloc_profile_allocate(0,bytes);
    return p+2;
}
static void uni_release(void *ptr) {
    if (!ptr) return;
    uni_u64 *p=((uni_u64 *)ptr)-2;
    uni_alloc_profile_release(0,p[0]); free(p); --uni_live_allocations;
}
#else
static void *uni_allocate(uni_u64 bytes) {
    if (!bytes || bytes > UNI_ALLOCATION_LIMIT) return 0;
    void *p=malloc((size_t)bytes);
    if (p) ++uni_live_allocations;
    return p;
}
static void uni_release(void *ptr) {
    if (ptr) { free(ptr); --uni_live_allocations; }
}
#endif
#endif

#ifdef __wasm__
__attribute__((import_module("env"), import_name("read")))
extern int uni_host_read(uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("write_bytes")))
extern int uni_host_write_bytes(const uni_u8 *, uni_u32);
static int uni_input(uni_u8 *data, uni_u32 capacity) { return uni_host_read(data,capacity); }
static int uni_output(const uni_u8 *data, uni_u32 count) { return uni_host_write_bytes(data,count); }
#else
static int uni_input(uni_u8 *data, uni_u32 capacity) {
    size_t n=fread(data,1,capacity,stdin);
    if (ferror(stdin)) return -1;
    return (int)n;
}
static int uni_output(const uni_u8 *data, uni_u32 count) {
    if (fwrite(data,1,count,stdout)!=count || fflush(stdout)) return -1;
    return 0;
}
#endif
/* Native first slab covers typical inputs in one lazily mapped block, so
   growth neither copies nor faults in pages the input never reaches. Wasm
   memory only grows, so it keeps the small first slab. */
#ifdef __wasm__
#define UNI_INPUT_FIRST_SLAB 4096ULL
#else
#define UNI_INPUT_FIRST_SLAB (1024ULL * 1024ULL)
#endif
static uni_str uni_read_all(uni_u8 **out, uni_u64 *length) {
    uni_u8 *data=0; uni_u64 used=0,capacity=0;
    *out=0; *length=0;
    while (1) {
        if (used==capacity) {
            uni_u64 next=capacity ? capacity*2 : UNI_INPUT_FIRST_SLAB;
            if (next>UNI_ALLOCATION_LIMIT) {
                uni_u8 extra; int count=uni_input(&extra,1);
                if (count>1) uni_trap();
                if (!count) break;
                uni_release(data);
                return count<0 ? (uni_str){"input read failed",17} : (uni_str){"allocation failed",17};
            }
            uni_u8 *fresh=uni_allocate(next);
            if (!fresh) { uni_release(data); return (uni_str){"allocation failed",17}; }
            for (uni_u64 i=0;i<used;++i) fresh[i]=data[i];
            uni_release(data); data=fresh; capacity=next;
        }
        int count=uni_input(data+used,(uni_u32)(capacity-used));
        if (count<0) { uni_release(data); return (uni_str){"input read failed",17}; }
        if (!count) break;
        if ((uni_u32)count>capacity-used) uni_trap();
        used+=(uni_u32)count;
    }
    if (!used) { uni_release(data); data=0; }
    *out=data; *length=used;
    return (uni_str){0};
}
#endif
