#include <stdbool.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define BYTE_LIMIT (64u * 1024u * 1024u)

struct bytes { uint8_t *data; size_t len, capacity; };
struct entry { struct bytes section, key, value; };
struct entries { struct entry *data; size_t len, capacity; };
struct span { size_t start, end; };
#define MAX_BUCKETS ((size_t)1 << 20)
#define INITIAL_BUCKETS ((size_t)8)
#define HASH_MODULUS 1000000007u
struct slot { struct bytes composite; size_t index; };
struct bucket { struct slot *data; size_t len, capacity; };
struct hindex { struct bucket *buckets; size_t len, capacity, active, count; };
struct diagnostic { const char *kind; struct span span; };
struct report { size_t count; uint64_t section, key, value; uint32_t digest; };

/* One parser-local bump region. Input and stdio remain host allocations. */
struct arena { uint8_t *data; size_t used, live; };
static struct arena parser_arena;

static void *arena_alloc(size_t bytes) {
    if (bytes > BYTE_LIMIT || bytes > SIZE_MAX - 15) return NULL;
    size_t rounded = (bytes + 15) & ~(size_t)15;
    if (parser_arena.used > BYTE_LIMIT - 16 || rounded > BYTE_LIMIT - parser_arena.used - 16) return NULL;
    uint8_t *header = parser_arena.data + parser_arena.used;
    ((uint64_t *)header)[0] = 1;
    ((uint64_t *)header)[1] = bytes;
    parser_arena.used += 16 + rounded;
    ++parser_arena.live;
    return header + 16;
}

static void *arena_calloc(size_t count, size_t width) {
    if (width && count > SIZE_MAX / width) return NULL;
    size_t bytes = count * width;
    void *result = arena_alloc(bytes);
    if (result && bytes) memset(result, 0, bytes);
    return result;
}

static void arena_release(void *value) {
    if (!value) return;
    uint64_t *header = (uint64_t *)((uint8_t *)value - 16);
    if (header[0] != 1 || parser_arena.live == 0) abort();
    header[0] = 0;
    --parser_arena.live;
}

static const char *read_input(struct bytes *input) {
    size_t capacity = 0;
    for (;;) {
        if (input->len == capacity) {
            if (capacity == BYTE_LIMIT) {
                if (fgetc(stdin) != EOF) return "allocation failed";
                return ferror(stdin) ? "input read failed" : NULL;
            }
            capacity = capacity ? capacity * 2 : 4096;
            uint8_t *fresh = realloc(input->data, capacity);
            if (!fresh) return "allocation failed";
            input->data = fresh;
        }
        size_t count = fread(input->data + input->len, 1, capacity - input->len, stdin);
        if (ferror(stdin)) return "input read failed";
        if (!count) return NULL;
        input->len += count;
    }
}

static bool continuation(uint8_t byte) {
    return byte >= 0x80 && byte <= 0xbf;
}

static bool valid_utf8(const uint8_t *data, size_t len) {
    for (size_t i = 0; i < len;) {
        uint8_t lead = data[i++];
        if (lead < 0x80) continue;
        if (lead < 0xc2 || lead > 0xf4) return false;
        size_t tail = lead < 0xe0 ? 1 : lead < 0xf0 ? 2 : 3;
        if (tail > len - i) return false;
        uint8_t second = data[i++];
        if (!continuation(second) ||
            (lead == 0xe0 && second < 0xa0) || (lead == 0xed && second > 0x9f) ||
            (lead == 0xf0 && second < 0x90) || (lead == 0xf4 && second > 0x8f)) return false;
        for (size_t n = 1; n < tail; ++n) {
            if (!continuation(data[i++])) return false;
        }
    }
    return true;
}

static size_t skip_space(const uint8_t *data, size_t i, size_t end) {
    while (i < end && (data[i] == ' ' || data[i] == '\t')) ++i;
    return i;
}

static bool name_start(uint8_t byte) {
    return (byte >= 'A' && byte <= 'Z') || (byte >= 'a' && byte <= 'z') || byte == '_';
}

static uint8_t unescape(uint8_t byte) {
    switch (byte) {
        case '"': case '\\': return byte;
        case 'n': return '\n';
        case 'r': return '\r';
        case 't': return '\t';
        default: return 0;
    }
}

enum line_kind { IGNORED, SECTION, PAIR, INVALID };
struct line {
    enum line_kind kind;
    struct span name, quoted;
    size_t decoded_len;
    struct diagnostic error;
};

static struct line syntax(size_t pos, size_t end) {
    return (struct line){.kind = INVALID, .error = {"syntax", {pos, pos + (pos < end)}}};
}

static struct line scan_line(const uint8_t *data, size_t start, size_t end) {
    size_t i = skip_space(data, start, end);
    if (i == end || data[i] == '#') return (struct line){.kind = IGNORED};
    bool header = data[i] == '[';
    if (header) i = skip_space(data, i + 1, end);
    if (i == end || !name_start(data[i])) return syntax(i, end);
    size_t name_at = i++;
    while (i < end && (name_start(data[i]) || (data[i] >= '0' && data[i] <= '9') || data[i] == '-')) ++i;
    struct span name = {name_at, i};
    i = skip_space(data, i, end);
    if (header) {
        if (i == end || data[i] != ']') return syntax(i, end);
        i = skip_space(data, i + 1, end);
        if (i != end) return syntax(i, end);
        return (struct line){.kind = SECTION, .name = name};
    }
    if (i == end || data[i] != '=') return syntax(i, end);
    i = skip_space(data, i + 1, end);
    if (i == end || data[i] != '"') return syntax(i, end);
    size_t contents = ++i, decoded_len = 0;
    while (i < end && data[i] != '"') {
        if (data[i] == '\\') {
            size_t escape_at = i++;
            if (i == end || !unescape(data[i])) {
                return (struct line){.kind = INVALID,
                    .error = {"invalid-escape", {escape_at, i + (i < end)}}};
            }
        } else if (data[i] < 32 || data[i] == 127) {
            return syntax(i, end);
        }
        ++i;
        ++decoded_len;
    }
    if (i == end) return syntax(i, end);
    size_t trailing = skip_space(data, i + 1, end);
    if (trailing != end) return syntax(trailing, end);
    return (struct line){.kind = PAIR, .name = name, .quoted = {contents, i},
                         .decoded_len = decoded_len};
}

static bool allocate_field(struct bytes *field, size_t len) {
    field->len = field->capacity = len;
    field->data = arena_alloc(len);
    return field->data != NULL;
}

static bool copy_field(struct bytes *field, const uint8_t *data, struct span span) {
    if (!allocate_field(field, span.end - span.start)) return false;
    if (field->len) memcpy(field->data, data + span.start, field->len);
    return true;
}

static bool decode_field(struct bytes *field, const uint8_t *data, struct line line) {
    if (!allocate_field(field, line.decoded_len)) return false;
    size_t j = 0;
    for (size_t i = line.quoted.start; i < line.quoted.end; ++i) {
        uint8_t byte = data[i];
        field->data[j++] = byte == '\\' ? unescape(data[++i]) : byte;
    }
    return true;
}

static void release_entry(struct entry item) {
    arena_release(item.section.data);
    arena_release(item.key.data);
    arena_release(item.value.data);
}

static bool grow_entries(struct entries *items) {
    const size_t limit = BYTE_LIMIT / sizeof(*items->data);
    size_t capacity = items->capacity;
    if (capacity == limit) return false;
    size_t needed = capacity + 1;
    size_t target = capacity >= 2 && capacity <= limit / 2 ? capacity * 2 : needed;
    struct entry *fresh = arena_alloc(target * sizeof(*fresh));
    if (!fresh && target != needed) {
        target = needed;
        fresh = arena_alloc(target * sizeof(*fresh));
    }
    if (!fresh) return false;
    if (items->len) memcpy(fresh, items->data, items->len * sizeof(*fresh));
    arena_release(items->data);
    items->data = fresh;
    items->capacity = target;
    return true;
}

static uint64_t hash_step(uint64_t h, const uint8_t *data, size_t len) {
    for (size_t i = 0; i < len; ++i) h = (h * 31u + data[i]) % HASH_MODULUS;
    return h;
}

static uint64_t hash_composite(const uint8_t *data, size_t len) { return hash_step(7, data, len); }

static bool make_composite(struct bytes *composite, const uint8_t *section, size_t section_len,
                           const uint8_t *key, size_t key_len) {
    composite->len = composite->capacity = section_len + 1 + key_len;
    composite->data = arena_alloc(composite->len);
    if (!composite->data) return false;
    if (section_len) memcpy(composite->data, section, section_len);
    composite->data[section_len] = 0;
    if (key_len) memcpy(composite->data + section_len + 1, key, key_len);
    return true;
}

static bool grow_bucket(struct bucket *chain) {
    const size_t limit = BYTE_LIMIT / sizeof(*chain->data);
    size_t capacity = chain->capacity;
    if (capacity == limit) return false;
    size_t needed = capacity + 1;
    size_t target = capacity < 4 ? 4 : capacity <= limit / 2 ? capacity * 2 : needed;
    if (target < needed) target = needed;
    struct slot *fresh = arena_alloc(target * sizeof(*fresh));
    if (!fresh && target != needed) {
        target = needed;
        fresh = arena_alloc(target * sizeof(*fresh));
    }
    if (!fresh) return false;
    if (chain->len) memcpy(fresh, chain->data, chain->len * sizeof(*fresh));
    arena_release(chain->data);
    chain->data = fresh;
    chain->capacity = target;
    return true;
}

static bool reserve_bucket(struct bucket *chain, size_t needed) {
    if (needed <= chain->capacity) return true;
    if (needed > BYTE_LIMIT / sizeof(*chain->data)) return false;
    struct slot *fresh = arena_alloc(needed * sizeof(*fresh));
    if (!fresh) return false;
    if (chain->len) memcpy(fresh, chain->data, chain->len * sizeof(*fresh));
    arena_release(chain->data);
    chain->data = fresh;
    chain->capacity = needed;
    return true;
}

/* Same three-pass staging as core.map: reserves, scratch, then infallible moves.
   Earlier successful carves remain charged if a later preparation fails. */
static void rehash(struct hindex *index) {
    size_t n = index->active, doubled = n * 2;
    if (index->len < doubled) {
        if (index->capacity < doubled) {
            struct bucket *fresh = arena_calloc(doubled, sizeof(*fresh));
            if (!fresh) return;
            if (index->len) memcpy(fresh, index->buckets, index->len * sizeof(*fresh));
            arena_release(index->buckets);
            index->buckets = fresh;
            index->capacity = doubled;
        }
        while (index->len < doubled) {
            struct slot *empty = arena_alloc(0);
            if (!empty) return;
            index->buckets[index->len++] = (struct bucket){.data=empty};
        }
    }
    size_t longest = 0;
    for (size_t i = 0; i < n; ++i) {
        size_t moving = 0;
        for (size_t j = 0; j < index->buckets[i].len; ++j) {
            struct bytes key = index->buckets[i].data[j].composite;
            if (hash_composite(key.data, key.len) % doubled >= n) ++moving;
        }
        if (!reserve_bucket(&index->buckets[i+n], moving)) return;
        if (index->buckets[i].len > longest) longest = index->buckets[i].len;
    }
    struct bucket scratch = {.data=arena_alloc(longest*sizeof(struct slot)), .capacity=longest};
    if (!scratch.data) return;
    for (size_t i = 0; i < n; ++i) {
        struct bucket *source = &index->buckets[i];
        while (source->len) scratch.data[scratch.len++] = source->data[--source->len];
        while (scratch.len) {
            struct slot entry = scratch.data[--scratch.len];
            size_t target = hash_composite(entry.composite.data, entry.composite.len) % doubled;
            struct bucket *destination = &index->buckets[target];
            if (destination->len >= destination->capacity) abort();
            destination->data[destination->len++] = entry;
        }
    }
    arena_release(scratch.data);
    index->active = doubled;
}

static void release_index(struct hindex *index) {
    for (size_t i = 0; i < index->len; ++i) {
        for (size_t j = 0; j < index->buckets[i].len; ++j) arena_release(index->buckets[i].data[j].composite.data);
        arena_release(index->buckets[i].data);
    }
    arena_release(index->buckets);
}

/* Upper bound on Pair lines, as core.config_arena's pair_candidates counts them. */
static size_t pair_candidates(struct bytes input) {
    size_t count = 0;
    bool at_line_start = true;
    for (size_t i = 0; i < input.len; ++i) {
        uint8_t byte = input.data[i];
        if (at_line_start && (name_start(byte) || byte == ' ' || byte == '\t')) ++count;
        at_line_start = byte == '\n' || byte == '\r';
    }
    return count;
}

/* Unified's pre-sized request (half the candidates, 8..2^20), rounded up to a
 * power of two as Map.new_in does. */
static size_t index_buckets(size_t pairs) {
    size_t needed = pairs / 2 + pairs % 2, size = 1;
    if (needed < INITIAL_BUCKETS) needed = INITIAL_BUCKETS;
    if (needed > MAX_BUCKETS) needed = MAX_BUCKETS;
    while (size < needed) size *= 2;
    return size;
}

/* Map.new_in: on failure every carve made so far is released. */
static bool init_index(struct hindex *index, size_t size) {
    *index = (struct hindex){0};
    index->buckets = arena_calloc(size, sizeof(*index->buckets));
    if (!index->buckets) return false;
    index->capacity = size;
    while (index->len < size) {
        struct slot *empty = arena_alloc(0);
        if (!empty) {
            release_index(index);
            *index = (struct hindex){0};
            return false;
        }
        index->buckets[index->len++] = (struct bucket){.data=empty};
    }
    index->active = size;
    return true;
}

static const char *parse(struct bytes input, struct entries *items, struct hindex *index,
                         struct diagnostic *diagnostic) {
    const uint8_t *data = input.data;
    if (!valid_utf8(data, input.len)) {
        *diagnostic = (struct diagnostic){"invalid-utf8", {0, input.len}};
        return NULL;
    }
    items->data = arena_alloc(0);
    if (!items->data) return "allocation failed";
    /* Pre-sized so parsing does not rehash; falls back to eight buckets. */
    if (!init_index(index, index_buckets(pair_candidates(input))) && !init_index(index, INITIAL_BUCKETS))
        return "allocation failed";
    struct span section = {0, 0};
    for (size_t offset = 0; offset < input.len;) {
        size_t start = offset;
        while (offset < input.len && data[offset] != '\n' && data[offset] != '\r') ++offset;
        size_t end = offset;
        if (offset < input.len) {
            if (data[offset] == '\r') {
                if (input.len - offset < 2 || data[offset + 1] != '\n') {
                    *diagnostic = syntax(offset, input.len).error;
                    return NULL;
                }
                ++offset;
            }
            ++offset;
        }
        struct line line = scan_line(data, start, end);
        if (line.kind == IGNORED) continue;
        if (line.kind == INVALID) {
            *diagnostic = line.error;
            return NULL;
        }
        if (line.kind == SECTION) {
            section = line.name;
            continue;
        }
        size_t section_len = section.end - section.start, key_len = line.name.end - line.name.start;
        struct bytes temp = {0}, stored = {0};
        if (!make_composite(&temp, data + section.start, section_len, data + line.name.start, key_len))
            return "allocation failed";
        /* Map.add validates the composite before hashing; it is valid by construction. */
        if (!valid_utf8(temp.data, temp.len)) abort();
        uint64_t hash = hash_composite(temp.data, temp.len);
        struct bucket *chain = &index->buckets[hash % index->active];
        for (size_t i = 0; i < chain->len; ++i) {
            struct bytes prior = chain->data[i].composite;
            if (prior.len == temp.len && memcmp(prior.data, temp.data, temp.len) == 0) {
                arena_release(temp.data);
                *diagnostic = (struct diagnostic){"duplicate-key", line.name};
                return NULL;
            }
        }
        if (index->count >= 2 * index->active && index->active < MAX_BUCKETS) rehash(index);
        chain = &index->buckets[hash_composite(temp.data, temp.len) % index->active];
        stored.len = stored.capacity = temp.len;
        stored.data = arena_alloc(stored.len);
        if (!stored.data || (chain->len == chain->capacity && !grow_bucket(chain))) {
            arena_release(temp.data);
            arena_release(stored.data);
            return "allocation failed";
        }
        memcpy(stored.data, temp.data, stored.len);
        if (!valid_utf8(stored.data, stored.len)) abort();
        chain->data[chain->len++] = (struct slot){stored, items->len};
        ++index->count;
        arena_release(temp.data);
        struct entry item = {0};
        if (!copy_field(&item.section, data, section) ||
            !copy_field(&item.key, data, line.name) ||
            !decode_field(&item.value, data, line) ||
            (items->len == items->capacity && !grow_entries(items))) {
            release_entry(item);
            return "allocation failed";
        }
        items->data[items->len++] = item;
    }
    return NULL;
}

static uint32_t fold_field(uint32_t digest, struct bytes field) {
    for (size_t i = 0; i < field.len; ++i) digest = (digest * 257u + field.data[i]) % 65521u;
    return (digest * 257u) % 65521u;
}

static struct report summarize(struct entries items) {
    struct report report = {.count = items.len, .digest = 1};
    for (size_t i = 0; i < items.len; ++i) {
        struct entry item = items.data[i];
        report.section += item.section.len;
        report.key += item.key.len;
        report.value += item.value.len;
        report.digest = fold_field(report.digest, item.section);
        report.digest = fold_field(report.digest, item.key);
        report.digest = fold_field(report.digest, item.value);
    }
    return report;
}

int main(void) {
    struct bytes input = {0};
    struct entries items = {0};
    struct hindex index = {0};
    struct diagnostic diagnostic = {0};
    struct report report = {0};
    const char *error = read_input(&input);
    if (!error) {
        parser_arena.data = malloc(BYTE_LIMIT);
        error = parser_arena.data ? parse(input, &items, &index, &diagnostic) : "allocation failed";
    }
    if (!error && !diagnostic.kind) report = summarize(items);
    for (size_t i = 0; i < items.len; ++i) release_entry(items.data[i]);
    arena_release(items.data);
    release_index(&index);
    free(input.data);
    if (parser_arena.live != 0) abort();
    free(parser_arena.data);
    parser_arena.data = NULL;
    int written;
    if (error) {
        written = puts(error);
    } else if (diagnostic.kind) {
        written = printf("error %s bytes %zu %zu\n", diagnostic.kind,
                         diagnostic.span.start, diagnostic.span.end);
    } else {
        written = printf("entries %zu section-bytes %" PRIu64 " key-bytes %" PRIu64
                         " value-bytes %" PRIu64 " digest %" PRIu32 "\n",
                         report.count, report.section, report.key, report.value, report.digest);
    }
    if (written < 0 || fflush(stdout) == EOF) {
        puts("output write failed");
        return 1;
    }
    return error || diagnostic.kind ? 1 : 0;
}
