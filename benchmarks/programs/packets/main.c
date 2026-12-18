#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

#define INPUT_LIMIT (64u * 1024u * 1024u)

struct report {
    size_t frames;
    size_t payload_bytes;
    size_t by_tag[3];
    uint32_t digest;
};

static const char *read_input(uint8_t **data, size_t *size) {
    size_t capacity = 0;
    for (;;) {
        if (*size == capacity) {
            if (capacity == INPUT_LIMIT) {
                if (fgetc(stdin) != EOF) return "allocation failed";
                return ferror(stdin) ? "input read failed" : NULL;
            }
            capacity = capacity ? capacity * 2 : 4096;
            uint8_t *next = realloc(*data, capacity);
            if (!next) return "allocation failed";
            *data = next;
        }
        size_t count = fread(*data + *size, 1, capacity - *size, stdin);
        if (ferror(stdin)) return "input read failed";
        *size += count;
        if (feof(stdin)) return NULL;
    }
}

static const char *summarize(const uint8_t *data, size_t size, struct report *r) {
    r->digest = 1;
    for (size_t offset = 0; offset < size;) {
        size_t remaining = size - offset;
        if (remaining < 3) return "truncated frame";
        unsigned tag = data[offset];
        if (tag < 1 || tag > 3) return "invalid tag";
        size_t length = data[offset + 1] + 256u * data[offset + 2];
        if (remaining < length + 4) return "truncated frame";

        size_t trailer = offset + 3 + length;
        uint32_t sum = 0;
        for (size_t i = offset; i < trailer; ++i) {
            sum += data[i];
            r->digest = (r->digest * 257u + data[i]) % 65521u;
        }
        if (sum % 256u != data[trailer]) return "checksum mismatch";
        r->digest = (r->digest * 257u + data[trailer]) % 65521u;
        ++r->frames;
        r->payload_bytes += length;
        ++r->by_tag[tag - 1];
        offset = trailer + 1;
    }
    return NULL;
}

int main(void) {
#ifdef _WIN32
    (void)_setmode(_fileno(stdin), _O_BINARY);
    (void)_setmode(_fileno(stdout), _O_BINARY);
#endif
    uint8_t *data = NULL;
    size_t size = 0;
    struct report r = {0};
    const char *error = read_input(&data, &size);
    if (!error) error = summarize(data, size, &r);
    free(data);
    if (error) {
        puts(error);
        return 1;
    }
    printf("frames %zu bytes %zu tags %zu %zu %zu digest %" PRIu32 "\n",
           r.frames, r.payload_bytes, r.by_tag[0], r.by_tag[1], r.by_tag[2], r.digest);
    return 0;
}
