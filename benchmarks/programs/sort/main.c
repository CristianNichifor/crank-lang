#include <stdint.h>
#include <stdio.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif
#include <stdlib.h>

#define INPUT_LIMIT (64u * 1024u * 1024u)

static int read_input(uint8_t **data, size_t *size) {
    size_t capacity = 0;
    for (;;) {
        if (*size == capacity) {
            if (capacity == INPUT_LIMIT) return fgetc(stdin) == EOF && !ferror(stdin) ? 0 : -1;
            capacity = capacity ? capacity * 2 : 4096;
            uint8_t *next = realloc(*data, capacity);
            if (!next) return -1;
            *data = next;
        }
        *size += fread(*data + *size, 1, capacity - *size, stdin);
        if (ferror(stdin)) return -1;
        if (feof(stdin)) return 0;
    }
}

/* Pieces between LF bytes; a final LF ends the last piece instead of opening one. */
static size_t piece_count(const uint8_t *data, size_t size) {
    size_t count = 0;
    for (size_t i = 0; i < size; ++i) count += data[i] == '\n';
    if (size && data[size - 1] != '\n') ++count;
    return count;
}

/* Each piece is 1..10 ASCII digits whose value fits in u32. */
static int parse(const uint8_t *data, size_t size, uint32_t *values) {
    size_t at = 0;
    for (size_t pos = 0; pos < size; ++pos) {
        size_t start = pos;
        uint64_t n = 0;
        for (; pos < size && data[pos] != '\n'; ++pos) {
            if (data[pos] < '0' || data[pos] > '9' || pos - start == 10) return -1;
            n = n * 10 + (data[pos] - '0');
        }
        if (pos == start || n > UINT32_MAX) return -1;
        values[at++] = (uint32_t)n;
    }
    return 0;
}

static void radix_pass(const uint32_t *source, uint32_t *target, size_t n, unsigned shift) {
    size_t counts[256] = {0};
    for (size_t i = 0; i < n; ++i) ++counts[(source[i] >> shift) & 255];
    size_t total = 0;
    for (size_t d = 0; d < 256; ++d) {
        size_t count = counts[d];
        counts[d] = total;
        total += count;
    }
    for (size_t i = 0; i < n; ++i) target[counts[(source[i] >> shift) & 255]++] = source[i];
}

int main(void) {
#ifdef _WIN32
    if (_setmode(_fileno(stdin), _O_BINARY) < 0 || _setmode(_fileno(stdout), _O_BINARY) < 0) return 1;
#endif
    uint8_t *data = NULL;
    size_t size = 0;
    uint32_t *values = NULL, *scratch = NULL;
    int failed = read_input(&data, &size);
    size_t n = failed ? 0 : piece_count(data, size);
    if (!failed) {
        values = malloc((n ? n : 1) * sizeof *values);
        scratch = malloc((n ? n : 1) * sizeof *scratch);
        failed = !values || !scratch || parse(data, size, values);
    }
    if (failed) {
        free(values);
        free(scratch);
        free(data);
        puts("error");
        return 1;
    }
    radix_pass(values, scratch, n, 0);
    radix_pass(scratch, values, n, 8);
    radix_pass(values, scratch, n, 16);
    radix_pass(scratch, values, n, 24);
    uint64_t distinct = 0, digest = 0;
    for (size_t i = 0; i < n; ++i) {
        if (i == 0 || values[i] != values[i - 1]) {
            ++distinct;
            digest = (digest * 31 + values[i]) % 1000000007u;
        }
    }
    printf("count %zu distinct %llu min %u max %u digest %llu\n", n, (unsigned long long)distinct,
           n ? values[0] : 0, n ? values[n - 1] : 0, (unsigned long long)digest);
    free(values);
    free(scratch);
    free(data);
    return 0;
}
