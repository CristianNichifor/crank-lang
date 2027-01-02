// A separate translation unit keeps Clang from folding repeated calls.
// stdin contains one seed followed by a fixed vector of native words.
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include "module.h"

#ifdef SIGNED_WORD
typedef int64_t word;
#define PRINT_WORD PRId64
#else
typedef uint64_t word;
#define PRINT_WORD PRIu64
#endif

static uint64_t now(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) exit(2);
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}

int main(int argc, char **argv) {
    if (argc != 3) return 2;
    size_t n = strtoul(argv[1], NULL, 10), rounds = strtoul(argv[2], NULL, 10);
    if (n > 1048576 || !rounds) return 2;
    word seed, *data = calloc(n ? n : 1, sizeof(word));
    if (!data || fread(&seed, sizeof(word), 1, stdin) != 1 ||
        fread(data, sizeof(word), n, stdin) != n || fgetc(stdin) != EOF) return 2;
    word expected = reduce_words(data, n, seed);
    uint64_t start = now();
    for (size_t i = 0; i < rounds; ++i)
        if (reduce_words(data, n, seed) != expected) return 3;
    uint64_t elapsed = now() - start;
    printf("%" PRINT_WORD " %" PRIu64 "\n", expected, elapsed);
    free(data);
    return 0;
}
