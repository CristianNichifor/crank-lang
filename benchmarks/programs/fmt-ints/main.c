/* fmt-ints twin of main.uni. Argument: "hand" (two digits per step, the
   same kernel as core/format_digits.uni) or "snprintf" (snprintf "%llu"). */
#include <stdint.h>
#include <stdio.h>
#include <string.h>

static uint64_t fold(const uint8_t *s, size_t used, uint64_t sum) {
    for (size_t i = 0; i < used; ++i) sum += (uint64_t)s[i] * (i % 7 + 1);
    return sum;
}

static size_t hand(uint8_t *out, uint64_t v) {
    size_t count = 1;
    uint64_t bound = 10;
    while (v >= bound) { if (++count == 20) break; bound *= 10; }
    size_t end = count;
    while (v >= 100) {
        uint64_t pair = v % 100; v /= 100;
        out[end - 1] = (uint8_t)('0' + pair % 10);
        out[end - 2] = (uint8_t)('0' + pair / 10);
        end -= 2;
    }
    if (v >= 10) { out[end - 1] = (uint8_t)('0' + v % 10); out[end - 2] = (uint8_t)('0' + v / 10); }
    else out[end - 1] = (uint8_t)('0' + v);
    return count;
}

int main(int argc, char **argv) {
    int use_snprintf = argc > 1 && strcmp(argv[1], "snprintf") == 0;
    static uint8_t scratch[4096];
    size_t used = 0;
    uint64_t checksum = 0, state = 88172645463325252u;
    for (size_t round = 0; round < 1000000; ++round) {
        state ^= (state & 2251799813685247u) << 13;
        state ^= state >> 7;
        state ^= (state & 140737488355327u) << 17;
        if (sizeof scratch - used < 21) { checksum = fold(scratch, used, checksum); used = 0; }
        uint64_t v = state >> (round % 64);
        if (use_snprintf) used += (size_t)snprintf((char *)scratch + used, sizeof scratch - used, "%llu", (unsigned long long)v);
        else used += hand(scratch + used, v);
        scratch[used++] = '\n';
    }
    printf("%llu\n", (unsigned long long)fold(scratch, used, checksum));
    return 0;
}
