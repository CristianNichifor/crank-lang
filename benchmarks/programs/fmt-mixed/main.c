/* fmt-mixed twin of main.uni; the round count arrives on stdin. The
   kernels are hand-written: two digits per step, byte copies, right-aligned
   padding, with the same room checks as core/format.uni. */
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef struct { uint8_t *out; size_t len, used; } Writer;

static uint64_t fold(const uint8_t *s, size_t used, uint64_t sum) {
    for (size_t i = 0; i < used; ++i) sum += (uint64_t)s[i] * (i % 7 + 1);
    return sum;
}

static size_t decimal_length(uint64_t v) {
    size_t count = 1;
    uint64_t bound = 10;
    while (v >= bound) { if (++count == 20) break; bound *= 10; }
    return count;
}

static void digits(uint8_t *out, uint64_t v, size_t end) {
    while (v >= 100) {
        uint64_t pair = v % 100; v /= 100;
        out[end - 1] = (uint8_t)('0' + pair % 10);
        out[end - 2] = (uint8_t)('0' + pair / 10);
        end -= 2;
    }
    if (v >= 10) { out[end - 1] = (uint8_t)('0' + v % 10); out[end - 2] = (uint8_t)('0' + v / 10); }
    else out[end - 1] = (uint8_t)('0' + v);
}

static int write_u64(Writer *w, uint64_t v) {
    size_t count = decimal_length(v);
    if (count > w->len - w->used) return 1;
    digits(w->out, v, w->used + count);
    w->used += count;
    return 0;
}

static int write_i64(Writer *w, int64_t v) {
    if (v >= 0) return write_u64(w, (uint64_t)v);
    uint64_t magnitude = (uint64_t)(-(v + 1)) + 1;
    size_t count = decimal_length(magnitude) + 1;
    if (count > w->len - w->used) return 1;
    w->out[w->used] = '-';
    digits(w->out, magnitude, w->used + count);
    w->used += count;
    return 0;
}

static int write_bytes(Writer *w, const uint8_t *data, size_t len) {
    if (len > w->len - w->used) return 1;
    for (size_t i = 0; i < len; ++i) w->out[w->used + i] = data[i];
    w->used += len;
    return 0;
}

static int write_byte(Writer *w, uint8_t b) {
    if (w->used >= w->len) return 1;
    w->out[w->used++] = b;
    return 0;
}

static int write_bool(Writer *w, int v) {
    return v ? write_bytes(w, (const uint8_t *)"true", 4) : write_bytes(w, (const uint8_t *)"false", 5);
}

static int write_u64_padded(Writer *w, uint64_t v, size_t width, uint8_t fill) {
    size_t count = decimal_length(v), total = width > count ? width : count;
    if (total > w->len - w->used) return 1;
    size_t digits_at = w->used + total - count;
    for (size_t i = w->used; i < digits_at; ++i) w->out[i] = fill;
    digits(w->out, v, w->used + total);
    w->used += total;
    return 0;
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

int main(void) {
    long long count = read_rounds();
    if (count < 0) { fputs("error\n", stdout); return 1; }
    static uint8_t scratch[4096];
    static const uint8_t name[5] = {'i', 't', 'e', 'm', 's'};
    Writer w = {scratch, sizeof scratch, 0};
    uint64_t checksum = 0, state = 88172645463325252u;
    for (size_t round = 0; round < (size_t)count; ++round) {
        state ^= (state & 2251799813685247u) << 13;
        state ^= state >> 7;
        state ^= (state & 140737488355327u) << 17;
        if (w.len - w.used < 80) { checksum = fold(w.out, w.used, checksum); w.used = 0; }
        uint64_t value = state >> (round % 64);
        int failed = write_u64(&w, value) | write_byte(&w, ' ')
            | write_i64(&w, (int64_t)(state >> 1) - 4611686018427387904LL) | write_byte(&w, ' ')
            | write_bool(&w, (state & 1) == 1) | write_byte(&w, ' ')
            | write_bytes(&w, name, sizeof name) | write_byte(&w, ' ')
            | write_u64_padded(&w, value % 100000, 8, ' ') | write_byte(&w, '\n');
        if (failed) { fputs("error\n", stdout); return 1; }
    }
    printf("%llu\n", (unsigned long long)fold(w.out, w.used, checksum));
    return 0;
}
