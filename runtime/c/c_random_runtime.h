/* The core:random wrapper lends a bounded, writable slice. Every provider
   must complete the chunk or report a failure; no substitute source. */
#if defined(__wasm__)
__attribute__((import_module("env"), import_name("random_fill")))
extern int uni_host_random_fill(uni_u8 *, uni_u32);
static int uni_random_provider(uni_u8 *data, uni_u32 count) {
    return uni_host_random_fill(data, count);
}
#elif defined(_WIN32)
/* Match bcrypt.h without windows.h, which conflicts with the runtime's
   Win32 clock and thread declarations. BCRYPT_ALG_HANDLE is a PVOID. */
__declspec(dllimport) long __stdcall BCryptGenRandom(void *, unsigned char *, unsigned long, unsigned long);
#define UNI_RANDOM_SYSTEM_PREFERRED 2UL
/* External MSVC-compatible builds inherit the dependency in the object. */
#ifdef _MSC_VER
#pragma comment(lib, "bcrypt.lib")
#endif
static int uni_random_provider(uni_u8 *data, uni_u32 count) {
    long status = BCryptGenRandom(0, data, (unsigned long)count, UNI_RANDOM_SYSTEM_PREFERRED);
    if (status == 0) return 0;
    if (status == (long)0xc0000022UL || status == (long)0xc0000061UL) return -5; /* access denied, privilege not held */
    if (status == (long)0xc0000002UL || status == (long)0xc00000bbUL) return -2; /* not implemented, not supported */
    return -1;
}
#elif defined(__linux__) || defined(__APPLE__)
#include <sys/random.h>
#include <errno.h>
static int uni_random_failure(int cause) {
    if (cause == EACCES || cause == EPERM) return -5;
    if (cause == ENOSYS || cause == ENOTSUP) return -2;
    return -1;
}
static int uni_random_provider(uni_u8 *data, uni_u32 count) {
    while (count) {
#if defined(__linux__)
        ssize_t filled = getrandom(data, count, 0);
        if (filled < 0) {
            if (errno == EINTR) continue;
            return uni_random_failure(errno);
        }
        if (!filled || filled > count) return -1;
#else
        uni_u32 filled = count < 256 ? count : 256;
        if (getentropy(data, filled)) {
            if (errno == EINTR) continue;
            return uni_random_failure(errno);
        }
#endif
        data += filled;
        count -= (uni_u32)filled;
    }
    return 0;
}
#else
static int uni_random_provider(uni_u8 *data, uni_u32 count) {
    (void)data; (void)count;
    return -2;
}
#endif
static __attribute__((unused)) int uni_random_fill(uni_u8 *data, uni_u64 count) {
    if (!count) return 0;
    if (count > 65536) return -1;
    int status = uni_random_provider(data, (uni_u32)count);
    return status == 0 || status == -2 || status == -5 ? status : -1;
}
