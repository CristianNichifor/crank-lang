/* Benchmark-only scalar adapter. No owner/pointer language ABI is exposed. */
#define _POSIX_C_SOURCE 200809L
#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#else
#include <dlfcn.h>
#endif
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

_Static_assert(sizeof(unsigned long long) == 8, "generated uni_u64 ABI requires 64 bits");

static uint64_t number(const char *text) {
    char *end;
    errno = 0;
    if (!*text || *text == '-') abort();
    uint64_t value = strtoull(text, &end, 10);
    if (errno || *end) abort();
    return value;
}

int main(int argc, char **argv) {
    if (argc != 8) return 64;
#ifdef _WIN32
    HMODULE library = LoadLibraryA(argv[1]);
    if (!library) { fprintf(stderr, "LoadLibrary failed: %lu", GetLastError()); return 65; }
    unsigned long long (*invoke)(unsigned long long) =
        (unsigned long long (*)(unsigned long long))GetProcAddress(library, argv[2]);
    if (!invoke) { fprintf(stderr, "Missing export: %s", argv[2]); return 65; }
#else
    void *library = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!library) { fputs(dlerror(), stderr); return 65; }
    unsigned long long (*invoke)(unsigned long long) =
        (unsigned long long (*)(unsigned long long))dlsym(library, argv[2]);
    if (!invoke) { fputs(dlerror(), stderr); return 65; }
#endif
    uint64_t rounds = number(argv[3]), warmups = number(argv[4]);
    uint64_t calls = number(argv[5]), timed = number(argv[6]), expected = number(argv[7]);
    if (!calls || timed > 1 || warmups > UINT64_MAX - calls) return 64;
#ifdef _WIN32
    LARGE_INTEGER frequency;
    if (timed && !QueryPerformanceFrequency(&frequency)) return 66;
#endif
    for (uint64_t i = 0; i < warmups + calls; ++i) {
        int measured = timed && i >= warmups;
#ifdef _WIN32
        LARGE_INTEGER start, finish;
        if (measured && !QueryPerformanceCounter(&start)) return 66;
        uint64_t result = invoke(rounds);
        if (measured && !QueryPerformanceCounter(&finish)) return 66;
        uint64_t ns = measured ? (uint64_t)((finish.QuadPart-start.QuadPart)*1e9/frequency.QuadPart) : 0;
#else
        struct timespec start, finish;
        if (measured && clock_gettime(CLOCK_MONOTONIC, &start)) return 66;
        uint64_t result = invoke(rounds);
        if (measured && clock_gettime(CLOCK_MONOTONIC, &finish)) return 66;
        uint64_t ns = measured ? (uint64_t)((finish.tv_sec-start.tv_sec)*1000000000LL
                                          + finish.tv_nsec-start.tv_nsec) : 0;
#endif
        /* Result checking and flushing of already-buffered guest output are
           outside the interval. Marker write/format costs inside invoke remain. */
        if (result != expected || fflush(stdout)) return 67;
        printf("BORROW_RECORD {\"call\":%llu,\"warmup\":%s,\"timed\":%s,"
               "\"value\":\"%llu\",\"call_ns\":%llu}\n",
               (unsigned long long)i, i < warmups ? "true" : "false",
               measured ? "true" : "false", (unsigned long long)result,
               (unsigned long long)ns);
        if (fflush(stdout)) return 67;
    }
#ifdef _WIN32
    if (!FreeLibrary(library)) return 68;
#else
    if (dlclose(library)) return 68;
#endif
    return 0;
}
