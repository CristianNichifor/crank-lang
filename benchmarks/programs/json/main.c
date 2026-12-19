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

/* Recursive descent over the input bytes; every function returns -1 on invalid input. */
struct stats {
    const uint8_t *data;
    size_t size, pos;
    uint64_t objects, arrays, strings, chars, numbers, literals, depth;
    int64_t sum;
};

static int space(uint8_t byte) { return byte == ' ' || byte == '\n' || byte == '\t' || byte == '\r'; }
static int digit(uint8_t byte) { return byte >= '0' && byte <= '9'; }

/* Scans a local copy of the position, as main.crk does. */
static void skip(struct stats *s) {
    size_t pos = s->pos;
    while (pos < s->size && space(s->data[pos])) ++pos;
    s->pos = pos;
}

static int expect(struct stats *s, uint8_t byte) {
    if (s->pos >= s->size || s->data[s->pos] != byte) return -1;
    ++s->pos;
    return 0;
}

/* The member colon with the whitespace around it, in one local scan. */
static int colon(struct stats *s) {
    size_t pos = s->pos;
    while (pos < s->size && space(s->data[pos])) ++pos;
    if (pos >= s->size || s->data[pos] != ':') return -1;
    ++pos;
    while (pos < s->size && space(s->data[pos])) ++pos;
    s->pos = pos;
    return 0;
}

static int escape(uint8_t byte) {
    return byte == '"' || byte == '\\' || byte == '/' || byte == 'b' || byte == 'f' || byte == 'n' ||
           byte == 'r' || byte == 't';
}

/* Starts at the opening quote. Counts each character: subtracting the escapes at
   the end, as main.crk does, is slower here. */
static int string(struct stats *s) {
    size_t pos = s->pos + 1;
    uint64_t count = 0;
    for (;;) {
        if (pos >= s->size) return -1;
        uint8_t byte = s->data[pos];
        if (byte == '"') break;
        if (byte == '\\') {
            ++pos;
            if (pos >= s->size || !escape(s->data[pos])) return -1;
        } else if (byte < 32 || byte > 126) {
            return -1;
        }
        ++pos;
        ++count;
    }
    s->pos = pos + 1;
    ++s->strings;
    s->chars += count;
    return 0;
}

static int number(struct stats *s) {
    size_t pos = s->pos;
    int negative = s->data[pos] == '-';
    if (negative) ++pos;
    size_t start = pos;
    int64_t n = 0;
    if (pos < s->size && s->data[pos] == '0') {
        ++pos;
    } else {
        while (pos < s->size && digit(s->data[pos])) {
            if (pos - start == 18) return -1;
            n = n * 10 + (s->data[pos] - '0');
            ++pos;
        }
    }
    if (pos == start) return -1;
    if (negative) n = -n;
    if (n > 0 && s->sum > INT64_MAX - n) return -1;
    if (n < 0 && s->sum < INT64_MIN - n) return -1;
    s->sum += n;
    ++s->numbers;
    s->pos = pos;
    return 0;
}

static int enter(struct stats *s, uint64_t depth) {
    if (depth > 64) return -1;
    if (depth > s->depth) s->depth = depth;
    ++s->pos;
    skip(s);
    return 0;
}

/* After a member or element: 1 for a comma, 0 for the closing byte, -1 otherwise. */
static int separator(struct stats *s, uint8_t close) {
    size_t pos = s->pos;
    while (pos < s->size && space(s->data[pos])) ++pos;
    if (pos >= s->size) return -1;
    uint8_t byte = s->data[pos++];
    if (byte == ',') {
        while (pos < s->size && space(s->data[pos])) ++pos;
        s->pos = pos;
        return 1;
    }
    if (byte != close) return -1;
    s->pos = pos;
    return 0;
}

static int value(struct stats *s, uint64_t depth);

static int object(struct stats *s, uint64_t depth) {
    if (enter(s, depth)) return -1;
    ++s->objects;
    if (s->pos < s->size && s->data[s->pos] == '}') {
        ++s->pos;
        return 0;
    }
    int more = 1;
    while (more == 1) {
        if (s->pos >= s->size || s->data[s->pos] != '"' || string(s)) return -1;
        if (colon(s)) return -1;
        if (value(s, depth)) return -1;
        more = separator(s, '}');
    }
    return more;
}

static int array(struct stats *s, uint64_t depth) {
    if (enter(s, depth)) return -1;
    ++s->arrays;
    if (s->pos < s->size && s->data[s->pos] == ']') {
        ++s->pos;
        return 0;
    }
    int more = 1;
    while (more == 1) {
        if (value(s, depth)) return -1;
        more = separator(s, ']');
    }
    return more;
}

/* One bounds check for the three bytes after the literal's first. */
static int literal(struct stats *s, uint8_t a, uint8_t b, uint8_t c) {
    size_t pos = s->pos;
    if (s->size - pos < 4 || s->data[pos + 1] != a || s->data[pos + 2] != b || s->data[pos + 3] != c) return -1;
    s->pos = pos + 4;
    return 0;
}

static int value(struct stats *s, uint64_t depth) {
    if (s->pos >= s->size) return -1;
    uint8_t byte = s->data[s->pos];
    if (byte == '{') return object(s, depth + 1);
    if (byte == '[') return array(s, depth + 1);
    if (byte == '"') return string(s);
    if (byte == '-' || digit(byte)) return number(s);
    if (byte == 't') {
        if (literal(s, 'r', 'u', 'e')) return -1;
    } else if (byte == 'n') {
        if (literal(s, 'u', 'l', 'l')) return -1;
    } else if (byte == 'f') {
        if (literal(s, 'a', 'l', 's') || expect(s, 'e')) return -1;
    } else {
        return -1;
    }
    ++s->literals;
    return 0;
}

int main(void) {
#ifdef _WIN32
    if (_setmode(_fileno(stdin), _O_BINARY) < 0 || _setmode(_fileno(stdout), _O_BINARY) < 0) return 1;
#endif
    uint8_t *data = NULL;
    size_t size = 0;
    struct stats s = {0};
    int failed = read_input(&data, &size);
    if (!failed) {
        s.data = data;
        s.size = size;
        skip(&s);
        failed = value(&s, 0);
        skip(&s);
        if (s.pos != s.size) failed = 1;
    }
    free(data);
    if (failed) {
        puts("error");
        return 1;
    }
    printf("objects %llu arrays %llu strings %llu chars %llu numbers %llu sum %lld literals %llu depth %llu\n",
           (unsigned long long)s.objects, (unsigned long long)s.arrays, (unsigned long long)s.strings,
           (unsigned long long)s.chars, (unsigned long long)s.numbers, (long long)s.sum,
           (unsigned long long)s.literals, (unsigned long long)s.depth);
    return 0;
}
