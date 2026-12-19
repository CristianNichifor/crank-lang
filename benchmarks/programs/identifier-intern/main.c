// C port of examples/identifier-intern.crk: the same open-addressing interner
// (dense u32 ids, cached 64-bit hashes, linear probing at most half full) with
// a byte-wise multiply-mix hash. Reads stdin, prints the same line.
#include <stdint.h>
#include <stdio.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif
#include <stdlib.h>
#include <string.h>

typedef struct {
    unsigned char *bytes; size_t nbytes, capbytes;
    size_t *ends; uint64_t *hashes; size_t count, cap;
    uint32_t *slots; size_t nslots;
} Interner;

static void *grow(void *p, size_t n) {
    void *q = realloc(p, n);
    if (!q) { fputs("error\n", stdout); exit(1); }
    return q;
}

static uint64_t mix(uint64_t h, uint64_t w) {
    uint64_t x = (h ^ w) * 11400714819323198485ull;
    return x ^ (x >> 32);
}

static uint64_t hash(const unsigned char *p, size_t n) {
    uint64_t h = 2611923443488327891ull ^ n;
    for (size_t i = 0; i < n; i++) h = mix(h, p[i]);
    return mix(h, 0);
}

static size_t start_of(const Interner *t, size_t id) { return id ? t->ends[id - 1] : 0; }

static void rehash(Interner *t) {
    size_t n = t->nslots * 2;
    t->slots = grow(t->slots, n * sizeof *t->slots);
    memset(t->slots, 0, n * sizeof *t->slots);
    t->nslots = n;
    for (size_t id = 0; id < t->count; id++) {
        size_t at = t->hashes[id] & (n - 1);
        while (t->slots[at]) at = (at + 1) & (n - 1);
        t->slots[at] = (uint32_t)(id + 1);
    }
}

static uint32_t intern(Interner *t, const unsigned char *p, size_t n) {
    uint64_t h = hash(p, n);
    size_t mask = t->nslots - 1, at = h & mask;
    while (t->slots[at]) {
        size_t id = t->slots[at] - 1, s = start_of(t, id);
        if (t->hashes[id] == h && t->ends[id] - s == n && memcmp(t->bytes + s, p, n) == 0) return (uint32_t)id;
        at = (at + 1) & mask;
    }
    if (t->nbytes + n > t->capbytes) {
        t->capbytes = t->capbytes * 2 > t->nbytes + n ? t->capbytes * 2 : t->nbytes + n;
        t->bytes = grow(t->bytes, t->capbytes);
    }
    if (t->count == t->cap) {
        t->cap *= 2;
        t->ends = grow(t->ends, t->cap * sizeof *t->ends);
        t->hashes = grow(t->hashes, t->cap * sizeof *t->hashes);
    }
    memcpy(t->bytes + t->nbytes, p, n);
    t->nbytes += n;
    size_t id = t->count++;
    t->hashes[id] = h;
    t->ends[id] = t->nbytes;
    t->slots[at] = (uint32_t)(id + 1);
    if (t->count * 2 > t->nslots) rehash(t);
    return (uint32_t)id;
}

static int letter(int c) { return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c == '_'; }
static int digit(int c) { return c >= '0' && c <= '9'; }

int main(void) {
#ifdef _WIN32
    if (_setmode(_fileno(stdin), _O_BINARY) < 0 || _setmode(_fileno(stdout), _O_BINARY) < 0) return 1;
#endif
    size_t len = 0, cap = 1 << 16, got;
    unsigned char *data = grow(NULL, cap);
    while ((got = fread(data + len, 1, cap - len, stdin)) > 0) {
        len += got;
        if (len == cap) data = grow(data, cap *= 2);
    }
    Interner t = {0};
    t.capbytes = 8192; t.bytes = grow(NULL, t.capbytes);
    t.cap = 1024; t.ends = grow(NULL, t.cap * sizeof *t.ends); t.hashes = grow(NULL, t.cap * sizeof *t.hashes);
    t.nslots = 2048; t.slots = calloc(t.nslots, sizeof *t.slots);
    uint64_t identifiers = 0, checksum = 0, total = 0;
    for (size_t pos = 0; pos < len;) {
        int c = data[pos];
        if (letter(c)) {
            size_t start = pos++;
            while (pos < len && (letter(data[pos]) || digit(data[pos]))) pos++;
            checksum += intern(&t, data + start, pos - start);
            identifiers++;
        } else {
            if (!((c >= 32 && c <= 126) || c == 9 || c == 10 || c == 13)) { fputs("error\n", stdout); return 1; }
            pos++;
        }
    }
    for (size_t id = 0; id < t.count; id++) total += t.ends[id] - start_of(&t, id);
    printf("identifiers %llu distinct %zu bytes %llu checksum %llu\n", (unsigned long long)identifiers, t.count,
           (unsigned long long)total, (unsigned long long)checksum);
    return 0;
}
