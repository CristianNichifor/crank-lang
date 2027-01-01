/* The small platform runtime. No allocator is used by fixed-size values. */
#if defined(_MSC_VER) && !defined(__clang__)
/* MSVC (/std:c11, which also turns on the conforming preprocessor): the GNU
   spellings used below and in the emitted C, mapped once here so that GCC and
   Clang still compile the text they always did. No pthread there yet, so a
   program runs its tasks on the calling thread. */
#define UNI_MSVC 1
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <malloc.h>
#include <intrin.h>
#undef UNI_THREADS
#define UNI_THREADS 0
#define __INT8_TYPE__ int8_t
#define __UINT8_TYPE__ uint8_t
#define __INT16_TYPE__ int16_t
#define __UINT16_TYPE__ uint16_t
#define __INT32_TYPE__ int32_t
#define __UINT32_TYPE__ uint32_t
#define __INT64_TYPE__ int64_t
#define __UINT64_TYPE__ uint64_t
#define __SIZE_TYPE__ size_t
#define _Thread_local __declspec(thread)
/* Each name of an attribute list becomes its __declspec, where it has one. */
#define __attribute__(list) UNI_MSVC_ATTRIBUTES list
#define UNI_MSVC_ATTRIBUTES(...) UNI_MSVC_PICK(__VA_ARGS__, UNI_MSVC_A4, UNI_MSVC_A3, UNI_MSVC_A2, UNI_MSVC_A1, 0)(__VA_ARGS__)
#define UNI_MSVC_PICK(a, b, c, d, name, ...) name
#define UNI_MSVC_A1(a) UNI_MSVC_ATTRIBUTE_##a
#define UNI_MSVC_A2(a, b) UNI_MSVC_ATTRIBUTE_##a UNI_MSVC_ATTRIBUTE_##b
#define UNI_MSVC_A3(a, b, c) UNI_MSVC_ATTRIBUTE_##a UNI_MSVC_ATTRIBUTE_##b UNI_MSVC_ATTRIBUTE_##c
#define UNI_MSVC_A4(a, b, c, d) UNI_MSVC_ATTRIBUTE_##a UNI_MSVC_ATTRIBUTE_##b UNI_MSVC_ATTRIBUTE_##c UNI_MSVC_ATTRIBUTE_##d
#define UNI_MSVC_ATTRIBUTE_unused
#define UNI_MSVC_ATTRIBUTE_used
#define UNI_MSVC_ATTRIBUTE_cold
/* Not __forceinline: beside the inline that is already there it is warning C4141. */
#define UNI_MSVC_ATTRIBUTE_always_inline
#define UNI_MSVC_ATTRIBUTE_noinline __declspec(noinline)
#define UNI_MSVC_ATTRIBUTE_noreturn __declspec(noreturn)
#define UNI_MSVC_ATTRIBUTE_weak __declspec(selectany)
#define UNI_MSVC_ATTRIBUTE_aligned(bytes) __declspec(align(bytes))
#define UNI_MSVC_ATTRIBUTE_visibility(name)
#define UNI_MSVC_ATTRIBUTE_section(name)
#define UNI_MSVC_ATTRIBUTE_target(name)
#define __builtin_memcpy memcpy
#define __builtin_memmove memmove
#define __builtin_offsetof offsetof
#define __builtin_sqrt sqrt
#define __builtin_sqrtf sqrtf
#define __builtin_trunc trunc
#define __builtin_trap() __fastfail(7)
#define __builtin_unreachable() __assume(0)
#define __builtin_bswap16 _byteswap_ushort
#define __builtin_bswap32 _byteswap_ulong
#define __builtin_bswap64 _byteswap_uint64
#define __builtin_clz uni_msvc_clz
#define __builtin_ctz uni_msvc_ctz
#define __builtin_clzll uni_msvc_clzll
#define __builtin_ctzll uni_msvc_ctzll
#define __builtin_popcount uni_msvc_popcount
#define __builtin_popcountll uni_msvc_popcountll
#define __builtin_alloca_with_align(size, bits) \
    ((void *)(((uintptr_t)_alloca((size) + (bits) / 8) + (bits) / 8 - 1) & ~(uintptr_t)((bits) / 8 - 1)))
/* As the builtins, 0 is not a valid argument of the four scans. */
static inline int uni_msvc_clz(unsigned int x) { unsigned long at; _BitScanReverse(&at, x); return 31 - (int)at; }
static inline int uni_msvc_ctz(unsigned int x) { unsigned long at; _BitScanForward(&at, x); return (int)at; }
static inline int uni_msvc_clzll(unsigned long long x) {
    unsigned int high = (unsigned int)(x >> 32);
    return high ? uni_msvc_clz(high) : 32 + uni_msvc_clz((unsigned int)x);
}
static inline int uni_msvc_ctzll(unsigned long long x) {
    unsigned int low = (unsigned int)x;
    return low ? uni_msvc_ctz(low) : 32 + uni_msvc_ctz((unsigned int)(x >> 32));
}
static inline int uni_msvc_popcountll(unsigned long long x) {
    x -= (x >> 1) & 0x5555555555555555ULL;
    x = (x & 0x3333333333333333ULL) + ((x >> 2) & 0x3333333333333333ULL);
    x = (x + (x >> 4)) & 0x0f0f0f0f0f0f0f0fULL;
    return (int)((x * 0x0101010101010101ULL) >> 56);
}
static inline int uni_msvc_popcount(unsigned int x) { return uni_msvc_popcountll(x); }
/* The high and low halves of a * b, without the 128-bit type. */
static inline unsigned long long uni_msvc_mul_wide(unsigned long long a, unsigned long long b, unsigned long long *high) {
    unsigned long long a0 = (unsigned int)a, a1 = a >> 32, b0 = (unsigned int)b, b1 = b >> 32;
    unsigned long long low = a0 * b0, first = a1 * b0 + (low >> 32), second = a0 * b1 + (unsigned int)first;
    *high = a1 * b1 + (first >> 32) + (second >> 32);
    return (second << 32) | (unsigned int)low;
}
/* base:atomic cells. Every order is the full barrier of the Interlocked
   intrinsics; a load is a plain read, which is atomic for an aligned cell. */
#define __ATOMIC_RELAXED 0
#define __ATOMIC_CONSUME 1
#define __ATOMIC_ACQUIRE 2
#define __ATOMIC_RELEASE 3
#define __ATOMIC_ACQ_REL 4
#define __ATOMIC_SEQ_CST 5
#define UNI_MSVC_ATOMIC(name, type, raw, suffix) \
    static inline type uni_msvc_swap_##name(type *cell, type value) { \
        return (type)_InterlockedExchange##suffix((raw volatile *)cell, (raw)value); } \
    static inline type uni_msvc_fetch_add_##name(type *cell, type value) { \
        return (type)_InterlockedExchangeAdd##suffix((raw volatile *)cell, (raw)value); } \
    static inline _Bool uni_msvc_exchange_##name(type *cell, type *expected, type desired) { \
        type seen = (type)_InterlockedCompareExchange##suffix((raw volatile *)cell, (raw)desired, (raw)*expected); \
        _Bool same = seen == *expected; *expected = seen; return same; } \
    static inline type uni_msvc_fetch_and_##name(type *cell, type value) { \
        return (type)_InterlockedAnd##suffix((raw volatile *)cell, (raw)value); } \
    static inline type uni_msvc_fetch_or_##name(type *cell, type value) { \
        return (type)_InterlockedOr##suffix((raw volatile *)cell, (raw)value); }
UNI_MSVC_ATOMIC(i8, signed char, char, 8)
UNI_MSVC_ATOMIC(u8, unsigned char, char, 8)
UNI_MSVC_ATOMIC(i16, short, short, 16)
UNI_MSVC_ATOMIC(u16, unsigned short, short, 16)
UNI_MSVC_ATOMIC(i32, int, long, )
UNI_MSVC_ATOMIC(u32, unsigned int, long, )
UNI_MSVC_ATOMIC(i64, long long, __int64, 64)
UNI_MSVC_ATOMIC(u64, unsigned long long, __int64, 64)
static inline void *uni_msvc_swap_pointer(void *cell, void *value) { return _InterlockedExchangePointer((void *volatile *)cell, value); }
#define UNI_MSVC_ATOMIC_CHOICE(operation, cell) _Generic(*(cell), \
    signed char: uni_msvc_##operation##_i8, unsigned char: uni_msvc_##operation##_u8, \
    short: uni_msvc_##operation##_i16, unsigned short: uni_msvc_##operation##_u16, \
    int: uni_msvc_##operation##_i32, unsigned int: uni_msvc_##operation##_u32, \
    long long: uni_msvc_##operation##_i64, unsigned long long: uni_msvc_##operation##_u64
#define __atomic_load_n(cell, order) (*(cell))
#define __atomic_exchange_n(cell, value, order) UNI_MSVC_ATOMIC_CHOICE(swap, cell), default: uni_msvc_swap_pointer)((cell), (value))
#define __atomic_store_n(cell, value, order) ((void)__atomic_exchange_n(cell, value, order))
#define __atomic_fetch_add(cell, value, order) UNI_MSVC_ATOMIC_CHOICE(fetch_add, cell))((cell), (value))
#define __atomic_fetch_sub(cell, value, order) __atomic_fetch_add(cell, 0 - (value), order)
#define __atomic_add_fetch(cell, value, order) (__atomic_fetch_add(cell, value, order) + (value))
#define __atomic_sub_fetch(cell, value, order) (__atomic_fetch_sub(cell, value, order) - (value))
#define __atomic_fetch_and(cell, value, order) UNI_MSVC_ATOMIC_CHOICE(fetch_and, cell))((cell), (value))
#define __atomic_fetch_or(cell, value, order) UNI_MSVC_ATOMIC_CHOICE(fetch_or, cell))((cell), (value))
/* The flag is one byte, as GCC has it. */
#define __atomic_test_and_set(flag, order) (_InterlockedExchange8((char volatile *)(flag), 1) != 0)
#define __atomic_clear(flag, order) ((void)_InterlockedExchange8((char volatile *)(flag), 0))
#define __atomic_compare_exchange_n(cell, expected, desired, weak, success, failure) \
    UNI_MSVC_ATOMIC_CHOICE(exchange, cell))((cell), (expected), (desired))
/* __builtin_add_overflow and the like. As there, the operands may have any
   integer types: the result is exact, as a sign and a size, and overflows when
   the type of the result cannot hold it. Each operand is named three times,
   so it must have no effect of its own; the emitted C passes values. */
typedef struct { unsigned long long size; _Bool negative, beyond; } uni_msvc_exact;
static inline uni_msvc_exact uni_msvc_exact_add(_Bool a_negative, unsigned long long a, _Bool b_negative, unsigned long long b) {
    uni_msvc_exact r = {0, 0, 0};
    if (a_negative == b_negative) { r.size = a + b; r.beyond = r.size < a; r.negative = a_negative && (r.size || r.beyond); }
    else if (a >= b) { r.size = a - b; r.negative = a_negative && r.size; }
    else { r.size = b - a; r.negative = b_negative; }
    return r;
}
static inline uni_msvc_exact uni_msvc_exact_sub(_Bool a_negative, unsigned long long a, _Bool b_negative, unsigned long long b) {
    return uni_msvc_exact_add(a_negative, a, !b_negative, b);
}
static inline uni_msvc_exact uni_msvc_exact_mul(_Bool a_negative, unsigned long long a, _Bool b_negative, unsigned long long b) {
    uni_msvc_exact r = {0, 0, 0}; unsigned long long high;
    r.size = uni_msvc_mul_wide(a, b, &high); r.beyond = high != 0;
    r.negative = a_negative != b_negative && (r.size || r.beyond);
    return r;
}
/* The wrapped result, and whether the exact one is out of the range of bits. */
#define UNI_MSVC_STORE(name, type, bits, is_signed) \
    static inline _Bool uni_msvc_store_##name(uni_msvc_exact r, type *out) { \
        *out = (type)(r.negative ? 0 - r.size : r.size); \
        if (r.beyond) return 1; \
        if (is_signed) return r.size > (~0ULL >> (65 - (bits))) + r.negative; \
        return r.negative || r.size > ~0ULL >> (64 - (bits)); }
UNI_MSVC_STORE(i8, signed char, 8, 1)
UNI_MSVC_STORE(u8, unsigned char, 8, 0)
UNI_MSVC_STORE(i16, short, 16, 1)
UNI_MSVC_STORE(u16, unsigned short, 16, 0)
UNI_MSVC_STORE(i32, int, 32, 1)
UNI_MSVC_STORE(u32, unsigned int, 32, 0)
/* long is its own type, 32 bits wide on Windows. */
UNI_MSVC_STORE(long, long, (int)(8 * sizeof(long)), 1)
UNI_MSVC_STORE(ulong, unsigned long, (int)(8 * sizeof(long)), 0)
UNI_MSVC_STORE(i64, long long, 64, 1)
UNI_MSVC_STORE(u64, unsigned long long, 64, 0)
#define UNI_MSVC_SIZE(x) ((x) < 0 ? 0 - (unsigned long long)(x) : (unsigned long long)(x))
#define UNI_MSVC_OVERFLOW(operation, a, b, out) _Generic(*(out), \
    signed char: uni_msvc_store_i8, unsigned char: uni_msvc_store_u8, \
    short: uni_msvc_store_i16, unsigned short: uni_msvc_store_u16, \
    int: uni_msvc_store_i32, unsigned int: uni_msvc_store_u32, \
    long: uni_msvc_store_long, unsigned long: uni_msvc_store_ulong, \
    long long: uni_msvc_store_i64, unsigned long long: uni_msvc_store_u64)( \
        uni_msvc_exact_##operation((a) < 0, UNI_MSVC_SIZE(a), (b) < 0, UNI_MSVC_SIZE(b)), (out))
#define __builtin_add_overflow(a, b, out) UNI_MSVC_OVERFLOW(add, a, b, out)
#define __builtin_sub_overflow(a, b, out) UNI_MSVC_OVERFLOW(sub, a, b, out)
#define __builtin_mul_overflow(a, b, out) UNI_MSVC_OVERFLOW(mul, a, b, out)
#endif
#ifndef UNI_RUNTIME_STORAGE
/* unused: a counter such as uni_live_allocations may only be written in a
   build, and Clang 23 rejects that under -Wunused-but-set-global. */
#define UNI_RUNTIME_STORAGE static __attribute__((unused))
#endif
#ifndef UNI_RUNTIME_INIT
#define UNI_RUNTIME_INIT(...) __VA_ARGS__
#endif
/* Small functions returning a reference or view into their arguments; see
   CBackend.borrowed_lookup. */
#ifndef UNI_LOOKUP
#ifdef __OPTIMIZE__
#define UNI_LOOKUP __attribute__((always_inline))
#else
#define UNI_LOOKUP
#endif
#endif
/* Marks a function shared between native units that has exactly one call site
   in the program. One unit inlines such a function whatever its size, because
   it is static with a single use; across units (ThinLTO) it is external, so
   optimizing builds ask for the same inlining explicitly. -O0 keeps calls. */
#ifndef UNI_SINGLE_CALL
#ifdef __OPTIMIZE__
#define UNI_SINGLE_CALL __attribute__((always_inline))
#else
#define UNI_SINGLE_CALL
#endif
#endif
typedef signed char uni_i8;
typedef unsigned char uni_u8;
typedef int uni_i32;
typedef unsigned int uni_u32;
/* The types behind int64_t and uint64_t: C may assume that memory written through
   another type, long long here, did not change the caller's int64_t. */
typedef __INT64_TYPE__ uni_i64;
typedef __UINT64_TYPE__ uni_u64;
/* Native C slices of usize point to size_t. On Darwin this is unsigned
   long while uint64_t is unsigned long long, distinct for C aliasing.
   Crank keeps usize 64 bits even on wasm32 and other narrow hosts. */
#if __SIZEOF_SIZE_T__ == 8
typedef __SIZE_TYPE__ uni_usize;
#else
typedef uni_u64 uni_usize;
#endif
typedef struct { const char *data; uni_u64 len; } uni_str;
/* A C object spans at most PTRDIFF_MAX bytes and every slice element takes at
   least one byte, so a slice length never exceeds UNI_OBJECT_SIZE_MAX. Stating
   it at function entry lets Clang prove offset + k cannot wrap once offset is
   below the length, dropping those overflow branches. */
#define UNI_OBJECT_SIZE_MAX 0x7fffffffffffffffULL
#if defined(__has_builtin)
#if __has_builtin(__builtin_assume)
#define UNI_ASSUME(x) __builtin_assume(x)
#endif
#endif
#ifndef UNI_ASSUME
#define UNI_ASSUME(x) ((void)0)
#endif
/* bytes_move: one memmove natively. The Wasm build links no libc, so there the
   builtin becomes one memory.copy, which Direct Wasm emits too. */
#ifdef __wasm__
__attribute__((target("bulk-memory")))
#endif
static __attribute__((unused)) void uni_move(uni_u8 *to, const uni_u8 *from, uni_u64 count) {
    if (count) __builtin_memmove(to, from, (__SIZE_TYPE__)count);
}
#ifdef __wasm__
/* Runs that do not overlap, or whose target is the lower one. An engine leaves
   the compiled code for a memory.copy or memory.fill, which costs more than a
   short run: up to 64 bytes move as words and fewer than 8 in a loop without a
   call. The last word is read first, as the others may write over it. */
__attribute__((noinline, target("bulk-memory")))
static __attribute__((unused)) void uni_copy_long(uni_u8 *to, const uni_u8 *from, __SIZE_TYPE__ count) {
    uni_u64 word, last;
    if (count > 64) { __builtin_memmove(to, from, count); return; }
    __builtin_memcpy(&last, from + count - 8, 8);
#pragma clang loop unroll(disable)
    for (__SIZE_TYPE__ i = 0; i + 8 < count; i += 8) {
        __builtin_memcpy(&word, from + i, 8); __builtin_memcpy(to + i, &word, 8);
    }
    __builtin_memcpy(to + count - 8, &last, 8);
}
/* A short run whose length Clang knows: it unrolls the loop and often folds it away. */
#define UNI_KNOWN_SHORT(count) (__builtin_constant_p(count) && (count) <= 64)
static inline __attribute__((unused)) void uni_copy(uni_u8 *to, const uni_u8 *from, uni_u64 count) {
    if (UNI_KNOWN_SHORT(count)) for (uni_u64 i = 0; i < count; ++i) to[i] = from[i];
    else if (count >= 8) uni_copy_long(to, from, (__SIZE_TYPE__)count);
    else
#pragma clang loop unroll(disable)
        for (uni_u64 i = 0; i < count; ++i) to[i] = from[i];
}
/* Equal bytes: words from 8 to 128 bytes. The shortest come first, as a test costs more than their bytes. */
__attribute__((noinline, target("bulk-memory")))
static __attribute__((unused)) void uni_fill_any(uni_u8 *at, uni_u8 byte, __SIZE_TYPE__ count) {
    uni_u8 *end = at + count;
    if (count < 8) {
#pragma clang loop unroll(disable)
        while (at != end) *at++ = byte;
    } else if (count > 128) __builtin_memset(at, byte, count);
    else {
        uni_u64 word = byte * 0x0101010101010101ull;
#pragma clang loop unroll(disable)
        for (; at < end - 8; at += 8) __builtin_memcpy(at, &word, 8);
        __builtin_memcpy(end - 8, &word, 8);
    }
}
static inline __attribute__((unused)) void uni_fill(void *to, uni_u8 byte, uni_u64 count) {
    if (UNI_KNOWN_SHORT(count)) for (uni_u64 i = 0; i < count; ++i) ((uni_u8 *)to)[i] = byte;
    else uni_fill_any(to, byte, (__SIZE_TYPE__)count);
}
#endif
#if defined(UNI_WATCH_STACK) && defined(__linux__) && !defined(__wasm__)
#ifdef UNI_STACK_WATCH_UNIT
/* C for another build system: c_stack_watch.h is at the top of this file. */
#define UNI_WATCH_MAIN(replace) uni_watch_stack(replace)
#define UNI_WATCH_WORKER(memory, size) uni_watch_worker(memory, size)
#else
/* c_stack_watch.h. Weak, since a build that compiles module.c alone does not have that unit. */
__attribute__((weak, visibility("hidden"))) void uni_watch_stack(int replace);
__attribute__((weak, visibility("hidden"))) void uni_watch_worker(void *memory, unsigned long size);
#define UNI_WATCH_MAIN(replace) do { if (uni_watch_stack) uni_watch_stack(replace); } while (0)
#define UNI_WATCH_WORKER(memory, size) do { if (uni_watch_worker) uni_watch_worker(memory, size); } while (0)
#endif
#if defined(__clang__)
/* Debug builds: the functions of the program in one section, and a table of their places. */
#define UNI_PLACED _Pragma("clang section text=\"crank_text\"")
#define UNI_PLACE(name, place) _Pragma("clang section text=\"\"") \
    static const struct { void (*function)(void); const char *text; } uni_place_##name \
    __attribute__((used, section("crank_places"))) = { (void (*)(void))name, place };
#endif
#else
#undef UNI_WATCH_STACK
#define UNI_WATCH_MAIN(replace) ((void)0)
#endif
#ifndef UNI_PLACED
#define UNI_PLACED
#define UNI_PLACE(name, place)
#endif
/* bytes_find: the first position of byte at or after from, or length when there
   is none. One memchr where a C library is linked; Wasm and a freestanding
   object link none and search eight bytes at a time, as Direct Wasm does. */
static __attribute__((unused)) uni_u64 uni_find(const uni_u8 *data, uni_u64 length, uni_u8 byte, uni_u64 from) {
#if !defined(__wasm__) && !defined(UNI_FREESTANDING)
    if (from >= length) return length;
    const uni_u8 *hit = __builtin_memchr(data + from, byte, (__SIZE_TYPE__)(length - from));
    if (!hit) return length;
    /* Only a miss returns length. A hit lies in [from, length), so an
       inlined caller can branch on hit before computing the offset. */
    uni_u64 at = (uni_u64)(hit - data);
    UNI_ASSUME(at >= from);
    UNI_ASSUME(at < length);
    return at;
#else
    uni_u64 at = from;
    if (length >= 8) {
        /* A byte of hits has its high bit set where the word holds byte. Bits
           above the first hit may be false, so the lowest counts. */
        uni_u64 pattern = byte * 0x0101010101010101ULL;
        for (uni_u64 last = length - 8; at <= last; at += 8) {
            uni_u64 word;
            __builtin_memcpy(&word, data + at, 8);
            #if defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
            word = __builtin_bswap64(word);
            #endif
            word ^= pattern;
            uni_u64 hits = (word - 0x0101010101010101ULL) & ~word & 0x8080808080808080ULL;
            if (hits) return at + ((uni_u64)__builtin_ctzll(hits) >> 3);
        }
    }
    for (; at < length; ++at) if (data[at] == byte) return at;
    return length;
#endif
}
#if !defined(UNI_THREADS) || defined(__wasm__)
#undef UNI_THREADS
#define UNI_THREADS 0
#endif
#if UNI_THREADS
/* Process-wide counters a pool worker may change while the caller runs
   another task: relaxed atomics, since only the count matters, never the
   order. The system heap itself is malloc, whose per-thread caches already
   make a worker's allocation contention-free. */
#define UNI_COUNT_UP(x) __atomic_add_fetch(&(x), 1, __ATOMIC_RELAXED)
#define UNI_COUNT_DOWN(x) __atomic_sub_fetch(&(x), 1, __ATOMIC_RELAXED)
#define UNI_COUNT_ADD(x, n) __atomic_add_fetch(&(x), (n), __ATOMIC_RELAXED)
#define UNI_COUNT_SUB(x, n) __atomic_sub_fetch(&(x), (n), __ATOMIC_RELAXED)
#else
#define UNI_COUNT_UP(x) (++(x))
#define UNI_COUNT_DOWN(x) (--(x))
#define UNI_COUNT_ADD(x, n) ((x) += (n))
#define UNI_COUNT_SUB(x, n) ((x) -= (n))
#endif
#if UNI_THREADS
/* Strategy B of docs/design/concurrency-design.md for effect-free scalar tasks: a
   fixed pool of UNI_THREADS - 1 workers plus the caller, one bounded FIFO run
   queue, caller-runs when the queue is full. A waiter takes its own task back
   if no worker has started it, so nested scopes cannot deadlock. The task
   state is read and written only under the lock, so a frame is never touched
   after its waiter returns. The lock, the two wake-ups, the yield and the
   worker start are pthreads, or on Windows a slim reader-writer lock, condition
   variables and CreateThread. */
#ifdef _WIN32
#include <stddef.h>
/* Declared by hand so the runtime does not pull in windows.h. An SRWLOCK and a
   CONDITION_VARIABLE are one pointer each, all zero when fresh. */
typedef struct { void *opaque; } uni_pool_lock_t;
typedef struct { void *opaque; } uni_pool_cond_t;
__declspec(dllimport) void __stdcall AcquireSRWLockExclusive(uni_pool_lock_t *lock);
__declspec(dllimport) void __stdcall ReleaseSRWLockExclusive(uni_pool_lock_t *lock);
__declspec(dllimport) int __stdcall SleepConditionVariableSRW(uni_pool_cond_t *cond, uni_pool_lock_t *lock, unsigned long milliseconds, unsigned long flags);
__declspec(dllimport) void __stdcall WakeConditionVariable(uni_pool_cond_t *cond);
__declspec(dllimport) void __stdcall WakeAllConditionVariable(uni_pool_cond_t *cond);
__declspec(dllimport) void *__stdcall CreateThread(void *attributes, size_t stack, unsigned long (__stdcall *start)(void *), void *argument, unsigned long flags, unsigned long *id);
__declspec(dllimport) int __stdcall CloseHandle(void *handle);
__declspec(dllimport) int __stdcall SwitchToThread(void);
struct HINSTANCE__;
__declspec(dllimport) int __stdcall GetModuleHandleExA(unsigned long flags, const char *address, struct HINSTANCE__ **module);
#define UNI_POOL_INIT {{0}, {0}, {0}}
#define UNI_POOL_LOCK() AcquireSRWLockExclusive(&uni_pool.lock)
#define UNI_POOL_UNLOCK() ReleaseSRWLockExclusive(&uni_pool.lock)
#define UNI_POOL_WAIT(cond) SleepConditionVariableSRW(&uni_pool.cond, &uni_pool.lock, 0xffffffffUL /* INFINITE */, 0)
#define UNI_POOL_WAKE_ONE(cond) WakeConditionVariable(&uni_pool.cond)
#define UNI_POOL_WAKE_ALL(cond) WakeAllConditionVariable(&uni_pool.cond)
#define UNI_POOL_YIELD() SwitchToThread()
#define UNI_POOL_WORKER_RESULT unsigned long __stdcall
#define UNI_WORKER_STACK ((size_t)8 << 20)
#define UNI_STACK_RESERVATION 0x10000UL /* STACK_SIZE_PARAM_IS_A_RESERVATION */
#else
#include <pthread.h>
#include <sched.h>
typedef pthread_mutex_t uni_pool_lock_t;
typedef pthread_cond_t uni_pool_cond_t;
#define UNI_POOL_INIT {PTHREAD_MUTEX_INITIALIZER, PTHREAD_COND_INITIALIZER, PTHREAD_COND_INITIALIZER}
#define UNI_POOL_LOCK() pthread_mutex_lock(&uni_pool.lock)
#define UNI_POOL_UNLOCK() pthread_mutex_unlock(&uni_pool.lock)
#define UNI_POOL_WAIT(cond) pthread_cond_wait(&uni_pool.cond, &uni_pool.lock)
#define UNI_POOL_WAKE_ONE(cond) pthread_cond_signal(&uni_pool.cond)
#define UNI_POOL_WAKE_ALL(cond) pthread_cond_broadcast(&uni_pool.cond)
#define UNI_POOL_YIELD() sched_yield()
#define UNI_POOL_WORKER_RESULT void *
#endif
typedef struct uni_task {
    void (*run)(struct uni_task *); int state;
    /* Its place, for uni_trap_turn: the batch, the task that started the batch, and the end of the run. */
    struct uni_task **batch, *outer; unsigned index; int ended;
} uni_task;
/* The task this thread runs. */
UNI_RUNTIME_STORAGE _Thread_local uni_task *uni_running UNI_RUNTIME_INIT(= 0);
#define UNI_TASK_QUEUE 256
/* One pool per program: every C unit includes this header, so the state is a
   definition in the runtime unit and a declaration elsewhere. Only the first
   submit anywhere starts the workers. The functions stay static; they reach
   the same state from any unit. */
struct uni_pool_state {
    uni_pool_lock_t lock; uni_pool_cond_t work, done;
    uni_task *queue[UNI_TASK_QUEUE]; unsigned head, count; int started;
};
UNI_RUNTIME_STORAGE struct uni_pool_state uni_pool UNI_RUNTIME_INIT(= UNI_POOL_INIT);
/* Under the pool lock, reclaim a queued task without moving any live
   entries. Callers usually reclaim from the tail. Release its empty slots
   immediately so a busy worker cannot leave the queue full of holes. */
static void uni_pool_remove_at(unsigned slot) {
    uni_pool.queue[slot] = 0;
    while (uni_pool.count && !uni_pool.queue[(uni_pool.head + uni_pool.count - 1) % UNI_TASK_QUEUE])
        uni_pool.count--;
}
static int uni_pool_take_back(uni_task *task) {
    for (unsigned j = uni_pool.count; j; j--) {
        unsigned slot = (uni_pool.head + j - 1) % UNI_TASK_QUEUE;
        if (uni_pool.queue[slot] != task) continue;
        uni_pool_remove_at(slot);
        return 1;
    }
    return 0;
}
static void uni_run_task(uni_task *task) {
    uni_task *outer = uni_running;
    uni_running = task;
    task->run(task);
    uni_running = outer;
    __atomic_store_n(&task->ended, 1, __ATOMIC_RELEASE);
}
#define UNI_WORKER_GUARD (64UL * 1024UL * 1024UL) /* a larger frame could step over it into other memory */
static UNI_POOL_WORKER_RESULT uni_pool_worker(void *unused) {
    (void)unused;
#ifdef UNI_WATCH_STACK
    _Alignas(16) unsigned char handler_stack[65536];
    UNI_WATCH_WORKER(handler_stack, sizeof handler_stack);
#endif
    UNI_POOL_LOCK();
    for (;;) {
        while (!uni_pool.count) UNI_POOL_WAIT(work);
        uni_task *task = uni_pool.queue[uni_pool.head];
        uni_pool.queue[uni_pool.head] = 0;
        uni_pool.head = (uni_pool.head + 1) % UNI_TASK_QUEUE; uni_pool.count--;
        if (!task) continue;
        task->state = 1;
        UNI_POOL_UNLOCK();
        uni_run_task(task);
        UNI_POOL_LOCK();
        task->state = 2;
        UNI_POOL_WAKE_ALL(done);
    }
    return 0;
}
static void uni_pool_start_locked(void) {
    if (!uni_pool.started) {
        uni_pool.started = -1; /* No queue consumer until a worker starts. */
#ifdef _WIN32
        /* Persistent workers outlive their host call. Pin this image for
           process lifetime before starting any thread. If the loader refuses,
           keep the caller-only fallback instead of risking an unmapped worker. */
        struct HINSTANCE__ *image;
        if (GetModuleHandleExA(0x04UL | 0x01UL /* FROM_ADDRESS | PIN */, (const char *)&uni_pool, &image)) {
            for (int i = 0; i < UNI_THREADS - 1; i++) {
                void *thread = CreateThread(0, UNI_WORKER_STACK, uni_pool_worker, 0, UNI_STACK_RESERVATION, 0);
                if (thread) { uni_pool.started = 1; CloseHandle(thread); }
            }
        }
#else
        pthread_attr_t guarded;
        int initialized = !pthread_attr_init(&guarded);
        int plain = !initialized || pthread_attr_setguardsize(&guarded, UNI_WORKER_GUARD);
        for (int i = 0; i < UNI_THREADS - 1; i++) {
            pthread_t thread;
            /* A limit on address space can refuse the guard. */
            if ((!plain && !pthread_create(&thread, &guarded, uni_pool_worker, 0))
                || !pthread_create(&thread, 0, uni_pool_worker, 0)) {
                uni_pool.started = 1;
                pthread_detach(thread);
            }
        }
        if (initialized) pthread_attr_destroy(&guarded);
#endif
    }
}
/* Runs a batch of consecutive spawns and returns when every one has ended:
   one lock and one broadcast submit all but the first, the caller runs the
   first, then takes back in one pass the tasks no worker has started. Without
   the executor of task.parallel(host) the caller runs them all in order. */
#define UNI_TASK_GROUP_ORDERED 1
static void uni_task_group_ordered(uni_task **tasks, uni_task **source, unsigned n, uni_u8 executor) {
    if (!executor || UNI_THREADS < 2 || n < 2) {
        for (unsigned i = 0; i < n; i++) source[i]->run(source[i]);
        return;
    }
    unsigned queued = 0;
    for (unsigned i = 0; i < n; i++) { source[i]->batch = source; source[i]->index = i; source[i]->outer = uni_running; }
    UNI_POOL_LOCK();
    uni_pool_start_locked();
    if (uni_pool.started < 0 || (tasks != source && n - 1 > UNI_TASK_QUEUE - uni_pool.count)) {
        UNI_POOL_UNLOCK();
        /* Preserve the task context for trap ordering and nested batches. */
        for (unsigned i = 0; i < n; i++) uni_run_task(source[i]);
        return;
    }
    unsigned start = uni_pool.head + uni_pool.count;
    for (unsigned i = 1; i < n && uni_pool.count < UNI_TASK_QUEUE; i++, queued++) {
        uni_pool.queue[(start + queued) % UNI_TASK_QUEUE] = tasks[i];
        uni_pool.count++;
    }
    if (queued == 1) UNI_POOL_WAKE_ONE(work);
    else if (queued) UNI_POOL_WAKE_ALL(work);
    UNI_POOL_UNLOCK();
    uni_run_task(tasks[0]);
    for (unsigned i = 1 + queued; i < n; i++) uni_run_task(tasks[i]);
    if (!queued) return;
    /* Reclaim ordinary groups from the tail so workers get a chance to start.
       Mixed groups reclaim from the head, keeping finite work ahead of
       additional blocking transfers even after the caller's first transfer. */
    /* State only advances from queued to running to done, so no claimed
       task needs a second look until the final wait for worker completion. */
    unsigned remaining = queued;
    for (uni_task *finished = 0;;) {
        uni_task *mine = 0;
        UNI_POOL_LOCK();
        if (finished) finished->state = 2;
        while (remaining) {
            unsigned i = tasks == source ? remaining : 1 + queued - remaining;
            remaining--;
            if (tasks[i]->state) continue;
            /* A queued task cannot move. Popping or reclaiming its slot
               changes its state under this same lock before any reuse. */
            uni_pool_remove_at((start + i - 1) % UNI_TASK_QUEUE);
            tasks[i]->state = 1;
            mine = tasks[i];
            break;
        }
        if (!mine) {
            for (unsigned i = 1; i <= queued; i++)
                while (tasks[i]->state != 2) UNI_POOL_WAIT(done);
            UNI_POOL_UNLOCK();
            return;
        }
        UNI_POOL_UNLOCK();
        uni_run_task(mine);
        finished = mine;
    }
}
static void uni_task_group(uni_task **tasks, unsigned n, uni_u8 executor) {
    uni_task_group_ordered(tasks, tasks, n, executor);
}
/* A debug build reports the first trap in source order, as the caller alone would: a task that
   traps waits for the tasks before it, and runs the ones that nobody has started. A trap of one
   of those ends the program first. */
static __attribute__((unused, noinline, cold)) void uni_trap_turn(void) {
    for (uni_task *task = uni_running; task; task = task->outer)
        for (unsigned i = 0; i < task->index; i++) {
            uni_task *earlier = task->batch[i];
            UNI_POOL_LOCK();
            int mine = uni_pool_take_back(earlier);
            if (mine) earlier->state = 1;
            UNI_POOL_UNLOCK();
            if (mine) uni_run_task(earlier);
            while (!__atomic_load_n(&earlier->ended, __ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
        }
}
#endif
/* Keeps the constant code of a failure in its own block. Clang would set it
   before the test, which costs each success an instruction and, in a loop, a
   register. */
#define UNI_FAILURE_PATH() __asm__ volatile("")
/* The same where no value is returned beside the code. Wasm then keeps nothing
   free, and the block would cost every check in a loop two instructions. */
#ifndef __wasm__
#define UNI_NATIVE_FAILURE_PATH() UNI_FAILURE_PATH()
#else
#define UNI_NATIVE_FAILURE_PATH() ((void)0)
#endif
/* Clang 22 can discard the length exit of an inlined nested slice loop
   and keep only its break (test_nested_slice_loops). Hide the trip count
   once before entry, even for a constant length. */
#if defined(__clang__) && __clang_major__ == 22 && !defined(__wasm__)
#define UNI_SLICE_END(n) __asm__ volatile("" : "+r"(n))
#else
#define UNI_SLICE_END(n) ((void)0)
#endif
/* Makes the end of a range loop a plain value. Clang looks through it to the
   expression that computed it, and when that is long it compares the index in
   every round instead of counting down. A constant end stays one. */
#ifndef __wasm__
#define UNI_LOOP_END(n) do { if (!__builtin_constant_p(n)) __asm__("" : "+r"(n)); } while (0)
#else
#define UNI_LOOP_END(n) ((void)0)
#endif
#ifndef __wasm__
typedef struct { uni_u64 value; uni_u64 failed; } uni_ires;
/* How an internal (non-exported) function returns an error result. An E!void
   result is the code and an unused byte: one register as it is. */
#define UNI_ERES(T) T
#define UNI_EPACK(T, x) (x)
#define UNI_EUNPACK(T, V, x) (x)
/* An E!T result with a value of at most 32 bits has the code in a register of
   its own: as a struct, code and value would share one, and each return would
   shift them together and each caller apart. */
#define UNI_CRES(T) uni_ires
#define UNI_CPACK(T, x) __extension__ ({ T uni_r = (x); (uni_ires){(uni_u64)uni_r.value, uni_r.failed}; })
/* An error return inside a joined arm, see joined_arm in backend.py: it goes to
   the arm's one exit, which the empty asm keeps a block of its own. */
#define UNI_LEAVE(label, x) do { joined_result = (x); goto label; } while (0)
#define UNI_FAILED_VALUE(x) (x)
#define UNI_EJOIN(r) __asm__("" : "+r"((r).failed))
#define UNI_CJOIN(r) __asm__("" : "+r"((r).value), "+r"((r).failed))
#define UNI_CUNPACK(T, V, x) __extension__ ({ uni_ires uni_i = (x); \
    UNI_ASSUME(uni_i.failed >> 32 == 0 && uni_i.value == (uni_u64)(V)uni_i.value); \
    (T){.failed = (uni_u32)uni_i.failed, .value = (V)uni_i.value}; })
#else
/* The wasm32 C ABI returns a struct through memory: an E!void result travels
   as its code, in the high half of an i64 that holds a value of at most 32 bits
   in the low one. */
#define UNI_ERES(T) uni_u64
#define UNI_EPACK(T, x) ((uni_u64)(x).failed << 32)
#define UNI_EUNPACK(T, V, x) ((T){.failed = (uni_u32)((x) >> 32)})
#define UNI_CRES(T) uni_u64
#define UNI_LEAVE(label, x) return (x)
#define UNI_FAILED_VALUE(x) 0
#define UNI_CPACK(T, x) __extension__ ({ T uni_r = (x); (uni_u64)uni_r.failed << 32 | (uni_u32)uni_r.value; })
#define UNI_CUNPACK(T, V, x) __extension__ ({ uni_u64 uni_i = (x); \
    (T){.failed = (uni_u32)(uni_i >> 32), .value = (V)uni_i}; })
#endif
#ifdef UNI_MSVC
/* MSVC has neither the empty asm nor statement expressions, so an E!T result
   with a small value stays the struct it is, as an E!void result does. */
#undef UNI_FAILURE_PATH
#define UNI_FAILURE_PATH() ((void)0)
#undef UNI_LOOP_END
#define UNI_LOOP_END(n) ((void)0)
#undef UNI_CRES
#define UNI_CRES(T) T
#undef UNI_CPACK
#define UNI_CPACK(T, x) (x)
#undef UNI_CUNPACK
#define UNI_CUNPACK(T, V, x) (x)
#undef UNI_EJOIN
#define UNI_EJOIN(r) ((void)0)
#undef UNI_CJOIN
#define UNI_CJOIN(r) ((void)0)
#endif

/* UNI_FLOAT_FORMATTER: the C backend puts c_pow5_tables.h and c_float_ryu.h here when the program prints a float. */

#ifdef __wasm__
#ifndef UNI_FREESTANDING
__attribute__((import_module("env"), import_name("write")))
extern void uni_host_write(const char *, uni_u32);
__attribute__((import_module("env"), import_name("integer")))
extern void uni_host_integer(uni_i64, int);
static __attribute__((unused)) void uni_write(uni_str s) { uni_host_write(s.data, (uni_u32)s.len); }
/* Floats format in the module, as natively, so no host formatter decides their text. */
#ifdef UNI_PRINTS_FLOATS
static __attribute__((unused)) void uni_float(double x, int precision) {
    char text[48];
    uni_host_write(text, (uni_u32)uni_format_float(text, x, precision));
}
#endif
static __attribute__((unused)) void uni_integer(uni_i64 x, int is_unsigned) { uni_host_integer(x, is_unsigned); }
#endif
void *memcpy(void *dst, const void *src, __SIZE_TYPE__ n) {
    uni_copy(dst, src, n);
    return dst;
}
int memcmp(const void *a, const void *b, __SIZE_TYPE__ n) {
    const unsigned char *p = a, *q = b;
    for (__SIZE_TYPE__ i = 0; i < n; ++i) if (p[i] != q[i]) return p[i] < q[i] ? -1 : 1;
    return 0;
}
void *memset(void *dst, int value, __SIZE_TYPE__ n) {
    uni_fill(dst, (uni_u8)value, n);
    return dst;
}
#elif !defined(UNI_FREESTANDING)
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
/* Crank streams carry bytes. The Windows CRT otherwise translates newlines
   and treats Ctrl-Z as end of input. Only the executable owns these streams. */
static __attribute__((unused)) void uni_binary_stdio(void) {
    FILE *streams[] = {stdin, stdout, stderr};
    for (unsigned i=0; i<3; ++i) {
        int descriptor = _fileno(streams[i]);
        if (descriptor >= 0) (void)_setmode(descriptor, _O_BINARY);
    }
}
#endif
#if defined(UNI_ALLOC_PROFILE) && !defined(__wasm__)
/* Opt-in allocation profile (crank profile --alloc). Domain 0 is the system
   heap, 1 is arena blocks. Preprocessed away unless the flag is given. */
/* One set of counts for the program: a block may be freed by another module's object than made it. */
UNI_RUNTIME_STORAGE uni_u64 uni_alloc_profile_counts[2][3] UNI_RUNTIME_INIT(= {{0}});
UNI_RUNTIME_STORAGE uni_u64 uni_alloc_profile_live UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE uni_u64 uni_alloc_profile_peak UNI_RUNTIME_INIT(= 0);
static __attribute__((unused)) void uni_alloc_profile_dump(void) {
#ifdef _WIN32
    /* Use the wide CRT throughout so the profiler can write to a Unicode temp directory. */
    wchar_t *path=NULL;
    FILE *f=stderr;
    if (_wdupenv_s(&path,NULL,L"UNI_ALLOC_PROFILE_OUT")) return;
    if (path) {
        int failed=_wfopen_s(&f,path,L"w");
        free(path);
        if (failed) return;
    }
#else
    const char *path=getenv("UNI_ALLOC_PROFILE_OUT");
    FILE *f=path ? fopen(path,"w") : stderr;
    if (!f) return;
#endif
    fprintf(f,"uni-alloc-profile 1 %llu %llu %llu %llu %llu %llu %llu %llu\n",
        (unsigned long long)uni_alloc_profile_counts[0][0],(unsigned long long)uni_alloc_profile_counts[0][1],(unsigned long long)uni_alloc_profile_counts[0][2],
        (unsigned long long)uni_alloc_profile_counts[1][0],(unsigned long long)uni_alloc_profile_counts[1][1],(unsigned long long)uni_alloc_profile_counts[1][2],
        (unsigned long long)uni_alloc_profile_peak,(unsigned long long)uni_alloc_profile_live);
    if (f!=stderr) fclose(f);
}
/* A threaded build serialises the profile with a spin lock: the peak needs
   the live total and the maximum updated together. */
#if UNI_THREADS
static volatile char uni_alloc_profile_busy;
#define UNI_ALLOC_PROFILE_LOCK() while (__atomic_test_and_set(&uni_alloc_profile_busy, __ATOMIC_ACQUIRE)) {}
#define UNI_ALLOC_PROFILE_UNLOCK() __atomic_clear(&uni_alloc_profile_busy, __ATOMIC_RELEASE)
#else
#define UNI_ALLOC_PROFILE_LOCK()
#define UNI_ALLOC_PROFILE_UNLOCK()
#endif
static __attribute__((unused)) void uni_alloc_profile_allocate(int domain, uni_u64 bytes) {
    UNI_ALLOC_PROFILE_LOCK();
    ++uni_alloc_profile_counts[domain][0]; uni_alloc_profile_counts[domain][1]+=bytes;
    uni_alloc_profile_live+=bytes;
    if (uni_alloc_profile_live>uni_alloc_profile_peak) uni_alloc_profile_peak=uni_alloc_profile_live;
    UNI_ALLOC_PROFILE_UNLOCK();
}
static __attribute__((unused)) void uni_alloc_profile_release(int domain, uni_u64 bytes) {
    UNI_ALLOC_PROFILE_LOCK();
    ++uni_alloc_profile_counts[domain][2]; uni_alloc_profile_live-=bytes;
    UNI_ALLOC_PROFILE_UNLOCK();
}
#endif
static __attribute__((unused)) void uni_write(uni_str s) { fwrite(s.data, 1, (size_t)s.len, stdout); }
#ifdef UNI_PRINTS_FLOATS
static __attribute__((unused)) void uni_float(double x, int precision) {
    char text[48];
    fwrite(text, 1, (size_t)uni_format_float(text, x, precision), stdout);
}
#endif
/* Keep the formatter's stack buffer and digit loop out of each print caller. */
static __attribute__((noinline, unused)) void uni_integer(uni_i64 x, int is_unsigned) {
    char text[20]; /* UINT64_MAX needs 20 digits; INT64_MIN needs 19 plus its sign. */
    char *end = text + sizeof text, *start = end;
    int negative = !is_unsigned && x < 0;
    uni_u64 magnitude = (uni_u64)x;
    if (negative) magnitude = 0 - magnitude;
    /* Emit two digits per division. Interior pairs include their leading
       zero. The final group is always one or two digits, including zero. */
    static const char pairs[] =
        "0001020304050607080910111213141516171819"
        "2021222324252627282930313233343536373839"
        "4041424344454647484950515253545556575859"
        "6061626364656667686970717273747576777879"
        "8081828384858687888990919293949596979899";
    while (magnitude >= 100) {
        start -= 2;
        __builtin_memcpy(start, pairs + 2 * (magnitude % 100), 2);
        magnitude /= 100;
    }
    if (magnitude < 10) *--start = (char)('0' + magnitude);
    else {
        start -= 2;
        __builtin_memcpy(start, pairs + 2 * magnitude, 2);
    }
    if (negative) *--start = '-';
    fwrite(start, 1, (size_t)(end - start), stdout);
}
#else
/* The four functions a freestanding object may need of its embedder; no header declares them here. */
void *memcpy(void *, const void *, __SIZE_TYPE__);
void *memmove(void *, const void *, __SIZE_TYPE__);
void *memset(void *, int, __SIZE_TYPE__);
int memcmp(const void *, const void *, __SIZE_TYPE__);
#endif
#if defined(__wasm__) || defined(UNI_FREESTANDING)
static __attribute__((unused)) void uni_trap(void) { __builtin_trap(); }
#else
/* Output printed before a trap stays observable, as in Wasm and the interpreter. */
static __attribute__((unused, noreturn)) void uni_trap(void) { fflush(stdout); __builtin_trap(); }
#endif
/* Runtime identity namespace; tokens never recycle. A threaded build counts
   atomically; a wrap to 0 is the exhaustion its caller traps on (R009). */
UNI_RUNTIME_STORAGE uni_u64 uni_identity_counter UNI_RUNTIME_INIT(= 0);
static __attribute__((unused)) uni_u64 uni_identity_token(void) {
    return UNI_COUNT_UP(uni_identity_counter);
}
static __attribute__((unused)) int uni_str_eq(uni_str a, uni_str b) {
    if (a.len != b.len) return 0;
    for (uni_u64 i = 0; i < a.len; ++i) if (a.data[i] != b.data[i]) return 0;
    return 1;
}

/* Storage for a type aligned above 16 (an align(N) field): its allocation is
   alignment bytes longer, the payload starts at the next multiple of alignment
   past the block, and the word before the payload holds the distance back, so
   uni_block_of finds the block for a release or a domain lookup. */
static __attribute__((unused)) void *uni_align_block(void *block, uni_u64 alignment) {
    if (!block) return 0;
    unsigned char *payload=(unsigned char *)(((__UINTPTR_TYPE__)block+alignment) & ~(__UINTPTR_TYPE__)(alignment-1));
    ((uni_u64 *)payload)[-1]=(uni_u64)(payload-(unsigned char *)block);
    return payload;
}
static __attribute__((unused)) void *uni_block_of(void *payload) {
    return payload ? (unsigned char *)payload-((uni_u64 *)payload)[-1] : 0;
}
/* Explicit buffer allocation uses a process/instance-lifetime allocator. A
   deterministic ceiling makes allocation failure testable on every platform. */
#ifndef UNI_FREESTANDING
#define UNI_ALLOCATION_LIMIT (64ULL * 1024ULL * 1024ULL)
UNI_RUNTIME_STORAGE uni_u64 uni_live_allocations UNI_RUNTIME_INIT(= 0);
#ifdef __wasm__
extern unsigned char __heap_base;
typedef struct uni_block { uni_u64 size; struct uni_block *next; int free; } uni_block;
/* Released blocks only, so a search never walks live blocks. A release pushes
   on the recent list. The next allocation takes the last one released that has
   its size and sorts those it passes into lists by size: one per multiple of 16
   below 256, then one per power of two, [256, 512) up to the limit. Bit i is set
   while list i may hold a block; a search clears it when it finds the list
   empty. No sorted block is larger than the bound, so memory that only grows
   skips the search. */
UNI_RUNTIME_STORAGE uni_block *uni_free_recent UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE uni_block *uni_free_blocks[35] UNI_RUNTIME_INIT(= {0});
UNI_RUNTIME_STORAGE uni_u64 uni_free_filled UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE uni_u64 uni_free_bound UNI_RUNTIME_INIT(= 0);
static __attribute__((unused)) uni_u32 uni_free_list(uni_u32 size) {
    return size < 256 ? size >> 4 : 39 - (uni_u32)__builtin_clz(size);
}
static __attribute__((noinline, unused)) uni_block *uni_free_take(uni_u32 size) {
    /* One released block and no other: a loop that frees a large block and
       allocates a smaller one. */
    uni_block *only = uni_free_recent;
    if (only && !only->next && !uni_free_filled && only->size >= size) { uni_free_recent = 0; return only; }
    for (uni_block *b; (b = uni_free_recent);) {
        uni_free_recent = b->next;
        if (b->size == size) return b;
        uni_u32 list = uni_free_list((uni_u32)b->size);
        uni_free_filled |= 1ULL << list;
        if (b->size > uni_free_bound) uni_free_bound = b->size;
        b->next = uni_free_blocks[list]; uni_free_blocks[list] = b;
    }
    if (size > uni_free_bound) return 0;
    /* Only in a power-of-two list can a block be too small for a request of that
       list. A few blocks are looked at first; the rest only before memory grows. */
    uni_u32 list = uni_free_list(size), near = 8;
    uni_block **link = &uni_free_blocks[list];
    for (; near && *link; --near, link = &(*link)->next) {
        uni_block *b = *link;
        if (b->size >= size) { *link = b->next; return b; }
    }
    /* Every block of a later list is large enough. */
    for (uni_u64 later; (later = uni_free_filled & (~1ULL << list));) {
        list = (uni_u32)__builtin_ctzll(later);
        uni_block *b = uni_free_blocks[list];
        if (b) uni_free_blocks[list] = b->next;
        if (!uni_free_blocks[list]) uni_free_filled &= ~(1ULL << list);
        if (b) return b;
    }
    for (; *link; link = &(*link)->next) {
        uni_block *b = *link;
        if (b->size >= size) { *link = b->next; return b; }
    }
    uni_free_bound = size - 16;
    return 0;
}
UNI_RUNTIME_STORAGE uni_u64 uni_heap_end UNI_RUNTIME_INIT(= 0);
static __attribute__((unused)) void *uni_allocate(uni_u64 bytes) {
    if (!bytes) return 0;
    if (bytes > UNI_ALLOCATION_LIMIT) return 0;
    bytes = (bytes + 15) & ~15ULL;
    uni_block *b = uni_free_recent;
    if (b && b->size == bytes) uni_free_recent = b->next;
    else if (b || bytes <= uni_free_bound) b = uni_free_take((uni_u32)bytes);
    if (b) { b->next=0; b->free=0; ++uni_live_allocations; return b+1; }
#ifdef UNI_WASM_TASKS
    /* Page one is shared with the join words. All eight peer stacks fit
       in pages two and three. Only the owner may use this allocator. */
    if (!uni_heap_end) uni_heap_end = 65600;
#else
    if (!uni_heap_end) uni_heap_end = ((uni_u64)(unsigned long)&__heap_base + 15) & ~15ULL;
#endif
    uni_u64 end = uni_heap_end + sizeof(uni_block) + bytes;
    if (end > 0xffffffffULL) return 0;
#ifdef UNI_WASM_TASKS
    if (end > 131072) return 0;
#endif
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
    block->next=uni_free_recent; uni_free_recent=block;
}
#else
#ifdef UNI_ALLOC_PROFILE
/* The profiled build keeps the size in a 16-byte header so a release can
   subtract it; no other build contains this branch. */
static __attribute__((unused)) void *uni_allocate(uni_u64 bytes) {
    if (!bytes || bytes > UNI_ALLOCATION_LIMIT) return 0;
    uni_u64 *p=malloc((size_t)bytes+16);
    if (!p) return 0;
    p[0]=bytes; UNI_COUNT_UP(uni_live_allocations); uni_alloc_profile_allocate(0,bytes);
    return p+2;
}
static __attribute__((unused)) void uni_release(void *ptr) {
    if (!ptr) return;
    uni_u64 *p=((uni_u64 *)ptr)-2;
    uni_alloc_profile_release(0,p[0]); free(p); UNI_COUNT_DOWN(uni_live_allocations);
}
#else
static __attribute__((unused)) void *uni_allocate(uni_u64 bytes) {
    if (!bytes || bytes > UNI_ALLOCATION_LIMIT) return 0;
    void *p=malloc((size_t)bytes);
    if (p) UNI_COUNT_UP(uni_live_allocations);
    return p;
}
static __attribute__((unused)) void uni_release(void *ptr) {
    if (ptr) { free(ptr); UNI_COUNT_DOWN(uni_live_allocations); }
}
/* A null ptr allocates, as in realloc. */
static __attribute__((unused)) void *uni_resize(void *ptr, uni_u64 bytes) {
    void *p=realloc(ptr,(size_t)bytes);
    if (!p) return 0;
    UNI_COUNT_ADD(uni_live_allocations,!ptr);
    return p;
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
#include <errno.h>
#ifndef _WIN32
#include <unistd.h>
/* Keep interrupted reads off the inlined read-all path. */
static __attribute__((unused,cold)) int uni_input_retry(uni_u8 *data, uni_u32 capacity) {
    while (errno==EINTR) {
        ssize_t n=read(STDIN_FILENO,data,capacity);
        if (n>=0) return (int)n;
    }
    return -1;
}
#endif
/* One read may return a short chunk while the writer is still open. Keep
   read-all on this same path so no bytes are stranded in a stdio buffer. */
static __attribute__((unused)) int uni_input(uni_u8 *data, uni_u32 capacity) {
    if (!capacity) return 0;
    if (capacity>0x40000000u) capacity=0x40000000u;
#ifdef _WIN32
    int fd=_fileno(stdin), n;
    if (fd<0) return -1;
    do n=_read(fd,data,capacity); while (n<0 && errno==EINTR);
#else
    ssize_t n=read(STDIN_FILENO,data,capacity);
    if (n<0) return uni_input_retry(data,capacity);
#endif
    return (int)n;
}
static __attribute__((unused)) int uni_output(const uni_u8 *data, uni_u32 count) {
    if ((count && fwrite(data,1,count,stdout)!=count) || fflush(stdout)) return -1;
    return 0;
}
static __attribute__((unused)) int uni_error_output(const uni_u8 *data, uni_u32 count) {
    if ((count && fwrite(data,1,count,stderr)!=count) || fflush(stderr)) return -1;
    return 0;
}
#endif
/* Checked by the guest before dispatch. Worker imports can also end a host wait. */
#ifdef UNI_WASM_TASKS
__attribute__((import_module("env"), import_name("file_read_cancel")))
extern int uni_file_read_cancel(uni_i32, uni_u8 *, uni_u32, uni_i64);
__attribute__((import_module("env"), import_name("file_read_at_cancel")))
extern int uni_file_read_at_cancel(uni_i32, uni_u8 *, uni_u32, uni_u64, uni_i64);
__attribute__((import_module("env"), import_name("file_write_cancel")))
extern int uni_file_write_cancel(uni_i32, const uni_u8 *, uni_u32, uni_i64);
__attribute__((import_module("env"), import_name("read_cancel")))
extern int uni_stdin_read_cancel(uni_u8 *, uni_u32, uni_i64);
__attribute__((import_module("env"), import_name("stream_write_cancel")))
extern int uni_stream_write_cancel(uni_i32, const uni_u8 *, uni_u32, uni_i64);
#else
#define uni_file_read_cancel(fd,p,n,cancel) uni_file_read_some(fd,p,n)
#define uni_file_read_at_cancel(fd,p,n,at,cancel) uni_file_read_at(fd,p,n,at)
#define uni_file_write_cancel(fd,p,n,cancel) uni_file_output(fd,p,n)
#define uni_stdin_read_cancel(p,n,cancel) uni_input(p,n)
static __attribute__((unused)) int uni_stream_write_cancel(
    uni_i32 fd, const uni_u8 *data, uni_u32 count, uni_i64 cancel
) {
    (void)cancel;
    if (fd == 1) return uni_output(data, count);
    if (fd == 2) return uni_error_output(data, count);
    return -1;
}
#endif
/* time.now of a monotonic clock: nanoseconds from an unspecified origin. */
#ifdef __wasm__
__attribute__((import_module("env"), import_name("monotonic_ns")))
extern uni_i64 uni_host_monotonic_ns(void);
static inline uni_i64 uni_monotonic_ns(void) { return uni_host_monotonic_ns(); }
/* time.since_epoch and time.sleep. */
__attribute__((import_module("env"), import_name("wall_ns")))
extern uni_i64 uni_host_wall_ns(void);
__attribute__((import_module("env"), import_name("sleep_ns")))
extern void uni_host_sleep_ns(uni_i64);
static inline uni_i64 uni_wall_ns(void) { return uni_host_wall_ns(); }
static inline void uni_sleep_ns(uni_i64 nanos) { if (nanos > 0) uni_host_sleep_ns(nanos); }
#elif defined(_WIN32) && !defined(UNI_FREESTANDING)
/* Declared by hand so the runtime does not pull in windows.h; a LARGE_INTEGER
   is a 64-bit integer in memory. */
__declspec(dllimport) int __stdcall QueryPerformanceCounter(long long *count);
__declspec(dllimport) int __stdcall QueryPerformanceFrequency(long long *frequency);
static inline uni_i64 uni_monotonic_ns(void) {
    long long count, frequency;
    if (!QueryPerformanceCounter(&count) || !QueryPerformanceFrequency(&frequency) || frequency <= 0) uni_trap();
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
    if (timespec_get(&ts, TIME_UTC) != TIME_UTC) uni_trap();
#else
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) uni_trap();
#endif
    return (uni_i64)ts.tv_sec * 1000000000 + (uni_i64)ts.tv_nsec;
}
#endif
#if !defined(__wasm__) && !defined(UNI_FREESTANDING)
#include <time.h>
/* time.since_epoch: the wall clock, nanoseconds since 1970-01-01 UTC. */
static inline uni_i64 uni_wall_ns(void) {
    struct timespec ts;
    if (timespec_get(&ts, TIME_UTC) != TIME_UTC) uni_trap();
    return (uni_i64)ts.tv_sec * 1000000000 + (uni_i64)ts.tv_nsec;
}
/* time.sleep: at least nanos; a signal that wakes it early resumes the rest. */
#ifdef _WIN32
__declspec(dllimport) void __stdcall Sleep(unsigned long milliseconds);
static inline void uni_sleep_ns(uni_i64 nanos) {
    if (nanos <= 0) return;
    /* The outer sleep loop recomputes the remaining span. Avoid INFINITE. */
    uni_u64 millis = ((uni_u64)nanos + 999999) / 1000000;
    Sleep((unsigned long)(millis < 0xffffffffu ? millis : 0xfffffffeu));
}
#else
extern int nanosleep(const struct timespec *, struct timespec *);
static inline void uni_sleep_ns(uni_i64 nanos) {
    if (nanos <= 0) return;
    struct timespec wait = { (time_t)(nanos / 1000000000), (long)(nanos % 1000000000) }, rest;
    while (nanosleep(&wait, &rest)) {
        if (errno != EINTR) uni_trap();
        wait = rest;
    }
}
#endif
#endif
/* Native first slab covers typical inputs in one lazily mapped block, so
   growth neither copies nor faults in pages the input never reaches. Wasm
   memory only grows, so it keeps the small first slab. */
#ifdef __wasm__
#define UNI_INPUT_FIRST_SLAB 4096ULL
#else
#define UNI_INPUT_FIRST_SLAB (1024ULL * 1024ULL)
#endif
/* A full slab moves to one of next bytes; on failure it stays as it was. The C
   library can remap a large slab, where a copy faults in every page of both.
   Only an allocation and a release keep the counts of a profiled build and the
   peak of a --memory-limit build, which every backend charges alike. Not cold:
   Clang would compile the copy for size, a byte in each round. */
#if defined(__wasm__) || defined(UNI_MEMORY_LIMIT) || defined(UNI_ALLOC_PROFILE)
static __attribute__((unused)) uni_u8 *uni_grow_input(uni_u8 *data, uni_u64 used, uni_u64 next) {
    uni_u8 *fresh=uni_allocate(next);
    if (!fresh || !data) return fresh;
#ifdef __wasm__
    uni_copy(fresh,data,used);
#else
    for (uni_u64 i=0;i<used;++i) fresh[i]=data[i];
#endif
    uni_release(data);
    return fresh;
}
#else
/* One call serves the first slab too: a second one costs the caller registers. */
static __attribute__((unused)) uni_u8 *uni_grow_input(uni_u8 *data, uni_u64 used, uni_u64 next) {
    (void)used;
    return uni_resize(data,next);
}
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
            uni_u8 *fresh=uni_grow_input(data,used,next); \
            if (!fresh) { uni_release(data); return (uni_str){"allocation failed",17}; } \
            data=fresh; capacity=next; \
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
