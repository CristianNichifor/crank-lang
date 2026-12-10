// C port of main.uni: the error is an integer code, 0 for success.
#include <stdint.h>
#include <stdio.h>

enum { BAD_DIGIT = 1, EMPTY = 2 };

static int digit(uint32_t c, uint32_t *out) {
    if (c < 48 || c > 57) return BAD_DIGIT;
    *out = c - 48;
    return 0;
}

static int number(uint32_t seed, uint32_t index, uint32_t *out) {
    if (seed == 0) return EMPTY;
    uint32_t rest = seed, value = 0;
    for (uint32_t k = 0; k < 5; k++) {
        uint32_t c = 48 + rest % 10, d;
        if (index % 8 == 7 && k == 3) c = 58;
        int error = digit(c, &d);
        if (error) return error;
        value = value * 10 + d;
        rest /= 10;
    }
    *out = value;
    return 0;
}

int main(void) {
    uint32_t seed = 1, total = 0, failures = 0;
    for (uint32_t i = 0; i < 20000; i++) {
        seed = (seed * 75 + 74) % 65537;
        uint32_t n;
        if (number(seed, i, &n)) n = 100000;
        if (n == 100000) failures++;
        else total = (total + n) % 1000003;
    }
    printf("%u\n%u\n", total, failures);
    return 0;
}
