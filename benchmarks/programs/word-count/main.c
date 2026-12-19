#include <stdint.h>
#include <stdio.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif
#include <stdlib.h>
#include <string.h>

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


/* Open addressing. A slot holds its key's place in the input, which is at most
   64 MiB; no key is empty, so len 0 marks a free slot. */
struct slot { uint32_t start, len; uint32_t count; };
struct table { const uint8_t *data; struct slot *slots; size_t mask, used; };

static uint64_t mix(uint64_t h, uint64_t word) {
    uint64_t x = (h ^ word) * 11400714819323198485u;
    return x ^ (x >> 32);
}
/* The hash of Unified's core:map, so both tables hash eight bytes at a time. */
static uint64_t hash(const uint8_t *key, size_t len) {
    uint64_t h = 2611923443488327891u ^ len, word = 0;
    if (len >= 8) {
        for (size_t i = 0; i < len - 8; i += 8) { uint64_t w; memcpy(&w, key + i, 8); h = mix(h, w); }
        memcpy(&word, key + len - 8, 8);
    } else if (len >= 4) {
        uint32_t a, b; memcpy(&a, key, 4); memcpy(&b, key + len - 4, 4); word = (uint64_t)b << 32 | a;
    } else if (len) word = (uint64_t)key[0] << 16 | (uint64_t)key[len / 2] << 8 | key[len - 1];
    return mix(mix(h, word), 0);
}

static int grow(struct table *t) {
    size_t capacity = t->slots ? (t->mask + 1) * 2 : 1024;
    struct slot *slots = calloc(capacity, sizeof *slots);
    if (!slots) return -1;
    for (size_t i = 0; t->slots && i <= t->mask; ++i) {
        if (!t->slots[i].len) continue;
        size_t at = hash(t->data + t->slots[i].start, t->slots[i].len) & (capacity - 1);
        while (slots[at].len) at = (at + 1) & (capacity - 1);
        slots[at] = t->slots[i];
    }
    free(t->slots);
    t->slots = slots;
    t->mask = capacity - 1;
    return 0;
}

/* Returns the incremented count, or 0 on allocation failure. */
static uint32_t bump(struct table *t, const uint8_t *key, size_t len) {
    if ((t->used + 1) * 2 > t->mask + 1 && grow(t)) return 0;
    size_t at = hash(key, len) & t->mask;
    while (t->slots[at].len) {
        struct slot *s = &t->slots[at];
        if (s->len == len && memcmp(t->data + s->start, key, len) == 0) return ++s->count;
        at = (at + 1) & t->mask;
    }
    t->slots[at] = (struct slot){(uint32_t)(key - t->data), (uint32_t)len, 1};
    ++t->used;
    return 1;
}

static int space(uint8_t byte) { return byte == ' ' || byte == '\n' || byte == '\t' || byte == '\r'; }

int main(void) {
#ifdef _WIN32
    if (_setmode(_fileno(stdin), _O_BINARY) < 0 || _setmode(_fileno(stdout), _O_BINARY) < 0) return 1;
#endif
    uint8_t *data = NULL;
    size_t size = 0;
    struct table t = {0};
    uint64_t words = 0, squares = 0;
    uint32_t most = 0;
    int failed = read_input(&data, &size) || grow(&t);
    t.data = data;
    for (size_t pos = 0; !failed && pos < size;) {
        while (pos < size && space(data[pos])) ++pos;
        size_t start = pos;
        while (pos < size && !space(data[pos])) {
            if (data[pos] < 33 || data[pos] > 126) failed = 1;
            ++pos;
        }
        if (failed || pos == start) continue;
        uint32_t count = bump(&t, data + start, pos - start);
        if (!count) failed = 1;
        ++words;
        squares += 2 * (uint64_t)count - 1;
        if (count > most) most = count;
    }
    if (failed) {
        free(t.slots);
        free(data);
        puts("error");
        return 1;
    }
    printf("words %llu distinct %zu max %u squares %llu\n", (unsigned long long)words, t.used,
           most, (unsigned long long)squares);
    free(t.slots);
    free(data);
    return 0;
}
