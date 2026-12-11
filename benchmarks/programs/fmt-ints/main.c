/* fmt-ints twin of main.crk; the round count arrives on stdin. Argument: "hand" (two digits per step, the
   same kernel as core/format_digits.crk) or "snprintf" (snprintf "%llu"). */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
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

/* Decimal digits with optional trailing LF; at most 100,000,000 rounds. */
static long long read_rounds(void) {
    char data[16];
    size_t size = fread(data, 1, sizeof data, stdin);
    if (ferror(stdin)) return -1;
    if (size > 0 && data[size - 1] == '\n') size -= 1;
    if (size == 0 || size > 9) return -1;
    long long n = 0;
    for (size_t i = 0; i < size; ++i) {
        if (data[i] < '0' || data[i] > '9') return -1;
        n = n * 10 + (data[i] - '0');
    }
    return n > 100000000 ? -1 : n;
}

int main(int argc, char **argv) {
    long long count = read_rounds();
    if (count < 0) { fputs("error\n", stdout); return 1; }
    int use_snprintf = argc > 1 && strcmp(argv[1], "snprintf") == 0;
    static uint8_t scratch[4096];
    size_t used = 0;
    uint64_t checksum = 0, state = 88172645463325252u;
    for (size_t round = 0; round < (size_t)count; ++round) {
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
