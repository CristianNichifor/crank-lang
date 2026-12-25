"""The MSVC block of c_runtime.h, compiled by GCC against stand-ins for the MSVC intrinsics.

No MSVC runs here: this checks that the block is valid C, that the attribute
mapping expands as intended, and that the overflow, scan and wide-multiply
fallbacks agree with the GCC builtins they replace.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNTIME = Path(__file__).parents[1] / "runtime/c/c_runtime.h"
START = "#if defined(_MSC_VER) && !defined(__clang__)\n"
END = "#define __builtin_mul_overflow(a, b, out) UNI_MSVC_OVERFLOW(mul, a, b, out)\n#endif\n"

INTRIN = r"""
#define __declspec(x) UNI_DECLSPEC_##x
#define UNI_DECLSPEC_noinline __attribute__((noinline))
#define UNI_DECLSPEC_noreturn __attribute__((noreturn))
#define UNI_DECLSPEC_selectany __attribute__((weak))
#define UNI_DECLSPEC_thread __thread
/* The MinGW headers express the Win32 calling convention as a GNU
   attribute. Both GNU spellings pass through the runtime attribute map. */
#define UNI_DECLSPEC_dllimport __attribute__((dllimport))
#define UNI_MSVC_ATTRIBUTE_dllimport __attribute__((dllimport))
#define UNI_MSVC_ATTRIBUTE___stdcall__ __attribute__((__stdcall__))
#define UNI_DECLSPEC_align(n) __attribute__((aligned(n)))
static inline unsigned char _BitScanReverse(unsigned long *at, unsigned long x) { *at = 31 - __builtin_clz((unsigned int)x); return 1; }
static inline unsigned char _BitScanForward(unsigned long *at, unsigned long x) { *at = __builtin_ctzl(x); return 1; }
#ifndef __int64
typedef long long __int64;
#endif
#define UNI_INTERLOCKED(suffix, type) \
    static inline type _InterlockedExchange##suffix(volatile void *cell, type value) { return __atomic_exchange_n((type *)cell, value, __ATOMIC_SEQ_CST); } \
    static inline type _InterlockedExchangeAdd##suffix(volatile void *cell, type value) { return __atomic_fetch_add((type *)cell, value, __ATOMIC_SEQ_CST); } \
    static inline type _InterlockedCompareExchange##suffix(volatile void *cell, type desired, type expected) { \
        __atomic_compare_exchange_n((type *)cell, &expected, desired, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST); return expected; } \
    static inline type _InterlockedAnd##suffix(volatile void *cell, type value) { return __atomic_fetch_and((type *)cell, value, __ATOMIC_SEQ_CST); } \
    static inline type _InterlockedOr##suffix(volatile void *cell, type value) { return __atomic_fetch_or((type *)cell, value, __ATOMIC_SEQ_CST); }
/* The 32-bit ones take long, which is 32 bits wide only on Windows. */
UNI_INTERLOCKED(8, char) UNI_INTERLOCKED(16, short) UNI_INTERLOCKED(, int) UNI_INTERLOCKED(64, __int64)
static inline void *_InterlockedExchangePointer(void *volatile *cell, void *value) { return __atomic_exchange_n(cell, value, __ATOMIC_SEQ_CST); }
static inline void __fastfail(unsigned code) { (void)code; __builtin_trap(); }
#define __assume(x) ((void)0)
/* GCC's offsetof is the builtin that the block renames. */
#undef offsetof
#define offsetof(type, member) ((size_t)&((type *)0)->member)
#define _alloca __builtin_alloca
/* MinGW's stdlib.h already declares all three CRT functions. Keep the
   stand-ins private while the runtime still uses the MSVC spellings. */
#define _byteswap_ushort probe_byteswap_ushort
#define _byteswap_ulong probe_byteswap_ulong
#define _byteswap_uint64 probe_byteswap_uint64
static inline unsigned short _byteswap_ushort(unsigned short x) { return (unsigned short)(x << 8 | x >> 8); }
static inline unsigned long _byteswap_ulong(unsigned long x) { return ((x & 0xff) << 24) | ((x & 0xff00) << 8) | ((x >> 8) & 0xff00) | ((x >> 24) & 0xff); }
static inline unsigned long long _byteswap_uint64(unsigned long long x) { return ((unsigned long long)_byteswap_ulong((unsigned long)(x & 0xffffffffu)) << 32) | _byteswap_ulong((unsigned long)(x >> 32)); }
"""

# The real builtins, taken before the block renames them.
PROGRAM_HEAD = r"""
#define REAL(operation, type) \
    static int real_##operation##_##type(type a, type b, type *out) { return __builtin_##operation##_overflow(a, b, out); }
#define REALS(type) REAL(add, type) REAL(sub, type) REAL(mul, type)
typedef signed char i8; typedef unsigned char u8; typedef short i16; typedef unsigned short u16;
typedef int i32; typedef unsigned int u32; typedef long long i64; typedef unsigned long long u64;
REALS(i8) REALS(u8) REALS(i16) REALS(u16) REALS(i32) REALS(u32) REALS(i64) REALS(u64)
#define MIX(operation, name, A, B, R) \
    static int mix_##operation##_##name(u64 a, u64 b, u64 *out) { R r; int failed = __builtin_##operation##_overflow((A)a, (B)b, &r); *out = (u64)r; return failed; }
#define MIXES(name, A, B, R) MIX(add, name, A, B, R) MIX(sub, name, A, B, R) MIX(mul, name, A, B, R)
#define EVERY_MIX(X) X(a, u64, i8, i32) X(b, i64, u64, u64) X(c, i32, u32, i64) X(d, u64, u64, i8) X(e, i64, i64, u64) X(f, u8, i64, u16) X(g, i64, u32, i64) X(h, u64, i64, i64)
EVERY_MIX(MIXES)
static int real_clz(unsigned x) { return __builtin_clz(x); }
static int real_ctz(unsigned x) { return __builtin_ctz(x); }
static int real_clzll(u64 x) { return __builtin_clzll(x); }
static int real_ctzll(u64 x) { return __builtin_ctzll(x); }
static int real_popcountll(u64 x) { return __builtin_popcountll(x); }
static u64 real_high(u64 a, u64 b) { return (u64)(((unsigned __int128)a * b) >> 64); }
"""

PROGRAM_TAIL = r"""
static __attribute__((unused, noinline, cold)) int three(void) { return 3; }
static inline __attribute__((unused)) __attribute__((noinline)) int four(int unused_argument __attribute__((unused))) { return 4; }
typedef struct __attribute__((aligned(64))) { int x; } padded;
__attribute__((weak, visibility("hidden"))) int shared_state = 5;
static const u64 EDGES[] = {0, 1, 2, 3, 7, 127, 128, 255, 256, 32767, 32768, 65535, 65536, 0x7fffffffULL, 0x80000000ULL,
    0xffffffffULL, 0x100000000ULL, 0x7fffffffffffffffULL, 0x8000000000000000ULL, 0xfffffffffffffffeULL, 0xffffffffffffffffULL,
    0x123456789abcdef0ULL, 0xdeadbeefcafef00dULL};
#define COUNT (sizeof EDGES / sizeof EDGES[0])
#define CHECK(operation, type) do { type x = (type)EDGES[i], y = (type)EDGES[j], mine, real; \
    int a = __builtin_##operation##_overflow(x, y, &mine), b = real_##operation##_##type(x, y, &real); \
    if (a != b || mine != real) { printf("%s %s %llu %llu\n", #operation, #type, EDGES[i], EDGES[j]); return 1; } } while (0)
#define CHECK_MIX(operation, name, A, B, R) do { R mine; u64 real; \
    int x = __builtin_##operation##_overflow((A)EDGES[i], (B)EDGES[j], &mine), y = mix_##operation##_##name(EDGES[i], EDGES[j], &real); \
    if (x != y || (u64)mine != real) { printf("%s %s %llu %llu\\n", #operation, #name, EDGES[i], EDGES[j]); return 1; } } while (0);
#define CHECK_MIXES(name, A, B, R) CHECK_MIX(add, name, A, B, R) CHECK_MIX(sub, name, A, B, R) CHECK_MIX(mul, name, A, B, R)
#define CHECKS(type) CHECK(add, type); CHECK(sub, type); CHECK(mul, type)
int main(void) {
    if (three() != 3 || four(0) != 4 || _Alignof(padded) != 64 || shared_state != 5) return 2;
    for (unsigned i = 0; i < COUNT; i++) {
        for (unsigned j = 0; j < COUNT; j++) {
            CHECKS(i8); CHECKS(u8); CHECKS(i16); CHECKS(u16); CHECKS(i32); CHECKS(u32); CHECKS(i64); CHECKS(u64);
            EVERY_MIX(CHECK_MIXES)
            u64 high, low = uni_msvc_mul_wide(EDGES[i], EDGES[j], &high);
            if (low != EDGES[i] * EDGES[j] || high != real_high(EDGES[i], EDGES[j])) return 3;
        }
        u64 x = EDGES[i];
        if (x && (__builtin_clzll(x) != real_clzll(x) || __builtin_ctzll(x) != real_ctzll(x))) return 4;
        if ((u32)x && (__builtin_clz((u32)x) != real_clz((u32)x) || __builtin_ctz((u32)x) != real_ctz((u32)x))) return 5;
        if (__builtin_popcountll(x) != real_popcountll(x) || __builtin_popcount((u32)x) != real_popcountll((u32)x)) return 6;
    }
    u64 cell = 5, seen = 4; i8 small = -3; void *place = 0;
    if (__atomic_fetch_add(&cell, 2, __ATOMIC_SEQ_CST) != 5 || __atomic_exchange_n(&cell, 9, __ATOMIC_RELAXED) != 7) return 9;
    if (__atomic_compare_exchange_n(&cell, &seen, 1, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST) || seen != 9) return 10;
    if (!__atomic_compare_exchange_n(&cell, &seen, 1, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST) || __atomic_load_n(&cell, __ATOMIC_ACQUIRE) != 1) return 11;
    __atomic_store_n(&small, 4, __ATOMIC_RELEASE); __atomic_store_n(&place, &cell, __ATOMIC_RELEASE);
    if (__atomic_fetch_add(&small, 1, __ATOMIC_SEQ_CST) != 4 || small != 5 || place != &cell) return 12;
    if (__atomic_add_fetch(&cell, 4, __ATOMIC_RELAXED) != 5 || __atomic_sub_fetch(&cell, 2, __ATOMIC_RELAXED) != 3) return 13;
    if (__atomic_fetch_sub(&cell, 3, __ATOMIC_RELAXED) != 3 || cell != 0) return 14;
    u32 claims = 5; volatile char busy = 0;
    if (__atomic_fetch_or(&claims, 2u, __ATOMIC_ACQUIRE) != 5 || __atomic_fetch_and(&claims, ~1u, __ATOMIC_RELEASE) != 7 || claims != 6) return 15;
    if (__atomic_test_and_set(&busy, __ATOMIC_ACQUIRE) || !__atomic_test_and_set(&busy, __ATOMIC_ACQUIRE)) return 16;
    __atomic_clear(&busy, __ATOMIC_RELEASE);
    if (busy) return 17;
    unsigned char *aligned = __builtin_alloca_with_align(48, 128);
    if ((uintptr_t)aligned % 16) return 7;
    memset(aligned, 1, 48);
    if (__builtin_bswap32(0x11223344u) != 0x44332211u || __builtin_bswap64(0x1122334455667788ULL) != 0x8877665544332211ULL) return 8;
    puts("ok");
    return 0;
}
"""


def msvc_block():
    text = RUNTIME.read_text()
    start = text.index(START)
    return text[start:text.index(END, start) + len(END)]


class MsvcBlockTests(unittest.TestCase):
    def test_runtime_starts_with_the_msvc_block_and_keeps_the_gnu_text(self):
        text = RUNTIME.read_text()
        self.assertEqual(text.count(START), 1)
        self.assertLess(text.index(START), text.index("typedef __INT64_TYPE__ uni_i64;"))
        rest = text.replace(msvc_block(), "")
        # One more place: the macros that use asm or a statement expression, redefined after them.
        self.assertEqual(rest.count("UNI_MSVC"), 1)
        self.assertNotIn("_MSC_VER", rest)
        self.assertIn('\n#define UNI_FAILURE_PATH() __asm__ volatile("")\n', rest)
        self.assertIn("\ntypedef __INT64_TYPE__ uni_i64;\ntypedef __UINT64_TYPE__ uni_u64;\n", rest)

    def test_every_runtime_attribute_has_an_msvc_mapping(self):
        import re
        block, names = msvc_block(), set()
        for header in RUNTIME.parent.glob("*.h"):
            if header.name == "c_wasi_stack_report.h": continue  # Wasm assembly, in debug --wasi modules alone
            for line in header.read_text().splitlines():
                # Wasm imports and exports never reach MSVC.
                if "import_module" in line or "export_name" in line: continue
                for group in re.findall(r"__attribute__\(\((.*?)\)\)(?!\))", line):
                    names.update(re.findall(r"(?:^|,\s*)([a-z_]+)", group))
        self.assertTrue(names)
        self.assertEqual({name for name in names if f"#define UNI_MSVC_ATTRIBUTE_{name}" not in block}, set())

    @unittest.skipIf(shutil.which("gcc") is None, "needs gcc")
    def test_msvc_fallbacks_agree_with_the_gcc_builtins(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp_path = Path(folder)
            (tmp_path / "intrin.h").write_text(INTRIN)
            source = tmp_path / "check.c"
            source.write_text(PROGRAM_HEAD + msvc_block() + PROGRAM_TAIL)
            binary = tmp_path / ("check.exe" if sys.platform == "win32" else "check")
            subprocess.run(["gcc", "-std=c11", "-O1", "-w", "-D_MSC_VER=1940",
                            f"-I{tmp_path}", str(source), "-o", str(binary), "-lm"], check=True)
            self.assertEqual(subprocess.run([str(binary)], capture_output=True, text=True, check=True).stdout, "ok\n")

    @unittest.skipIf(shutil.which("gcc") is None, "needs gcc")
    def test_emitted_c_runs_the_same_through_the_msvc_block(self):
        """GCC as MSVC: no __linux__, the block on, and the intrinsics from the stand-in header."""
        root = RUNTIME.parents[2]
        for example in ("arena-buffers", "buffers", "borrowed-lookup"):
            with self.subTest(example=example), tempfile.TemporaryDirectory() as folder:
                tmp_path = Path(folder)
                out = tmp_path / "out"
                subprocess.run([sys.executable, str(root / "crank.py"), "build", "--emit", "c", str(root / f"examples/{example}.crk"),
                                "-o", str(out)], check=True, capture_output=True)
                (tmp_path / "intrin.h").write_text(INTRIN)
                outputs = []
                # Parse host libc declarations before the stand-in MSVC block
                # remaps GNU attributes in the emitted code.
                msvc = ["-D_MSC_VER=1940", "-D_GNU_SOURCE", "-U__linux__", f"-I{tmp_path}",
                        "-include", "time.h", "-include", "errno.h", "-include", "unistd.h"]
                for name, flags in (("gnu", []), ("msvc", msvc)):
                    binary = tmp_path / (name + ".exe" if sys.platform == "win32" else name)
                    subprocess.run(["gcc", "-std=c11", "-O1", "-w", *flags, str(out / "module.c"), "-o", str(binary), "-lm"], check=True)
                    outputs.append(subprocess.run([str(binary)], capture_output=True, text=True, check=True).stdout)
                self.assertTrue(outputs[0])
                self.assertEqual(outputs[0], outputs[1])


if __name__ == "__main__":
    unittest.main()
