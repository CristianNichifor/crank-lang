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
    else { uni_o.value = (uni_u64)uni_r.value; } uni_o; })
#define UNI_IUNPACK(T, V, x) __extension__ ({ uni_ires uni_i = (x); T uni_r = {0}; \
    if (uni_i.failed) { uni_r.failed = 1; uni_r.error.data = uni_ires_error.data; \
        uni_r.error.len = uni_ires_error.len; } \
    else { uni_r.value = (V)uni_i.value; } uni_r; })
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


#ifdef __wasm__
#ifndef UNI_FREESTANDING
__attribute__((import_module("env"), import_name("write")))
extern void uni_host_write(const char *, uni_u32);
__attribute__((import_module("env"), import_name("number")))
extern void uni_host_number(double, int);
__attribute__((import_module("env"), import_name("integer")))
extern void uni_host_integer(uni_i64, int);
static __attribute__((unused)) void uni_write(uni_str s) { uni_host_write(s.data, (uni_u32)s.len); }
static __attribute__((unused)) void uni_float(double x, int precision) { uni_host_number(x, precision); }
static __attribute__((unused)) void uni_integer(uni_i64 x, int is_unsigned) { uni_host_integer(x, is_unsigned); }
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
static __attribute__((unused)) void uni_alloc_profile_dump(void) {
    const char *path=getenv("UNI_ALLOC_PROFILE_OUT");
    FILE *f=path ? fopen(path,"w") : stderr;
    if (!f) return;
    fprintf(f,"uni-alloc-profile 1 %llu %llu %llu %llu %llu %llu %llu %llu\n",
        uni_alloc_profile_counts[0][0],uni_alloc_profile_counts[0][1],uni_alloc_profile_counts[0][2],
        uni_alloc_profile_counts[1][0],uni_alloc_profile_counts[1][1],uni_alloc_profile_counts[1][2],
        uni_alloc_profile_peak,uni_alloc_profile_live);
    if (path) fclose(f);
}
static __attribute__((unused)) void uni_alloc_profile_allocate(int domain, uni_u64 bytes) {
    static int registered;
    if (!registered) { registered=1; atexit(uni_alloc_profile_dump); }
    ++uni_alloc_profile_counts[domain][0]; uni_alloc_profile_counts[domain][1]+=bytes;
    uni_alloc_profile_live+=bytes;
    if (uni_alloc_profile_live>uni_alloc_profile_peak) uni_alloc_profile_peak=uni_alloc_profile_live;
}
static __attribute__((unused)) void uni_alloc_profile_release(int domain, uni_u64 bytes) {
    ++uni_alloc_profile_counts[domain][2]; uni_alloc_profile_live-=bytes;
}
#endif
static __attribute__((unused)) void uni_write(uni_str s) { fwrite(s.data, 1, (size_t)s.len, stdout); }
static __attribute__((unused)) void uni_float(double x, int precision) {
    // printf gives a NaN its sign bit; every backend prints a NaN as "nan".
    if (x != x) { fputs("nan", stdout); return; }
    printf(precision == 32 ? "%.9g" : "%.17g", x);
}
static __attribute__((unused)) void uni_integer(uni_i64 x, int is_unsigned) {
    if (is_unsigned) printf("%llu", (uni_u64)x); else printf("%lld", x);
}
#endif
#ifdef __wasm__
static __attribute__((unused)) void uni_trap(void) { __builtin_trap(); }
#else
/* Output printed before a trap stays observable, as in Wasm and the interpreter. */
static __attribute__((unused)) void uni_trap(void) { fflush(stdout); __builtin_trap(); }
#endif
/* Single-threaded runtime identity namespace; tokens never recycle. */
UNI_RUNTIME_STORAGE uni_u64 uni_identity_counter UNI_RUNTIME_INIT(= 0);
static __attribute__((unused)) uni_u64 uni_identity_token(void) {
    if (uni_identity_counter == ~0ULL) uni_trap();
    return ++uni_identity_counter;
}
static __attribute__((unused)) int uni_str_eq(uni_str a, uni_str b) {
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
static __attribute__((unused)) void *uni_allocate(uni_u64 bytes) {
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
static __attribute__((unused)) void uni_release(void *ptr) {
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
static __attribute__((unused)) void *uni_allocate(uni_u64 bytes) {
    if (!bytes || bytes > UNI_ALLOCATION_LIMIT) return 0;
    uni_u64 *p=malloc((size_t)bytes+16);
    if (!p) return 0;
    p[0]=bytes; ++uni_live_allocations; uni_alloc_profile_allocate(0,bytes);
    return p+2;
}
static __attribute__((unused)) void uni_release(void *ptr) {
    if (!ptr) return;
    uni_u64 *p=((uni_u64 *)ptr)-2;
    uni_alloc_profile_release(0,p[0]); free(p); --uni_live_allocations;
}
#else
static __attribute__((unused)) void *uni_allocate(uni_u64 bytes) {
    if (!bytes || bytes > UNI_ALLOCATION_LIMIT) return 0;
    void *p=malloc((size_t)bytes);
    if (p) ++uni_live_allocations;
    return p;
}
static __attribute__((unused)) void uni_release(void *ptr) {
    if (ptr) { free(ptr); --uni_live_allocations; }
}
#endif
#endif

#ifdef __wasm__
__attribute__((import_module("env"), import_name("read")))
extern int uni_host_read(uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("write_bytes")))
extern int uni_host_write_bytes(const uni_u8 *, uni_u32);
static __attribute__((unused)) int uni_input(uni_u8 *data, uni_u32 capacity) { return uni_host_read(data,capacity); }
static __attribute__((unused)) int uni_output(const uni_u8 *data, uni_u32 count) { return uni_host_write_bytes(data,count); }
__attribute__((import_module("env"), import_name("write_error")))
extern int uni_host_write_error(const uni_u8 *, uni_u32);
static __attribute__((unused)) int uni_error_output(const uni_u8 *data, uni_u32 count) { return uni_host_write_error(data,count); }
#else
static __attribute__((unused)) int uni_input(uni_u8 *data, uni_u32 capacity) {
    size_t n=fread(data,1,capacity,stdin);
    if (ferror(stdin)) return -1;
    return (int)n;
}
static __attribute__((unused)) int uni_output(const uni_u8 *data, uni_u32 count) {
    if (fwrite(data,1,count,stdout)!=count || fflush(stdout)) return -1;
    return 0;
}
static __attribute__((unused)) int uni_error_output(const uni_u8 *data, uni_u32 count) {
    if (fwrite(data,1,count,stderr)!=count || fflush(stderr)) return -1;
    return 0;
}
#endif
/* time.now of a monotonic clock: nanoseconds from an unspecified origin. */
#ifdef __wasm__
__attribute__((import_module("env"), import_name("monotonic_ns")))
extern uni_i64 uni_host_monotonic_ns(void);
static inline uni_i64 uni_monotonic_ns(void) { return uni_host_monotonic_ns(); }
#elif defined(_WIN32) && !defined(UNI_FREESTANDING)
/* Declared by hand so the runtime does not pull in windows.h; a LARGE_INTEGER
   is a 64-bit integer in memory. */
__declspec(dllimport) int __stdcall QueryPerformanceCounter(long long *count);
__declspec(dllimport) int __stdcall QueryPerformanceFrequency(long long *frequency);
static inline uni_i64 uni_monotonic_ns(void) {
    long long count, frequency;
    QueryPerformanceCounter(&count);
    QueryPerformanceFrequency(&frequency);
    /* Split so count * 1e9 does not overflow for long uptimes. */
    return (uni_i64)(count / frequency) * 1000000000
         + (uni_i64)((count % frequency) * 1000000000 / frequency);
}
#elif !defined(UNI_FREESTANDING)
#include <time.h>
#ifndef CLOCK_MONOTONIC /* -std=c11 hides the POSIX declarations */
extern int clock_gettime(int, struct timespec *);
#if defined(__APPLE__)
#define CLOCK_MONOTONIC 6
#elif defined(__FreeBSD__) || defined(__DragonFly__)
#define CLOCK_MONOTONIC 4
#elif defined(__OpenBSD__) || defined(__NetBSD__)
#define CLOCK_MONOTONIC 3
#elif defined(__linux__)
#define CLOCK_MONOTONIC 1
#else
#define UNI_CLOCK_C11 /* unknown platform: C11 wall time, not monotonic */
#endif
#endif
static inline uni_i64 uni_monotonic_ns(void) {
    struct timespec ts;
#ifdef UNI_CLOCK_C11
    timespec_get(&ts, TIME_UTC);
#else
    clock_gettime(CLOCK_MONOTONIC, &ts);
#endif
    return (uni_i64)ts.tv_sec * 1000000000 + (uni_i64)ts.tv_nsec;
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
/* One read-all loop for every input source. A macro rather than a function
   pointer so the stdin path compiles to the same code at every optimization
   level; READ(pointer, capacity) returns a count, 0 at EOF, negative on error. */
#define UNI_READ_ALL_BODY(READ) \
    uni_u8 *data=0; uni_u64 used=0,capacity=0; \
    *out=0; *length=0; \
    while (1) { \
        if (used==capacity) { \
            uni_u64 next=capacity ? capacity*2 : UNI_INPUT_FIRST_SLAB; \
            if (next>UNI_ALLOCATION_LIMIT) { \
                uni_u8 extra; int count=READ(&extra,1); \
                if (count>1) uni_trap(); \
                if (!count) break; \
                uni_release(data); \
                return count<0 ? (uni_str){"input read failed",17} : (uni_str){"allocation failed",17}; \
            } \
            uni_u8 *fresh=uni_allocate(next); \
            if (!fresh) { uni_release(data); return (uni_str){"allocation failed",17}; } \
            for (uni_u64 i=0;i<used;++i) fresh[i]=data[i]; \
            uni_release(data); data=fresh; capacity=next; \
        } \
        int count=READ(data+used,(uni_u32)(capacity-used)); \
        if (count<0) { uni_release(data); return (uni_str){"input read failed",17}; } \
        if (!count) break; \
        if ((uni_u32)count>capacity-used) uni_trap(); \
        used+=(uni_u32)count; \
    } \
    if (!used) { uni_release(data); data=0; } \
    *out=data; *length=used; \
    return (uni_str){0};
static __attribute__((unused)) uni_str uni_read_all(uni_u8 **out, uni_u64 *length) {
    UNI_READ_ALL_BODY(uni_input)
}
#endif
