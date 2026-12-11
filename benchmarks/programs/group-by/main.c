#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define INPUT_LIMIT (64u * 1024u * 1024u)
#define KEY_LIMIT 16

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
struct slot { const uint8_t *key; size_t len; uint64_t count, sum; };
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

/* Returns the key's slot, inserted with zero count and sum when absent, or
   NULL on allocation failure. */
static struct slot *find(struct table *t, const uint8_t *key, size_t len) {
    if ((t->used + 1) * 2 > t->mask + 1 && grow(t)) return NULL;
    size_t at = hash(key, len) & t->mask;
    while (t->slots[at].key) {
        struct slot *s = &t->slots[at];
        if (s->len == len && memcmp(s->key, key, len) == 0) return s;
        at = (at + 1) & t->mask;
    }
    t->slots[at] = (struct slot){key, len, 0, 0};
    ++t->used;
    return &t->slots[at];
}

static int key_byte(uint8_t byte) {
    return (byte >= 'a' && byte <= 'z') || (byte >= '0' && byte <= '9') || byte == '_';
}

int main(void) {
    uint8_t *data = NULL;
    size_t size = 0;
    struct table t = {0};
    uint64_t rows = 0, total = 0, top = 0, squares = 0;
    int failed = read_input(&data, &size) || grow(&t);
    for (size_t pos = 0; !failed && pos < size;) {
        size_t start = pos;
        while (pos < size && pos - start <= KEY_LIMIT && key_byte(data[pos])) ++pos;
        size_t len = pos - start;
        if (len == 0 || len > KEY_LIMIT || pos == size || data[pos] != ',') { failed = 1; break; }
        ++pos;
        size_t digits = 0;
        uint64_t value = 0;
        while (pos < size && data[pos] != '\n') {
            if (data[pos] < '0' || data[pos] > '9' || ++digits > 10) { failed = 1; break; }
            value = value * 10 + (data[pos] - '0');
            ++pos;
        }
        if (failed || digits == 0 || value > UINT32_MAX) { failed = 1; break; }
        if (pos < size) ++pos;
        struct slot *s = find(&t, data + start, len);
        if (!s) { failed = 1; break; }
        s->count += 1;
        s->sum += value;
        ++rows;
        total += value;
        squares += 2 * s->count - 1;
        if (s->sum > top) top = s->sum;
    }
    if (failed) {
        free(t.slots);
        free(data);
        puts("error");
        return 1;
    }
    printf("rows %llu groups %zu total %llu top %llu squares %llu\n", (unsigned long long)rows, t.used,
           (unsigned long long)total, (unsigned long long)top, (unsigned long long)squares);
    free(t.slots);
    free(data);
    return 0;
}
