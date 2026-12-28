/* One entry at a time. Key 2 simulates a flush error after consumption.
 * Static slots let the fixture detect duplicate releases deterministically. */
#include <stdint.h>
#include <stdlib.h>

struct archive_t { int live; };
struct entry_t { struct archive_t *owner; int32_t key; };
static struct archive_t archive;
static struct entry_t entry;
static int32_t trace;
static int unavailable;

void deny_next_open(void) {
    unavailable = 1;
}

struct archive_t *archive_new(void) {
    if (unavailable) {
        unavailable = 0;
        return NULL;
    }
    if (archive.live) return NULL;
    archive.live = 1;
    trace = trace * 10 + 1;
    return &archive;
}

struct entry_t *entry_begin(struct archive_t *owner, int32_t key) {
    if (owner != &archive || !archive.live) abort();
    if (key < 0 || entry.owner) return NULL;
    entry.owner = owner;
    entry.key = key;
    trace = trace * 10 + 2;
    return &entry;
}

static void check_entry(struct entry_t *item) {
    if (item != &entry || entry.owner != &archive || !archive.live) abort();
}

int32_t entry_write(struct entry_t *item, int32_t value) {
    check_entry(item);
    trace = trace * 10 + 3;
    return value < 0;
}

int32_t entry_end(struct entry_t *item) {
    check_entry(item);
    int32_t failed = item->key == 2;
    entry.owner = NULL;
    trace = trace * 10 + 4;
    return failed;
}

void archive_release(struct archive_t *owner) {
    if (owner != &archive || !archive.live || entry.owner) abort();
    archive.live = 0;
    trace = trace * 10 + 5;
}

int32_t take_trace(void) {
    if (archive.live || entry.owner) abort();
    int32_t result = trace;
    trace = 0;
    return result;
}
