/* applications/kv in plain C: the same commands, file format, checks and system
   calls, to compare with. POSIX only. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

enum { HEADER = 16, LONGEST_KEY = 255, LONGEST_VALUE = 1048576, WINDOW = 1179648, HELD = 65536 };
#define LARGEST 67108864ULL
#define DELETED 0x80000000u
static const char MAGIC[] = "crank-kv 1\n";
enum { MAGIC_SIZE = sizeof MAGIC - 1 };

typedef struct { uint8_t *data; size_t len, capacity; } Bytes;
typedef struct { uint64_t at; uint32_t value, key_len; uint32_t tag; size_t key; } Entry;
typedef struct {
    uint32_t *slots; size_t mask, count, entries_len, entries_capacity; Entry *entries; Bytes names;
    uint64_t whole; int unfinished, damaged, broken; Bytes held;
} Store;

static uint32_t rows[8][256];

static _Noreturn void stop(int status, const char *why) { fprintf(stderr, "kv: %s\n", why); exit(status); }

static void grow(Bytes *b, size_t more) {
    if (b->capacity - b->len >= more) return;
    size_t capacity = (b->len + more) * 2;
    b->data = realloc(b->data, capacity);
    if (!b->data) stop(2, "allocation failed");
    b->capacity = capacity;
}
static void append(Bytes *b, const void *data, size_t len) { grow(b, len); memcpy(b->data + b->len, data, len); b->len += len; }

static void make_rows(void) {
    for (uint32_t at = 0; at < 256; ++at) {
        uint32_t value = at;
        for (int bit = 0; bit < 8; ++bit) value = value & 1 ? value >> 1 ^ 0xEDB88320u : value >> 1;
        rows[0][at] = value;
    }
    for (int row = 1; row < 8; ++row)
        for (int at = 0; at < 256; ++at) rows[row][at] = rows[row - 1][at] >> 8 ^ rows[0][rows[row - 1][at] & 255];
}
static uint32_t checksum(const uint8_t *data, size_t len) {
    uint32_t sum = 0xFFFFFFFFu;
    for (; len >= 8; len -= 8, data += 8) {
        uint64_t word; memcpy(&word, data, 8); word ^= sum;
        sum = rows[7][word & 255] ^ rows[6][word >> 8 & 255] ^ rows[5][word >> 16 & 255] ^ rows[4][word >> 24 & 255]
            ^ rows[3][word >> 32 & 255] ^ rows[2][word >> 40 & 255] ^ rows[1][word >> 48 & 255] ^ rows[0][word >> 56];
    }
    while (len--) sum = sum >> 8 ^ rows[0][(sum ^ *data++) & 255];
    return ~sum;
}
static uint32_t get32(const uint8_t *at) { uint32_t value; memcpy(&value, at, 4); return value; }
static void put32(uint8_t *at, uint32_t value) { memcpy(at, &value, 4); }

/* An index of the keys: open addressing, the place of the entry plus one. */
static uint64_t hash(const uint8_t *key, size_t len) {
    uint64_t h = len * 0x9E3779B97F4A7C15ull, word = 0;
    for (; len >= 8; len -= 8, key += 8) { memcpy(&word, key, 8); h = (h ^ word) * 0xff51afd7ed558ccdull; h ^= h >> 32; }
    word = 0; memcpy(&word, key, len);
    h = (h ^ word) * 0xff51afd7ed558ccdull;
    return h ^ h >> 32;
}
static size_t find(const Store *s, const uint8_t *key, size_t len, uint32_t tag) {
    size_t at = tag & s->mask;
    for (; s->slots[at]; at = (at + 1) & s->mask) {
        const Entry *e = &s->entries[s->slots[at] - 1];
        if (e->tag == tag && e->key_len == len && !memcmp(s->names.data + e->key, key, len)) break;
    }
    return at;
}
static void rebuild(Store *s) {
    size_t size = (s->mask + 1) * 2;
    free(s->slots);
    s->slots = calloc(size, 4);
    if (!s->slots) stop(2, "allocation failed");
    s->mask = size - 1;
    for (size_t i = 0; i < s->entries_len; ++i) {
        size_t at = s->entries[i].tag & s->mask;
        while (s->slots[at]) at = (at + 1) & s->mask;
        s->slots[at] = (uint32_t)i + 1;
    }
}
static Entry *lookup(Store *s, const uint8_t *key, size_t len) {
    size_t at = find(s, key, len, (uint32_t)hash(key, len));
    return s->slots[at] ? &s->entries[s->slots[at] - 1] : 0;
}
static void place(Store *s, const uint8_t *key, size_t len, uint64_t where, uint32_t value) {
    uint32_t tag = (uint32_t)hash(key, len); size_t at = find(s, key, len, tag);
    if (s->slots[at]) { Entry *e = &s->entries[s->slots[at] - 1]; e->at = where; e->value = value; return; }
    if ((s->entries_len + 1) * 2 > s->mask + 1) { rebuild(s); at = find(s, key, len, tag); }
    if (s->entries_len == s->entries_capacity) {
        s->entries_capacity = s->entries_capacity ? s->entries_capacity * 2 : 64;
        s->entries = realloc(s->entries, s->entries_capacity * sizeof *s->entries);
        if (!s->entries) stop(2, "allocation failed");
    }
    s->entries[s->entries_len] = (Entry){where, value, (uint32_t)len, tag, s->names.len};
    append(&s->names, key, len);
    s->slots[at] = (uint32_t)++s->entries_len;
}
static void forget(Store *s, const uint8_t *key, size_t len) {
    size_t hole = find(s, key, len, (uint32_t)hash(key, len));
    if (!s->slots[hole]) return;
    size_t gone = s->slots[hole] - 1, last = s->entries_len - 1;
    if (gone != last) {
        size_t at = s->entries[last].tag & s->mask;
        while (s->slots[at] != last + 1) at = (at + 1) & s->mask;
        s->slots[at] = (uint32_t)gone + 1;
        s->entries[gone] = s->entries[last];
    }
    s->entries_len = last;
    for (size_t at = (hole + 1) & s->mask; s->slots[at]; at = (at + 1) & s->mask) {
        size_t home = s->entries[s->slots[at] - 1].tag & s->mask;
        if (((at - home) & s->mask) >= ((at - hole) & s->mask)) { s->slots[hole] = s->slots[at]; hole = at; }
    }
    s->slots[hole] = 0;
}

/* 0 a whole record, 1 damage, else the size it needs. */
static size_t check(const uint8_t *data, size_t len, size_t *size) {
    if (len < HEADER) return HEADER;
    if (checksum(data + 4, 12) != get32(data)) return 1;
    size_t key = get32(data + 4) & ~DELETED, value = get32(data + 8);
    if (!key || key > LONGEST_KEY || value > LONGEST_VALUE) return 1;
    *size = HEADER + key + value;
    if (len < *size) return *size;
    return checksum(data + HEADER, *size - HEADER) != get32(data + 12);
}
typedef struct { uint8_t *room; size_t start, end; int file; } Window;
static int reach(Window *w, size_t size) {
    while (w->end - w->start < size) {
        if (WINDOW - w->start < size) { memmove(w->room, w->room + w->start, w->end - w->start); w->end -= w->start; w->start = 0; }
        ssize_t got = read(w->file, w->room + w->end, WINDOW - w->end);
        if (got < 0) { if (errno == EINTR) continue; stop(2, "input read failed"); }
        if (!got) return 0;
        w->end += (size_t)got;
    }
    return 1;
}
static int blank(Window *w) {
    do {
        for (size_t at = w->start; at < w->end; ++at) if (w->room[at]) return 0;
        w->start = w->end;
    } while (reach(w, 1));
    return 1;
}
static Store scan(int file) {
    Window w = {calloc(WINDOW, 1), 0, 0, file}; Store s = {0}; size_t size = 0;
    s.slots = calloc(128, 4); s.mask = 127;
    if (!w.room || !s.slots) stop(2, "allocation failed");
    if (!reach(&w, MAGIC_SIZE) || memcmp(w.room, MAGIC, MAGIC_SIZE)) stop(2, "this file is not a store");
    w.start = s.whole = MAGIC_SIZE;
    for (;;) {
        const uint8_t *data = w.room + w.start;
        size_t needed = check(data, w.end - w.start, &size);
        if (!needed) {
            uint32_t first = get32(data + 4); size_t key = first & ~DELETED;
            if (first & DELETED) forget(&s, data + HEADER, key);
            else place(&s, data + HEADER, key, s.whole, get32(data + 8));
            w.start += size; s.whole += size;
        } else if (needed > 1) {
            if (reach(&w, needed)) continue;
            s.unfinished = w.end > w.start;
            break;
        } else {
            if (blank(&w)) s.unfinished = 1; else s.damaged = 1;
            break;
        }
    }
    free(w.room);
    return s;
}

static void read_whole(int file, uint8_t *into, size_t len, uint64_t at) {
    while (len) {
        ssize_t got = pread(file, into, len, (off_t)at);
        if (got < 0 && errno == EINTR) continue;
        if (got <= 0) stop(2, "input read failed");
        into += got; len -= (size_t)got; at += (uint64_t)got;
    }
}
static int write_all(int file, const uint8_t *data, size_t len) {
    while (len) {
        ssize_t wrote = write(file, data, len);
        if (wrote < 0 && errno == EINTR) continue;
        if (wrote <= 0) return -1;
        data += wrote; len -= (size_t)wrote;
    }
    return 0;
}
static int value_of(Store *s, int file, const uint8_t *key, size_t len, Bytes *out) {
    const Entry *e = lookup(s, key, len);
    if (!e) return 0;
    grow(out, e->value + 1);
    if (e->at >= s->whole) memcpy(out->data + out->len, s->held.data + (e->at - s->whole) + HEADER + len, e->value);
    else read_whole(file, out->data + out->len, e->value, e->at + HEADER + len);
    out->len += e->value;
    out->data[out->len++] = '\n';
    return 1;
}
static const char *flush(Store *s, int end) {
    if (!s->held.len) return 0;
    if (s->broken) return "file write failed";
    s->broken = 1;
    if (write_all(end, s->held.data, s->held.len)) return "file write failed";
    s->broken = 0; s->whole += s->held.len; s->held.len = 0;
    return 0;
}
static const char *add(Store *s, int end, const uint8_t *key, size_t len, const uint8_t *value, size_t value_len, uint32_t deleted) {
    size_t size = HEADER + len + value_len; uint64_t at = s->whole + s->held.len;
    if (at + size > LARGEST) return "a store has at most 64 MiB; compact it or delete some keys";
    grow(&s->held, size);
    uint8_t *made = s->held.data + s->held.len;
    memcpy(made + HEADER, key, len); memcpy(made + HEADER + len, value, value_len);
    put32(made + 4, (uint32_t)len | deleted); put32(made + 8, (uint32_t)value_len);
    put32(made + 12, checksum(made + HEADER, size - HEADER)); put32(made, checksum(made + 4, 12));
    s->held.len += size;
    if (deleted) forget(s, key, len); else place(s, key, len, at, (uint32_t)value_len);
    return s->held.len >= HELD ? flush(s, end) : 0;
}

/* A new file, synced and renamed over the old one. */
static void replace(const char *name, const uint8_t *data, size_t len) {
    char folder[4200], spare[sizeof folder + 16]; const char *slash = strrchr(name, '/'); int file = -1;
    size_t front = slash ? (size_t)(slash - name) + 1 : 0;
    if (front > 4095) stop(2, "invalid path");
    memcpy(folder, name, front); folder[front] = 0;
    for (int number = 0; number < 1000; ++number) {
        snprintf(spare, sizeof spare, "%s.crank-%03d.tmp", folder, number);
        file = open(spare, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0666);
        if (file >= 0 || errno != EEXIST) break;
    }
    if (file < 0) stop(2, strerror(errno));
    if (write_all(file, data, len) || fsync(file) || close(file) || rename(spare, name)) { unlink(spare); stop(2, "file write failed"); }
    int held = open(front ? folder : ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (held < 0 || fsync(held)) stop(2, "file sync failed");
    close(held);
}
static const Store *sorting;
static int by_key(const void *a, const void *b) {
    const Entry *x = a, *y = b; size_t len = x->key_len < y->key_len ? x->key_len : y->key_len;
    int order = memcmp(sorting->names.data + x->key, sorting->names.data + y->key, len);
    return order ? order : (x->key_len > y->key_len) - (x->key_len < y->key_len);
}
static void sort(Store *s) { sorting = s; if (s->entries_len) qsort(s->entries, s->entries_len, sizeof *s->entries, by_key); }
static void compact(Store *s, int file, const char *name) {
    size_t size = MAGIC_SIZE, to = MAGIC_SIZE;
    sort(s);
    for (size_t i = 0; i < s->entries_len; ++i) size += HEADER + s->entries[i].key_len + s->entries[i].value;
    uint8_t *whole = malloc(size);
    if (!whole) stop(2, "allocation failed");
    memcpy(whole, MAGIC, MAGIC_SIZE);
    for (size_t i = 0; i < s->entries_len; ++i) {
        size_t len = HEADER + s->entries[i].key_len + s->entries[i].value;
        read_whole(file, whole + to, len, s->entries[i].at);
        to += len;
    }
    replace(name, whole, size);
    free(whole);
}

static const char *key_error(const uint8_t *key, size_t len) {
    static const char bad[] = "a key is 1 to 255 bytes of UTF-8 without spaces and control characters";
    if (!len || len > LONGEST_KEY) return bad;
    for (size_t i = 0; i < len; ++i) if (key[i] <= ' ' || key[i] == 127) return bad;
    for (size_t i = 0; i < len;) {
        uint8_t c = key[i++]; int more = c < 0x80 ? 0 : c >= 0xC2 && c < 0xE0 ? 1 : c >= 0xE0 && c < 0xF0 ? 2 : c >= 0xF0 && c < 0xF5 ? 3 : -1;
        if (more < 0 || i + (size_t)more > len) return bad;
        if ((c == 0xE0 && key[i] < 0xA0) || (c == 0xED && key[i] > 0x9F) || (c == 0xF0 && key[i] < 0x90) || (c == 0xF4 && key[i] > 0x8F)) return bad;
        while (more--) if ((key[i++] & 0xC0) != 0x80) return bad;
    }
    return 0;
}
static void print(Bytes *out) { if (write_all(1, out->data, out->len)) stop(2, "output write failed"); out->len = 0; }
static const char *finish(Store *s, int end) { const char *why = flush(s, end); return why ? why : fsync(end) ? "file sync failed" : 0; }

static int batch(Store *s, int file, const char *name) {
    Bytes in = {0}, out = {0}; int missing = 0; uint64_t number = 0;
    int end = open(name, O_WRONLY | O_APPEND | O_CLOEXEC | O_NOFOLLOW);
    if (end < 0) stop(2, strerror(errno));
    for (;;) {
        grow(&in, 1 << 20);
        ssize_t got = read(0, in.data + in.len, in.capacity - in.len);
        if (got < 0 && errno == EINTR) continue;
        if (got < 0) stop(2, "input read failed");
        if (!got) break;
        in.len += (size_t)got;
    }
    for (size_t start = 0; start < in.len;) {
        const uint8_t *line = in.data + start, *newline = memchr(line, '\n', in.len - start), *key, *space;
        size_t len = newline ? (size_t)(newline - line) : in.len - start, key_len; const char *why = 0; int found = 1;
        start += len + 1; ++number;
        if (len >= 4 && !memcmp(line, "get ", 4)) {
            key = line + 4; key_len = len - 4; why = key_error(key, key_len);
            if (!why) found = value_of(s, file, key, key_len, &out);
        } else if (len >= 7 && !memcmp(line, "delete ", 7)) {
            key = line + 7; key_len = len - 7; why = key_error(key, key_len);
            if (!why && (found = lookup(s, key, key_len) != 0)) why = add(s, end, key, key_len, key, 0, DELETED);
        } else if (len >= 4 && !memcmp(line, "set ", 4) && (space = memchr(line + 4, ' ', len - 4))) {
            key = line + 4; key_len = (size_t)(space - key); why = key_error(key, key_len);
            size_t value_len = len - 5 - key_len;
            if (!why && value_len > LONGEST_VALUE) why = "a value is at most 1048576 bytes";
            if (!why) why = add(s, end, key, key_len, space + 1, value_len, 0);
        } else why = "a line is: get KEY, set KEY VALUE or delete KEY";
        if (why) {
            finish(s, end); print(&out);
            fprintf(stderr, "kv: line %llu: %s\n", (unsigned long long)number, why);
            fprintf(stderr, "kv: the batch stopped there; what came before that line is kept\n");
            return 2;
        }
        if (!found) { missing = 1; fprintf(stderr, "kv: line %llu: no such key\n", (unsigned long long)number); }
        if (out.len >= HELD) print(&out);
    }
    const char *why = finish(s, end);
    if (why) stop(2, why);
    print(&out);
    close(end);
    return missing;
}

static char lock[4200];
static void unlock(void) { unlink(lock); }

int main(int argc, char **argv) {
    static const char usage[] = "usage: kv FILE get KEY | set KEY VALUE | delete KEY | list | compact | batch";
    if (argc < 3) stop(2, usage);
    const char *name = argv[1], *verb = argv[2], *why = 0; int file, status = 0;
    int get = argc == 4 && !strcmp(verb, "get"), delete = argc == 4 && !strcmp(verb, "delete"), set = argc == 5 && !strcmp(verb, "set");
    int list = argc == 3 && !strcmp(verb, "list"), tidy = argc == 3 && !strcmp(verb, "compact"), many = argc == 3 && !strcmp(verb, "batch");
    if (!get && !delete && !set && !list && !tidy && !many) stop(2, usage);
    const uint8_t *key = (const uint8_t *)argv[3]; size_t key_len = get || delete || set ? strlen(argv[3]) : 0;
    if ((get || delete || set) && (why = key_error(key, key_len))) stop(2, why);
    if (set && strlen(argv[4]) > LONGEST_VALUE) stop(2, "a value is at most 1048576 bytes");
    if (strlen(name) > 4095) stop(2, "invalid path");
    make_rows();
    if (!get && !list) {
        snprintf(lock, sizeof lock, "%s.lock", name);
        int made = open(lock, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0666);
        if (made < 0) stop(2, errno == EEXIST ? "another kv is writing to this store, or one was stopped; delete the .lock file if none is running" : strerror(errno));
        close(made);
        atexit(unlock);
    }
    for (;;) {
        file = open(name, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
        if (file < 0 && errno == ENOENT && (set || many)) { replace(name, (const uint8_t *)MAGIC, MAGIC_SIZE); continue; }
        if (file < 0) stop(2, errno == ENOENT ? "no such file or directory" : strerror(errno));
        Store s = scan(file); Bytes out = {0};
        if (s.damaged) stop(2, "the store is damaged; nothing was changed");
        if (s.unfinished && !get && !list) {
            uint8_t *whole = malloc(s.whole);
            if (!whole) stop(2, "allocation failed");
            read_whole(file, whole, s.whole, 0); replace(name, whole, s.whole); close(file);
            fprintf(stderr, "kv: dropped an unfinished write at the end of the store\n");
            continue;
        }
        if (get) { if (!value_of(&s, file, key, key_len, &out)) stop(1, "no such key"); print(&out); }
        else if (list) {
            sort(&s);
            for (size_t i = 0; i < s.entries_len; ++i) { append(&out, s.names.data + s.entries[i].key, s.entries[i].key_len); append(&out, "\n", 1); if (out.len >= HELD) print(&out); }
            print(&out);
        } else if (tidy) compact(&s, file, name);
        else if (many) status = batch(&s, file, name);
        else {
            if (delete && !lookup(&s, key, key_len)) stop(1, "no such key");
            int end = open(name, O_WRONLY | O_APPEND | O_CLOEXEC | O_NOFOLLOW);
            if (end < 0) stop(2, strerror(errno));
            why = add(&s, end, key, key_len, (const uint8_t *)(set ? argv[4] : ""), set ? strlen(argv[4]) : 0, delete ? DELETED : 0);
            if (!why) why = finish(&s, end);
            if (why) stop(2, why);
        }
        return status;
    }
}
