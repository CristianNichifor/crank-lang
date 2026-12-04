#include <stdbool.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define BYTE_LIMIT (64u * 1024u * 1024u)

struct bytes { uint8_t *data; size_t len; };
struct entry { struct bytes section, key, value; };
struct entries { struct entry *data; size_t len, capacity; };
struct span { size_t start, end; };
struct diagnostic { const char *kind; struct span span; };
struct report { size_t count; uint64_t section, key, value; uint32_t digest; };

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

static bool equal_field(const uint8_t *data, struct span span, struct bytes owned) {
    return span.end - span.start == owned.len &&
        (!owned.len || memcmp(data + span.start, owned.data, owned.len) == 0);
}

static bool allocate_field(struct bytes *field, size_t len) {
    field->len = len;
    field->data = len ? malloc(len) : NULL;
    return len == 0 || field->data != NULL;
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
    free(item.section.data);
    free(item.key.data);
    free(item.value.data);
}

static bool grow_entries(struct entries *items) {
    const size_t limit = BYTE_LIMIT / sizeof(*items->data);
    size_t capacity = items->capacity;
    if (capacity == limit) return false;
    size_t needed = capacity + 1;
    size_t target = capacity >= 2 && capacity <= limit / 2 ? capacity * 2 : needed;
    struct entry *fresh = malloc(target * sizeof(*fresh));
    if (!fresh && target != needed) {
        target = needed;
        fresh = malloc(target * sizeof(*fresh));
    }
    if (!fresh) return false;
    if (items->len) memcpy(fresh, items->data, items->len * sizeof(*fresh));
    free(items->data);
    items->data = fresh;
    items->capacity = target;
    return true;
}

static const char *parse(struct bytes input, struct entries *items, struct diagnostic *diagnostic) {
    const uint8_t *data = input.data;
    if (!valid_utf8(data, input.len)) {
        *diagnostic = (struct diagnostic){"invalid-utf8", {0, input.len}};
        return NULL;
    }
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
        for (size_t i = 0; i < items->len; ++i) {
            if (equal_field(data, section, items->data[i].section) &&
                equal_field(data, line.name, items->data[i].key)) {
                *diagnostic = (struct diagnostic){"duplicate-key", line.name};
                return NULL;
            }
        }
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
    struct diagnostic diagnostic = {0};
    struct report report = {0};
    const char *error = read_input(&input);
    if (!error) error = parse(input, &items, &diagnostic);
    if (!error && !diagnostic.kind) report = summarize(items);
    for (size_t i = 0; i < items.len; ++i) release_entry(items.data[i]);
    free(items.data);
    free(input.data);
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
