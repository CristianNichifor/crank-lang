/* C port of applications/log_summary: the same rules, chunk size and output. */
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif
#include <stdlib.h>
#include <string.h>

enum { CHUNK = 65536, REPORTED = 5, NAME_LIMIT = 64 };

struct service { char name[NAME_LIMIT]; size_t len; uint64_t count, errors, total; uint32_t longest; };
struct malformed { uint64_t line; const char *why; };
struct summary {
    struct service *services;
    size_t len, capacity;
    size_t *slots; /* open addressing, slot + 1, 0 when free */
    size_t mask;
    uint64_t malformed;
    struct malformed first[REPORTED];
};

static void fail(const char *why) {
    fprintf(stderr, "log_summary: %s\n", why);
    exit(1);
}

static uint64_t hash(const char *key, size_t len) {
    uint64_t h = 14695981039346656037u;
    for (size_t i = 0; i < len; ++i) h = (h ^ (uint8_t)key[i]) * 1099511628211u;
    return h;
}

static void grow(struct summary *s) {
    size_t slots = s->slots ? (s->mask + 1) * 2 : 64;
    free(s->slots);
    s->slots = calloc(slots, sizeof *s->slots);
    if (!s->slots) fail("out of memory");
    s->mask = slots - 1;
    for (size_t i = 0; i < s->len; ++i) {
        size_t at = hash(s->services[i].name, s->services[i].len) & s->mask;
        while (s->slots[at]) at = (at + 1) & s->mask;
        s->slots[at] = i + 1;
    }
}

static struct service *service_of(struct summary *s, const char *name, size_t len) {
    if (!s->slots || (s->len + 1) * 2 > s->mask + 1) grow(s);
    size_t at = hash(name, len) & s->mask;
    for (; s->slots[at]; at = (at + 1) & s->mask) {
        struct service *found = &s->services[s->slots[at] - 1];
        if (found->len == len && memcmp(found->name, name, len) == 0) return found;
    }
    if (s->len == s->capacity) {
        s->capacity = s->capacity ? s->capacity * 2 : 16;
        s->services = realloc(s->services, s->capacity * sizeof *s->services);
        if (!s->services) fail("out of memory");
    }
    struct service *added = &s->services[s->len];
    *added = (struct service){.len = len};
    memcpy(added->name, name, len);
    s->slots[at] = ++s->len;
    return added;
}

static int blank(char c) { return c == ' ' || c == '\t' || c == '\r'; }
static const char *skip(const char *p, const char *end) { while (p < end && blank(*p)) ++p; return p; }
static const char *field(const char *p, const char *end) { while (p < end && !blank(*p)) ++p; return p; }

static int is_time(const char *p, size_t len) {
    static const char shape[] = "0000-00-00T00:00:00Z";
    if (len != sizeof shape - 1) return 0;
    for (size_t i = 0; i < len; ++i)
        if (shape[i] == '0' ? p[i] < '0' || p[i] > '9' : p[i] != shape[i]) return 0;
    return 1;
}

static int is(const char *p, size_t len, const char *word) { return len == strlen(word) && memcmp(p, word, len) == 0; }

static const char *parse_u32(const char *p, const char *end, uint32_t *out) {
    int negative = *p == '-', large = 0;
    uint64_t value = 0;
    if (*p == '-' || *p == '+') ++p;
    if (p == end) return "duration: bad character";
    for (; p < end; ++p) {
        if (*p < '0' || *p > '9') return "duration: bad character";
        value = value * 10 + (uint64_t)(*p - '0');
        if (value > UINT32_MAX) { large = 1; value = UINT32_MAX; }
    }
    if (large || (negative && value)) return "duration: value out of range";
    *out = (uint32_t)value;
    return NULL;
}

/* NULL, or why the line is malformed. */
static const char *add_entry(struct summary *s, const char *p, const char *end) {
    const char *stop = field(p, end);
    if (!is_time(p, (size_t)(stop - p))) return "time is not YYYY-MM-DDTHH:MM:SSZ";
    p = skip(stop, end);
    stop = field(p, end);
    size_t len = (size_t)(stop - p);
    int failed = is(p, len, "ERROR");
    if (!failed && !is(p, len, "INFO") && !is(p, len, "WARN") && !is(p, len, "DEBUG"))
        return "level is not DEBUG, INFO, WARN or ERROR";
    const char *name = skip(stop, end);
    stop = field(name, end);
    size_t name_len = (size_t)(stop - name);
    if (name_len == 0 || name_len > NAME_LIMIT) return "service is not 1 to 64 printable characters";
    for (size_t i = 0; i < name_len; ++i)
        if (name[i] <= ' ' || name[i] > '~') return "service is not 1 to 64 printable characters";
    p = skip(stop, end);
    stop = field(p, end);
    if (p == stop) return "duration is missing";
    uint32_t millis;
    const char *why = parse_u32(p, stop, &millis);
    if (why) return why;
    if (skip(stop, end) == end) return "message is missing";
    struct service *service = service_of(s, name, name_len);
    service->count += 1;
    service->errors += (uint64_t)failed;
    service->total += millis;
    if (millis > service->longest) service->longest = millis;
    return NULL;
}

static void add_malformed(struct summary *s, uint64_t line, const char *why) {
    if (s->malformed < REPORTED) s->first[s->malformed] = (struct malformed){line, why};
    s->malformed += 1;
}

static void add_line(struct summary *s, const char *p, const char *end, uint64_t line) {
    p = skip(p, end);
    if (p == end) return;
    const char *why = add_entry(s, p, end);
    if (why) add_malformed(s, line, why);
}

static void summarise(struct summary *s, FILE *input) {
    static char chunk[CHUNK];
    size_t start = 0, end = 0;
    uint64_t line = 1;
    int skipping = 0;
    setvbuf(input, NULL, _IONBF, 0);
    for (;;) {
        if (start == 0 && end == CHUNK) { skipping = 1; end = 0; }
        memmove(chunk, chunk + start, end - start);
        end -= start;
        start = 0;
        size_t got = fread(chunk + end, 1, CHUNK - end, input), at = end;
        if (got == 0) break;
        end += got;
        for (char *newline; (newline = memchr(chunk + at, '\n', end - at)); ++line) {
            at = (size_t)(newline - chunk);
            if (skipping) add_malformed(s, line, "line too long");
            else add_line(s, chunk + start, newline, line);
            skipping = 0;
            start = ++at;
        }
    }
    if (ferror(input)) fail("input read failed");
    if (skipping) add_malformed(s, line, "line too long");
    else add_line(s, chunk, chunk + end, line);
}

static const struct service *ranked;

static int busier(const void *a, const void *b) {
    size_t x = *(const size_t *)a, y = *(const size_t *)b;
    if (ranked[x].count != ranked[y].count) return ranked[x].count > ranked[y].count ? -1 : 1;
    return x < y ? -1 : x > y;
}

int main(int argc, char **argv) {
#ifdef _WIN32
    if (_setmode(_fileno(stdin), _O_BINARY) < 0 || _setmode(_fileno(stdout), _O_BINARY) < 0) return 1;
#endif
    if (argc > 2) fail("usage: log_summary [FILE]");
    FILE *input = argc == 2 ? fopen(argv[1], "rb") : stdin;
    if (!input) fail(strerror(errno));
    struct summary s = {0};
    summarise(&s, input);
    size_t *order = malloc((s.len + 1) * sizeof *order);
    if (!order) fail("out of memory");
    int width = 7;
    for (size_t i = 0; i < s.len; ++i) {
        order[i] = i;
        if ((int)s.services[i].len > width) width = (int)s.services[i].len;
    }
    ranked = s.services;
    qsort(order, s.len, sizeof *order, busier);
    printf("%-*s%10s%10s%14s%12s\n", width, "service", "count", "errors", "mean ms", "max ms");
    for (size_t i = 0; i < s.len; ++i) {
        const struct service *v = &s.services[order[i]];
        uint64_t mean = (v->total * 10 + v->count / 2) / v->count;
        printf("%-*.*s%10llu%10llu%12llu.%llu%12u\n", width, (int)v->len, v->name, (unsigned long long)v->count,
               (unsigned long long)v->errors, (unsigned long long)(mean / 10), (unsigned long long)(mean % 10),
               v->longest);
    }
    printf("malformed lines: %llu\n", (unsigned long long)s.malformed);
    for (uint64_t i = 0; i < s.malformed && i < REPORTED; ++i)
        printf("  line %llu: %s\n", (unsigned long long)s.first[i].line, s.first[i].why);
    return 0;
}
