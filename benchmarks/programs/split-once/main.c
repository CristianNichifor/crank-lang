/* Split LF-separated lines at the first '=' and fold the two byte ranges. */
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

static uint64_t checksum(const uint8_t *data, size_t length) {
    uint64_t total = 0;
    for (size_t i = 0; i < length; ++i) total += data[i];
    return total;
}

int main(void) {
#ifdef _WIN32
    (void)_setmode(_fileno(stdin), _O_BINARY);
    (void)_setmode(_fileno(stdout), _O_BINARY);
#endif
    size_t size = 0, capacity = 65536;
    uint8_t *data = malloc(capacity);
    if (!data) return 1;
    for (;;) {
        size += fread(data + size, 1, capacity - size, stdin);
        if (ferror(stdin)) { free(data); return 1; }
        if (feof(stdin)) break;
        if (size == capacity) {
            if (capacity > SIZE_MAX / 2) { free(data); return 1; }
            capacity *= 2;
            uint8_t *next = realloc(data, capacity);
            if (!next) { free(data); return 1; }
            data = next;
        }
    }

    uint64_t matched = 0, missing = 0, left_bytes = 0, right_bytes = 0;
    uint64_t left_sum = 0, right_sum = 0;
    size_t start = 0;
    for (;;) {
        const uint8_t *line = data + start;
        const uint8_t *lf = memchr(line, '\n', size - start);
        size_t length = lf ? (size_t)(lf - line) : size - start;
        const uint8_t *separator = memchr(line, '=', length);
        if (separator) {
            size_t left = (size_t)(separator - line), right = length - left - 1;
            ++matched;
            left_bytes += left;
            right_bytes += right;
            left_sum += checksum(line, left);
            right_sum += checksum(separator + 1, right);
        } else {
            ++missing;
        }
        if (!lf) break;
        start = (size_t)(lf - data) + 1;
    }
    printf("%" PRIu64 " %" PRIu64 " %" PRIu64 " %" PRIu64 " %" PRIu64 " %" PRIu64 "\n",
           matched, missing, left_bytes, right_bytes, left_sum, right_sum);
    free(data);
    return 0;
}
