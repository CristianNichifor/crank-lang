#include <stdint.h>
#include <stdio.h>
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


/* Open addressing, FNV-1a, keys point into the input buffer. */
struct slot { const uint8_t *key; size_t len; uint32_t count; };
struct table { struct slot *slots; size_t mask, used; };

static uint64_t hash(const uint8_t *key, size_t len) {
    uint64_t h = 1469598103934665603u;
    for (size_t i = 0; i < len; ++i) h = (h ^ key[i]) * 1099511628211u;
    return h;
}

static int grow(struct table *t) {
    size_t capacity = t->slots ? (t->mask + 1) * 2 : 1024;
    struct slot *slots = calloc(capacity, sizeof *slots);
    if (!slots) return -1;
    for (size_t i = 0; t->slots && i <= t->mask; ++i) {
        if (!t->slots[i].key) continue;
        size_t at = hash(t->slots[i].key, t->slots[i].len) & (capacity - 1);
        while (slots[at].key) at = (at + 1) & (capacity - 1);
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
    while (t->slots[at].key) {
        struct slot *s = &t->slots[at];
        if (s->len == len && memcmp(s->key, key, len) == 0) return ++s->count;
        at = (at + 1) & t->mask;
    }
    t->slots[at] = (struct slot){key, len, 1};
    ++t->used;
    return 1;
}

static int space(uint8_t byte) { return byte == ' ' || byte == '\n' || byte == '\t' || byte == '\r'; }

int main(void) {
    uint8_t *data = NULL;
    size_t size = 0;
    struct table t = {0};
    uint64_t words = 0, squares = 0;
    uint32_t most = 0;
    int failed = read_input(&data, &size) || grow(&t);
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
