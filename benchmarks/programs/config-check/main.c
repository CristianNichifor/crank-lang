/* C11 port of applications/config_check for the benchmark's stdin/text mode. */
#include <stdarg.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

enum { INPUT_LIMIT = 4 * 1024 * 1024, CHUNK = 65536, MAX_DEPTH = 16,
       MAX_PROBLEMS = 100, KEY_BYTES = 256, RAW_KEY_BYTES = 40 };

enum kind { TEXT, WHOLE, FLAG, TAGS, OBJECT };
struct field {
    const char *name;
    enum kind kind;
    int low, high;
    bool required;
    const struct field *children;
};

static const struct field limits[] = {
    {"memory", WHOLE, 1, 1048576, true, NULL},
    {"timeout", WHOLE, 0, 3600, false, NULL},
    {0}
};
static const struct field root[] = {
    {"name", TEXT, 1, 64, true, NULL},
    {"port", WHOLE, 1, 65535, true, NULL},
    {"workers", WHOLE, 1, 256, false, NULL},
    {"debug", FLAG, 0, 0, false, NULL},
    {"tags", TAGS, 0, 8, false, NULL},
    {"limits", OBJECT, 0, 0, true, limits},
    {0}
};
static const struct field document = {"document", OBJECT, 0, 0, true, root};
static const struct field tag = {"tag", TEXT, 1, 32, true, NULL};

struct key { unsigned char bytes[KEY_BYTES]; size_t len; };
struct report { size_t line, column; char message[96]; };
struct checker {
    const unsigned char *data;
    size_t size, pos, line, line_start;
    struct report reports[MAX_PROBLEMS + 1];
    size_t count;
    /* Each unknown key consumes one problem. Keep only the keys of open
       objects. Known fields use a per-object presence mask instead. */
    struct key unknown[MAX_PROBLEMS];
    size_t used;
};

/* A syntax error always ends the scan, including after exactly 100 schema
   problems. Only the 101st schema problem becomes the limit diagnostic. */
static bool report(struct checker *c, size_t at, bool syntax, const char *format, ...) {
    struct report *r = &c->reports[c->count++];
    r->line = c->line;
    r->column = 1;
    for (size_t i = c->line_start; i < at; ++i)
        if ((c->data[i] & 0xc0) != 0x80) ++r->column;
    if (!syntax && c->count > MAX_PROBLEMS) {
        strcpy(r->message, "too many problems, giving up");
        return false;
    }
    va_list args;
    va_start(args, format);
    vsnprintf(r->message, sizeof r->message, format, args);
    va_end(args);
    return !syntax;
}

static bool broken(struct checker *c, size_t at, const char *reason) {
    return report(c, at, true, "%s", at == c->size ? "unexpected end of input" : reason);
}

static bool wrong(struct checker *c, size_t at, const struct field *field) {
    static const char *const names[] = {"a string", "an integer", "true or false",
                                        "a list of strings", "an object"};
    return !field || report(c, at, false, "%s must be %s", field->name, names[field->kind]);
}

static void space(struct checker *c) {
    while (c->pos < c->size) {
        unsigned b = c->data[c->pos];
        if (b == '\n') {
            ++c->line;
            c->line_start = c->pos + 1;
        } else if (b != ' ' && b != '\r' && b != '\t') break;
        ++c->pos;
    }
}

static int peek(const struct checker *c) {
    return c->pos == c->size ? EOF : c->data[c->pos];
}

static bool hex4(struct checker *c, size_t slash, unsigned *out) {
    unsigned code = 0;
    for (int i = 0; i < 4; ++i) {
        int b = peek(c);
        if (b == EOF) return broken(c, c->pos, NULL);
        if (b >= '0' && b <= '9') code = code * 16 + (b - '0');
        else if (b >= 'a' && b <= 'f') code = code * 16 + (b - 'a') + 10;
        else if (b >= 'A' && b <= 'F') code = code * 16 + (b - 'A') + 10;
        else return broken(c, slash, "invalid \\u escape");
        ++c->pos;
    }
    *out = code;
    return true;
}

/* The length includes decoded bytes beyond the key limit, but only the
   prefix is stored. Escaped NUL is data, never a key terminator. */
static void put(struct key *key, unsigned byte) {
    if (key->len < KEY_BYTES) key->bytes[key->len] = (unsigned char)byte;
    ++key->len;
}

static bool escape(struct checker *c, struct key *key) {
    size_t slash = c->pos++;
    if (c->pos == c->size) return broken(c, c->pos, NULL);
    unsigned b = c->data[c->pos++];
    switch (b) {
    case '"': case '/': case '\\': put(key, b); return true;
    case 'b': put(key, '\b'); return true;
    case 'f': put(key, '\f'); return true;
    case 'n': put(key, '\n'); return true;
    case 'r': put(key, '\r'); return true;
    case 't': put(key, '\t'); return true;
    case 'u': break;
    default: return broken(c, slash, "invalid escape");
    }
    unsigned code;
    if (!hex4(c, slash, &code)) return false;
    if (code >= 0xd800 && code <= 0xdfff) {
        if (code >= 0xdc00 || c->size - c->pos < 2 ||
            c->data[c->pos] != '\\' || c->data[c->pos + 1] != 'u')
            return broken(c, slash, "unpaired surrogate escape");
        unsigned low;
        c->pos += 2;
        if (!hex4(c, c->pos - 2, &low)) return false;
        if (low < 0xdc00 || low > 0xdfff) return broken(c, slash, "unpaired surrogate escape");
        code = 0x10000 + ((code - 0xd800) << 10) + low - 0xdc00;
    }
    if (code < 0x80) put(key, code);
    else {
        if (code < 0x800) put(key, 0xc0 | (code >> 6));
        else {
            if (code < 0x10000) put(key, 0xe0 | (code >> 12));
            else {
                put(key, 0xf0 | (code >> 18));
                put(key, 0x80 | ((code >> 12) & 63));
            }
            put(key, 0x80 | ((code >> 6) & 63));
        }
        put(key, 0x80 | (code & 63));
    }
    return true;
}

static size_t width(const unsigned char *s, size_t remaining) {
    unsigned b = s[0];
    if (b < 0x80) return 1;
    if (b < 0xc2 || b > 0xf4) return 0;
    size_t n = b < 0xe0 ? 2 : b < 0xf0 ? 3 : 4;
    if (remaining < n) return 0;
    if ((b == 0xe0 && s[1] < 0xa0) || (b == 0xed && s[1] > 0x9f) ||
        (b == 0xf0 && s[1] < 0x90) || (b == 0xf4 && s[1] > 0x8f)) return 0;
    for (size_t i = 1; i < n; ++i) if ((s[i] & 0xc0) != 0x80) return 0;
    return n;
}

static bool string(struct checker *c, struct key *key, size_t *characters) {
    ++c->pos;
    *characters = key->len = 0;
    while (c->pos < c->size) {
        unsigned b = c->data[c->pos];
        if (b == '"') { ++c->pos; return true; }
        if (b < 32) return broken(c, c->pos, "control character in string");
        if (b == '\\') {
            if (!escape(c, key)) return false;
        } else {
            size_t n = width(c->data + c->pos, c->size - c->pos);
            if (!n) return broken(c, c->pos, "invalid UTF-8");
            for (size_t i = 0; i < n; ++i) put(key, c->data[c->pos++]);
        }
        ++*characters;
    }
    return broken(c, c->pos, NULL);
}

static bool digit(int b) { return b >= '0' && b <= '9'; }

static bool digits(struct checker *c) {
    if (!digit(peek(c))) return broken(c, c->pos, "invalid number");
    do { ++c->pos; } while (digit(peek(c)));
    return true;
}

static bool number(struct checker *c, const struct field *field) {
    size_t start = c->pos;
    bool negative = peek(c) == '-';
    if (negative) ++c->pos;
    if (!digit(peek(c))) return broken(c, c->pos, "invalid number");
    int n = 0;
    if (peek(c) == '0') ++c->pos;
    else {
        /* Once above the largest schema maximum, only syntax matters. */
        while (digit(peek(c))) {
            if (n <= 1048576) n = 10 * n + (peek(c) - '0');
            ++c->pos;
        }
    }
    bool integer = true;
    if (peek(c) == '.') {
        ++c->pos;
        integer = false;
        if (!digits(c)) return false;
    }
    if (peek(c) == 'e' || peek(c) == 'E') {
        ++c->pos;
        integer = false;
        if (peek(c) == '-' || peek(c) == '+') ++c->pos;
        if (!digits(c)) return false;
    }
    if (!field) return true;
    if (!integer || field->kind != WHOLE) return wrong(c, start, field);
    if (negative) n = -n;
    if (n >= field->low && n <= field->high) return true;
    return report(c, start, false, "%s must be between %d and %d", field->name, field->low, field->high);
}

static bool value(struct checker *, const struct field *, unsigned);

static bool array(struct checker *c, const struct field *field, unsigned depth) {
    if (depth > MAX_DEPTH) return broken(c, c->pos, "nesting is deeper than 16 levels");
    const struct field *item = field && field->kind == TAGS ? &tag : NULL;
    if (!item && !wrong(c, c->pos, field)) return false;
    ++c->pos;
    space(c);
    if (peek(c) == ']') { ++c->pos; return true; }
    for (int count = 0;; ++count) {
        space(c);
        if (item && count == field->high &&
            !report(c, c->pos, false, "%s may have at most %d items", field->name, field->high))
            return false;
        if (!value(c, item, depth)) return false;
        space(c);
        if (peek(c) == ']') { ++c->pos; return true; }
        if (peek(c) != ',') return broken(c, c->pos, "expected ',' or ']'");
        ++c->pos;
    }
}

static bool key_problem(struct checker *c, size_t at, const char *why) {
    size_t n = c->pos - at;
    if (n <= RAW_KEY_BYTES) {
        size_t i = at;
        while (i < c->pos && c->data[i] < 128) ++i;
        if (i == c->pos) return report(c, at, false, "%s %.*s", why, (int)n, (const char *)c->data + at);
    }
    return report(c, at, false, "%s", why);
}

static bool member(struct checker *c, const struct field *fields, unsigned *present,
                   size_t mark, const struct field **selected) {
    size_t at = c->pos, chars;
    if (peek(c) != '"') return broken(c, at, "expected a string key");
    struct key key;
    if (!string(c, &key, &chars)) return false;
    if (key.len > KEY_BYTES) return report(c, at, false, "key is longer than 256 bytes");
    for (unsigned i = 0; fields && fields[i].name; ++i) {
        const char *name = fields[i].name;
        if (strlen(name) != key.len || memcmp(name, key.bytes, key.len) != 0) continue;
        if (*present & (1u << i)) return key_problem(c, at, "duplicate field");
        *present |= 1u << i;
        *selected = &fields[i];
        return true;
    }
    for (size_t i = mark; i < c->used; ++i) {
        const struct key *prior = &c->unknown[i];
        if (key.len == prior->len && !memcmp(key.bytes, prior->bytes, key.len))
            return key_problem(c, at, "duplicate field");
    }
    if (!key_problem(c, at, "unknown field")) return false;
    struct key *saved = &c->unknown[c->used++];
    saved->len = key.len;
    memcpy(saved->bytes, key.bytes, key.len);
    return true;
}

static bool object(struct checker *c, const struct field *fields, unsigned depth) {
    if (depth > MAX_DEPTH) return broken(c, c->pos, "nesting is deeper than 16 levels");
    size_t mark = c->used;
    unsigned present = 0;
    ++c->pos;
    space(c);
    if (peek(c) != '}') {
        for (;;) {
            const struct field *selected = NULL;
            if (!member(c, fields, &present, mark, &selected)) return false;
            space(c);
            if (peek(c) != ':') return broken(c, c->pos, "expected ':' after the key");
            ++c->pos;
            if (!value(c, selected, depth)) return false;
            space(c);
            if (peek(c) == '}') break;
            if (peek(c) != ',') return broken(c, c->pos, "expected ',' or '}'");
            ++c->pos;
            space(c);
        }
    }
    c->used = mark;
    for (unsigned i = 0; fields && fields[i].name; ++i) {
        if (fields[i].required && !(present & (1u << i)) &&
            !report(c, c->pos, false, "missing required field \"%s\"", fields[i].name)) return false;
    }
    ++c->pos;
    return true;
}

static bool value(struct checker *c, const struct field *field, unsigned depth) {
    space(c);
    size_t at = c->pos;
    int b = peek(c);
    if (b == '{') {
        if (field && field->kind != OBJECT && !wrong(c, at, field)) return false;
        return object(c, field ? field->children : NULL, depth + 1);
    }
    if (b == '[') return array(c, field, depth + 1);
    if (b == '"') {
        struct key text;
        size_t chars;
        if (!string(c, &text, &chars)) return false;
        if (!field || field->kind != TEXT) return wrong(c, at, field);
        if (chars >= (size_t)field->low && chars <= (size_t)field->high) return true;
        return report(c, at, false, "%s must have %d to %d characters", field->name, field->low, field->high);
    }
    if (digit(b) || b == '-') return number(c, field);
    const char *word = b == 't' ? "true" : b == 'f' ? "false" : b == 'n' ? "null" : NULL;
    if (!word) return broken(c, at, "unexpected character");
    for (; *word; ++word) {
        if (peek(c) != *word) return broken(c, c->pos, "unexpected character");
        ++c->pos;
    }
    return (field && field->kind == FLAG && b != 'n') || wrong(c, at, field);
}

static int failure(const char *why) {
    fprintf(stderr, "config_check: %s\n", why);
    return 2;
}

int main(void) {
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
    _setmode(_fileno(stderr), _O_BINARY);
#endif
    size_t size = 0, capacity = CHUNK;
    unsigned char *data = malloc(capacity);
    if (!data) return failure("allocation failed");
    for (;;) {
        if (size == capacity) {
            if (capacity == INPUT_LIMIT) {
                if (fgetc(stdin) == EOF) break;
                free(data);
                return failure("input is larger than 4 MiB");
            }
            capacity *= 2;
            unsigned char *grown = realloc(data, capacity);
            if (!grown) { free(data); return failure("allocation failed"); }
            data = grown;
        }
        size_t got = fread(data + size, 1, CHUNK, stdin);
        size += got;
        if (got < CHUNK) break;
    }
    if (ferror(stdin)) { free(data); return failure("input read failed"); }

    struct checker c = {.data = data, .size = size, .line = 1};
    if (value(&c, &document, 0)) {
        space(&c);
        if (c.pos < size) broken(&c, c.pos, "unexpected content after the document");
    }
    free(data);
    for (size_t i = 0; i < c.count; ++i) {
        const struct report *r = &c.reports[i];
        if (printf("%zu:%zu: %s\n", r->line, r->column, r->message) < 0)
            return failure("output write failed");
    }
    if (fflush(stdout) != 0) return failure("output write failed");
    return c.count ? 1 : 0;
}
