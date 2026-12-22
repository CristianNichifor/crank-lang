/* kv: the C port of applications/kv, a key-value store in one file.
 *
 * The same file format, limits, messages and exit codes as the Crank program, and
 * the same plan for memory: a window of WINDOW bytes for the scan, a buffer of
 * waiting records that is given back and taken anew after each write, a scratch
 * block that a get reads its value into and that is empty again after each line,
 * one block of the exact size for the sorted keys, and the heap for the index.
 *
 * What is not the same:
 * - The index is an open-addressing table with FNV-1a and linear probing; the
 *   Crank program uses core:map. The names of deleted keys stay until the exit.
 * - The keys are sorted by qsort; the Crank program uses core:sort_by.
 * - Buffers grow to twice their size; standard input is read in blocks from 64 KiB.
 * - A complaint is one write to standard error, not one per part.
 * - Open refuses links at the final name (O_NOFOLLOW or a reparse point check);
 *   core:dir refuses a link at every name. The spare file of a replacement gets
 *   the first free number from 0, not one from a hash of the name and the bytes.
 * - Paths are checked by hand for the cases of core:path; a failure of the system
 *   that core:fs has no name for gives the same message of the operation.
 * - Windows and POSIX hosts; the Crank program also runs as WebAssembly.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <io.h>
#ifndef __MINGW32__
typedef SSIZE_T ssize_t;
#endif
#define read _read
#define write _write
#define close _close
#define unlink _unlink
#define fsync _commit

/* Open the final component itself and reject reparse points. */
static int store_open(const char *name, int flags, int mode) {
    (void)mode;
    DWORD access = flags & O_WRONLY ? GENERIC_WRITE : GENERIC_READ;
    DWORD create = flags & O_EXCL ? CREATE_NEW : flags & O_CREAT ? OPEN_ALWAYS : OPEN_EXISTING;
    HANDLE h = CreateFileA(name, access, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           NULL, create, FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    if (h == INVALID_HANDLE_VALUE) {
        switch (GetLastError()) {
        case ERROR_FILE_EXISTS: case ERROR_ALREADY_EXISTS: errno = EEXIST; break;
        case ERROR_FILE_NOT_FOUND: case ERROR_PATH_NOT_FOUND: errno = ENOENT; break;
        default: errno = EACCES; break;
        }
        return -1;
    }
    BY_HANDLE_FILE_INFORMATION info;
    if (!GetFileInformationByHandle(h, &info) || (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT)) {
        CloseHandle(h);
        errno = ELOOP;
        return -1;
    }
    int fd = _open_osfhandle((intptr_t)h, (flags & (O_APPEND | O_WRONLY)) | _O_BINARY | _O_NOINHERIT);
    if (fd < 0) CloseHandle(h);
    return fd;
}

/* This single-threaded port scans a file before any positioned reads.
 * Each such read sets its own offset and the scan never resumes. */
static int read_at(int fd, void *data, size_t count, uint64_t offset) {
    if (_lseeki64(fd, offset, SEEK_SET) < 0) return -1;
    return _read(fd, data, (unsigned)count);
}
#else
#include <unistd.h>
#define store_open(name, flags, mode) open(name, (flags) | O_NOFOLLOW | O_CLOEXEC, mode)
#define read_at pread
#endif

#define MAGIC "crank-kv 1\n"
#define MAGIC_LEN 11
#define HEADER 16
#define LONGEST_KEY 255
#define LONGEST_VALUE 1048576
#define DELETED 0x80000000u
#define LENGTH 0x7FFFFFFFu
#define LARGEST 67108864ull
#define WINDOW 1179648
#define HELD 65536
#define OUTPUT_BYTES 65536
#define SCRATCH_BYTES (LONGEST_VALUE + 4096)
#define CARVE 16

static const char USAGE[] = "usage: kv FILE get KEY | set KEY VALUE | delete KEY | list | compact | batch";
static const char BAD_LINE[] = "a line is: get KEY, set KEY VALUE or delete KEY";
static const char BAD_KEY[] = "a key is 1 to 255 bytes of UTF-8 without spaces and control characters";
static const char VALUE_TOO_LONG[] = "a value is at most 1048576 bytes";
static const char NOT_A_STORE[] = "this file is not a store";
static const char DAMAGED[] = "the store is damaged; nothing was changed";
static const char STORE_FULL[] = "a store has at most 64 MiB; compact it or delete some keys";
static const char LOCKED[] = "another kv is writing to this store, or one was stopped; delete the .lock file if none is running";
static const char NO_SUCH_KEY[] = "no such key";
static const char BATCH_STOPPED[] = "the batch stopped there; what came before that line is kept";
static const char NOT_FOUND[] = "no such file or directory";
static const char ALREADY_EXISTS[] = "file already exists";
static const char NO_MEMORY[] = "allocation failed";
static const char OPEN_FAILED[] = "file open failed";
static const char READ_FAILED[] = "input read failed";
static const char WRITE_FAILED[] = "file write failed";
static const char SYNC_FAILED[] = "file sync failed";
static const char RENAME_FAILED[] = "rename failed";
static const char PATH_ESCAPES[] = "path escapes directory";
static const char INVALID_SEGMENT[] = "invalid path segment";

/* The message of a failed call of the system, or that of the operation. */
static const char *cause(const char *otherwise) {
    switch (errno) {
    case ENOENT: return NOT_FOUND;
    case EACCES: case EPERM: case EROFS: return "permission denied";
    case EEXIST: return ALREADY_EXISTS;
    case EISDIR: return "path is a directory";
    case ENOTDIR: return "path is not a directory";
    case ELOOP: return "path crosses a symbolic link";
    default: return otherwise;
    }
}

struct bytes { uint8_t *at; size_t len, cap; };

static const char *reserve(struct bytes *b, size_t cap) {
    b->at = malloc(cap ? cap : 1);
    b->len = 0;
    b->cap = cap;
    return b->at ? 0 : NO_MEMORY;
}

static const char *append(struct bytes *b, const void *from, size_t n) {
    if (b->cap - b->len < n) {
        size_t cap = (b->len + n) * 2;
        uint8_t *grown = realloc(b->at, cap);
        if (!grown) return NO_MEMORY;
        b->at = grown;
        b->cap = cap;
    }
    memcpy(b->at + b->len, from, n);
    b->len += n;
    return 0;
}

static const char *write_all(int fd, const uint8_t *from, size_t n) {
    while (n) {
        ssize_t done = write(fd, from, n);
        if (done < 0) { if (errno == EINTR) continue; return WRITE_FAILED; }
        from += done;
        n -= (size_t)done;
    }
    return 0;
}

static void complain(uint64_t line, const char *why) {
    char text[512];
    int n = line ? snprintf(text, sizeof text, "kv: line %llu: %s\n", (unsigned long long)line, why)
                 : snprintf(text, sizeof text, "kv: %s\n", why);
    write_all(2, (const uint8_t *)text, (size_t)n);
}

/* CRC-32 as in gzip, eight bytes at a time; row n is for a byte that n zero bytes follow. */
static uint32_t rows[2048];

static void new_tables(void) {
    for (uint32_t at = 0; at < 256; at++) {
        uint32_t value = at;
        for (int bit = 0; bit < 8; bit++) value = value & 1 ? value >> 1 ^ 0xEDB88320u : value >> 1;
        rows[at] = value;
    }
    for (int at = 256; at < 2048; at++) rows[at] = rows[at - 256] >> 8 ^ rows[rows[at - 256] & 255];
}

static uint32_t read_u32(const uint8_t *from) {
    return (uint32_t)from[0] | (uint32_t)from[1] << 8 | (uint32_t)from[2] << 16 | (uint32_t)from[3] << 24;
}

static void write_u32(uint8_t *to, uint32_t value) {
    to[0] = (uint8_t)value; to[1] = (uint8_t)(value >> 8); to[2] = (uint8_t)(value >> 16); to[3] = (uint8_t)(value >> 24);
}

static uint32_t checksum(const uint8_t *data, size_t len) {
    uint32_t sum = 0xFFFFFFFFu;
    size_t at = 0;
    while (len - at >= 8) {
        uint64_t word = ((uint64_t)read_u32(data + at) | (uint64_t)read_u32(data + at + 4) << 32) ^ sum;
        sum = rows[1792 + (word & 255)] ^ rows[1536 + (word >> 8 & 255)] ^ rows[1280 + (word >> 16 & 255)]
            ^ rows[1024 + (word >> 24 & 255)] ^ rows[768 + (word >> 32 & 255)] ^ rows[512 + (word >> 40 & 255)]
            ^ rows[256 + (word >> 48 & 255)] ^ rows[word >> 56];
        at += 8;
    }
    for (; at < len; at++) sum = sum >> 8 ^ rows[(sum ^ data[at]) & 255];
    return sum ^ 0xFFFFFFFFu;
}

/* What data, which starts with a record or a part of one, holds. */
enum found { RECORD, INCOMPLETE_RECORD, BAD };
struct header { size_t key, value, need; int deleted; };

static enum found record_read(const uint8_t *data, size_t len, struct header *h) {
    if (len < HEADER) { h->need = HEADER; return INCOMPLETE_RECORD; }
    if (checksum(data + 4, HEADER - 4) != read_u32(data)) return BAD;
    uint32_t first = read_u32(data + 4);
    h->key = first & LENGTH;
    h->value = read_u32(data + 8);
    if (h->key == 0 || h->key > LONGEST_KEY || h->value > LONGEST_VALUE) return BAD;
    size_t size = HEADER + h->key + h->value;
    if (len < size) { h->need = size; return INCOMPLETE_RECORD; }
    if (checksum(data + HEADER, size - HEADER) != read_u32(data + 12)) return BAD;
    h->deleted = (first & DELETED) != 0;
    return RECORD;
}

static const char *record_write(struct bytes *out, const uint8_t *key, size_t key_len, const uint8_t *value, size_t value_len, int deleted) {
    static const uint8_t zeros[HEADER];
    size_t size = HEADER + key_len + value_len, start = out->len;
    const char *why;
    if ((why = append(out, zeros, HEADER)) || (why = append(out, key, key_len)) || (why = append(out, value, value_len))) return why;
    uint8_t *made = out->at + start;
    write_u32(made + 4, (uint32_t)key_len | (deleted ? DELETED : 0));
    write_u32(made + 8, (uint32_t)value_len);
    write_u32(made + 12, checksum(made + HEADER, size - HEADER));
    write_u32(made, checksum(made + 4, HEADER - 4));
    return 0;
}

/* The index: where the record of each key starts and how long its value is. */
struct entry { uint64_t hash, at; uint32_t name, value; uint16_t length; uint8_t state; };
enum { EMPTY, USED, REMOVED };
struct map { struct entry *slots; size_t size, used, filled; struct bytes names; };

static uint64_t hash_of(const uint8_t *key, size_t len) {
    uint64_t hash = 14695981039346656037ull;
    for (size_t at = 0; at < len; at++) hash = (hash ^ key[at]) * 1099511628211ull;
    return hash;
}

static struct entry *map_find(const struct map *map, const uint8_t *key, size_t len, uint64_t hash) {
    for (size_t at = hash & (map->size - 1);; at = (at + 1) & (map->size - 1)) {
        struct entry *slot = &map->slots[at];
        if (slot->state == EMPTY) return 0;
        if (slot->state == USED && slot->hash == hash && slot->length == len && !memcmp(map->names.at + slot->name, key, len)) return slot;
    }
}

static const char *map_resize(struct map *map, size_t size) {
    struct entry *old = map->slots;
    size_t old_size = map->size;
    map->slots = calloc(size, sizeof *old);
    if (!map->slots) { map->slots = old; return NO_MEMORY; }
    map->size = size;
    map->filled = map->used;
    for (size_t from = 0; from < old_size; from++) {
        if (old[from].state != USED) continue;
        size_t at = old[from].hash & (size - 1);
        while (map->slots[at].state != EMPTY) at = (at + 1) & (size - 1);
        map->slots[at] = old[from];
    }
    free(old);
    return 0;
}

static const char *map_set(struct map *map, const uint8_t *key, size_t len, uint64_t at, uint32_t value) {
    uint64_t hash = hash_of(key, len);
    struct entry *slot = map_find(map, key, len, hash);
    const char *why;
    if (slot) { slot->at = at; slot->value = value; return 0; }
    if ((map->filled + 1) * 10 > map->size * 7 && (why = map_resize(map, map->used * 10 > map->size * 3 ? map->size * 2 : map->size))) return why;
    size_t name = map->names.len;
    if ((why = append(&map->names, key, len))) return why;
    size_t place = hash & (map->size - 1);
    while (map->slots[place].state != EMPTY) place = (place + 1) & (map->size - 1);
    map->slots[place] = (struct entry){ hash, at, (uint32_t)name, value, (uint16_t)len, USED };
    map->used++;
    map->filled++;
    return 0;
}

static void map_remove(struct map *map, const uint8_t *key, size_t len) {
    struct entry *slot = map_find(map, key, len, hash_of(key, len));
    if (slot) { slot->state = REMOVED; map->used--; }
}

struct store {
    struct map places;
    uint64_t whole;       /* the bytes of the whole records in the file */
    int unfinished, damaged, broken;
    struct bytes held;    /* records that come after whole and are not in the file yet */
};

struct window { uint8_t *room; size_t start, end; };

/* 1 when the window has so many bytes, 0 at the end of the file, -1 when a read fails. */
static int reach(struct window *w, int fd, size_t size) {
    while (w->end - w->start < size) {
        if (WINDOW - w->start < size) {
            memmove(w->room, w->room + w->start, w->end - w->start);
            w->end -= w->start;
            w->start = 0;
        }
        ssize_t got = read(fd, w->room + w->end, WINDOW - w->end);
        if (got < 0) { if (errno == EINTR) continue; return -1; }
        if (got == 0) return 0;
        w->end += (size_t)got;
    }
    return 1;
}

/* Whether there are only zeros to the end of the file. */
static int blank(struct window *w, int fd) {
    for (;;) {
        for (size_t at = w->start; at < w->end; at++) if (w->room[at]) return 0;
        w->start = w->end;
        int more = reach(w, fd, 1);
        if (more <= 0) return more ? -1 : 1;
    }
}

static const char *scan(struct store *store, int fd) {
    struct window w = { calloc(WINDOW, 1), 0, 0 };
    const char *why;
    int got;
    if (!w.room) return NO_MEMORY;
    if ((got = reach(&w, fd, MAGIC_LEN)) < 0) return READ_FAILED;
    if (!got || memcmp(w.room, MAGIC, MAGIC_LEN)) return NOT_A_STORE;
    w.start = MAGIC_LEN;
    memset(store, 0, sizeof *store);
    store->places.size = 128;
    store->places.slots = calloc(128, sizeof(struct entry));
    if (!store->places.slots || reserve(&store->places.names, 0) || reserve(&store->held, 0)) return NO_MEMORY;
    store->whole = MAGIC_LEN;
    for (;;) {
        struct header h;
        enum found found = record_read(w.room + w.start, w.end - w.start, &h);
        if (found == RECORD) {
            const uint8_t *key = w.room + w.start + HEADER;
            if (h.deleted) map_remove(&store->places, key, h.key);
            else if ((why = map_set(&store->places, key, h.key, store->whole, (uint32_t)h.value))) return why;
            size_t size = HEADER + h.key + h.value;
            w.start += size;
            store->whole += size;
        } else if (found == INCOMPLETE_RECORD) {
            if ((got = reach(&w, fd, h.need)) < 0) return READ_FAILED;
            if (got) continue;
            store->unfinished = w.end > w.start;
            break;
        } else {
            if ((got = blank(&w, fd)) < 0) return READ_FAILED;
            if (got) store->unfinished = 1; else store->damaged = 1;
            break;
        }
    }
    free(w.room);
    return 0;
}

static const char *read_whole(int fd, uint8_t *into, size_t len, uint64_t at) {
    size_t done = 0;
    while (done < len) {
        ssize_t got = read_at(fd, into + done, len - done, at + done);
        if (got < 0 && errno == EINTR) continue;
        if (got <= 0) return READ_FAILED;
        done += (size_t)got;
    }
    return 0;
}

/* A block that gives room from its start and takes all of it back at once. */
struct arena { uint8_t *room; size_t used, size; };

static const char *arena_new(struct arena *arena, size_t size) {
    arena->room = malloc(size);
    arena->used = 0;
    arena->size = size;
    return arena->room ? 0 : NO_MEMORY;
}

static uint8_t *carve(struct arena *arena, size_t bytes) {
    size_t size = CARVE + (bytes + CARVE - 1) / CARVE * CARVE;
    if (arena->size - arena->used < size) return 0;
    uint8_t *block = arena->room + arena->used + CARVE;
    arena->used += size;
    return block;
}

/* Append the value of key to out; *there tells whether there is one. */
static const char *store_get(const struct store *store, int fd, struct arena *space, const uint8_t *key, size_t len, struct bytes *out, int *there) {
    const struct entry *place = map_find(&store->places, key, len, hash_of(key, len));
    const char *why;
    *there = place != 0;
    if (!place) return 0;
    size_t skipped = HEADER + len, length = place->value;
    if (place->at >= store->whole) return append(out, store->held.at + (place->at - store->whole) + skipped, length);
    uint8_t *value = carve(space, length);
    if (!value) return NO_MEMORY;
    memset(value, 0, length);
    if ((why = read_whole(fd, value, length, place->at + skipped))) return why;
    return append(out, value, length);
}

static const char *store_flush(struct store *store, int end) {
    const char *why;
    if (store->held.len == 0) return 0;
    if (store->broken) return WRITE_FAILED;
    store->broken = 1;
    if ((why = write_all(end, store->held.at, store->held.len))) return why;
    store->broken = 0;
    store->whole += store->held.len;
    free(store->held.at);
    return reserve(&store->held, HELD * 2);
}

static const char *store_add(struct store *store, const uint8_t *key, size_t key_len, const uint8_t *value, size_t value_len, int deleted) {
    size_t size = HEADER + key_len + value_len;
    if (store->whole + store->held.len + size > LARGEST) return STORE_FULL;
    return record_write(&store->held, key, key_len, value, value_len, deleted);
}

static const char *store_set(struct store *store, int end, const uint8_t *key, size_t key_len, const uint8_t *value, size_t value_len) {
    uint64_t at = store->whole + store->held.len;
    const char *why;
    if ((why = store_add(store, key, key_len, value, value_len, 0))) return why;
    if ((why = map_set(&store->places, key, key_len, at, (uint32_t)value_len))) return why;
    return store->held.len >= HELD ? store_flush(store, end) : 0;
}

static const char *store_delete(struct store *store, int end, const uint8_t *key, size_t key_len) {
    const char *why;
    if ((why = store_add(store, key, key_len, 0, 0, 1))) return why;
    map_remove(&store->places, key, key_len);
    return store->held.len >= HELD ? store_flush(store, end) : 0;
}

static int store_has(const struct store *store, const uint8_t *key, size_t len) {
    return map_find(&store->places, key, len, hash_of(key, len)) != 0;
}

static const char *finish(struct store *store, int end) {
    const char *why = store_flush(store, end);
    if (why) return why;
    return fsync(end) ? SYNC_FAILED : 0;
}

/* One key in names[start..end] and where its record is. */
struct row { size_t start, end; uint64_t at; uint32_t value; };
struct keys { uint8_t *names; struct row *rows; size_t count; };

static const uint8_t *sorting;

static int precedes(const void *left, const void *right) {
    const struct row *a = left, *b = right;
    size_t a_len = a->end - a->start, b_len = b->end - b->start;
    int order = memcmp(sorting + a->start, sorting + b->start, a_len < b_len ? a_len : b_len);
    return order ? order : (a_len > b_len) - (a_len < b_len);
}

/* All keys in the order of their bytes, in one block of the exact size. */
static const char *keys_of(const struct store *store, struct keys *all) {
    const struct map *map = &store->places;
    size_t names = 0;
    for (size_t at = 0; at < map->size; at++) if (map->slots[at].state == USED) names += map->slots[at].length;
    struct arena space;
    if (arena_new(&space, 2 * CARVE + (names + CARVE - 1) / CARVE * CARVE + map->used * sizeof(struct row))) return NO_MEMORY;
    all->names = carve(&space, names);
    all->rows = (struct row *)carve(&space, map->used * sizeof(struct row));
    all->count = 0;
    names = 0;
    for (size_t at = 0; at < map->size; at++) {
        const struct entry *slot = &map->slots[at];
        if (slot->state != USED) continue;
        memcpy(all->names + names, map->names.at + slot->name, slot->length);
        all->rows[all->count++] = (struct row){ names, names + slot->length, slot->at, slot->value };
        names += slot->length;
    }
    sorting = all->names;
    qsort(all->rows, all->count, sizeof(struct row), precedes);
    return 0;
}

/* Put a new file with these bytes in the place of name: all of them or the old file. */
static const char *replace_file(const char *name, const uint8_t *bytes, size_t len) {
    int mode = 0666;
#ifndef _WIN32
    struct stat old;
    int exists = !lstat(name, &old);
    if (!exists && errno != ENOENT) return cause(OPEN_FAILED);
    if (exists) mode = old.st_mode & 07777;
#endif
    const char *slash = strrchr(name, '/');
    size_t folder = slash ? (size_t)(slash - name) + 1 : 0;
    char *spare = malloc(folder + 20), *above = malloc(folder + 2);
    if (!spare || !above) return NO_MEMORY;
    memcpy(above, name, folder);
    strcpy(above + folder, folder ? "" : ".");
    int fd = -1;
    for (unsigned number = 0; fd < 0; number++) {
        memcpy(spare, name, folder);
        snprintf(spare + folder, 20, ".crank-%08x.tmp", number);
        fd = store_open(spare, O_WRONLY | O_CREAT | O_EXCL, mode);
        if (fd < 0 && errno != EEXIST) return cause(OPEN_FAILED);
    }
    const char *why = 0;
#ifndef _WIN32
    if (exists && fchmod(fd, mode)) why = cause(OPEN_FAILED);
#endif
    if (!why) why = write_all(fd, bytes, len);
    if (!why && fsync(fd)) why = SYNC_FAILED;
    if (close(fd) && !why) why = "file close failed";
#ifdef _WIN32
    if (!why && !MoveFileExA(spare, name, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) why = RENAME_FAILED;
#else
    if (!why && rename(spare, name)) why = cause(RENAME_FAILED);
#endif
    if (why) { unlink(spare); return why; }
#ifndef _WIN32
    int names = open(above, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (names >= 0) {
        if (fsync(names)) why = SYNC_FAILED;
        close(names);
    }
#endif
    free(spare);
    free(above);
    return why;
}

/* Build a replacement with one record for each key, sorted by key. */
static const char *compact(const struct store *store, int fd, struct bytes *image) {
    struct keys all;
    const char *why = keys_of(store, &all);
    if (why) return why;
    size_t size = MAGIC_LEN;
    for (size_t at = 0; at < all.count; at++) size += HEADER + (all.rows[at].end - all.rows[at].start) + all.rows[at].value;
    uint8_t *whole = calloc(size, 1);
    if (!whole) return NO_MEMORY;
    memcpy(whole, MAGIC, MAGIC_LEN);
    size_t to = MAGIC_LEN;
    for (size_t at = 0; at < all.count; at++) {
        size_t next = to + HEADER + (all.rows[at].end - all.rows[at].start) + all.rows[at].value;
        if ((why = read_whole(fd, whole + to, next - to, all.rows[at].at))) return why;
        to = next;
    }
    *image = (struct bytes){whole, size, size};
    return 0;
}

/* Copy the store without the unfinished record at its end. */
static const char *repair(const struct store *store, int fd, struct bytes *image) {
    uint8_t *whole = calloc(store->whole, 1);
    const char *why;
    if (!whole) return NO_MEMORY;
    if ((why = read_whole(fd, whole, store->whole, 0))) return why;
    *image = (struct bytes){whole, store->whole, store->whole};
    return 0;
}

static int valid_utf8(const uint8_t *text, size_t len) {
    for (size_t at = 0; at < len;) {
        uint8_t lead = text[at];
        size_t more;
        uint32_t point, least;
        if (lead < 0x80) { at++; continue; }
        if (lead >= 0xC2 && lead <= 0xDF) { more = 1; point = lead & 0x1F; least = 0x80; }
        else if (lead >= 0xE0 && lead <= 0xEF) { more = 2; point = lead & 0x0F; least = 0x800; }
        else if (lead >= 0xF0 && lead <= 0xF4) { more = 3; point = lead & 0x07; least = 0x10000; }
        else return 0;
        if (len - at <= more) return 0;
        for (size_t next = 1; next <= more; next++) {
            if ((text[at + next] & 0xC0) != 0x80) return 0;
            point = point << 6 | (text[at + next] & 0x3F);
        }
        if (point < least || point > 0x10FFFF || (point >= 0xD800 && point <= 0xDFFF)) return 0;
        at += more + 1;
    }
    return 1;
}

static const char *check_key(const uint8_t *key, size_t len) {
    if (len == 0 || len > LONGEST_KEY) return BAD_KEY;
    for (size_t at = 0; at < len; at++) if (key[at] <= ' ' || key[at] == 127) return BAD_KEY;
    return valid_utf8(key, len) ? 0 : BAD_KEY;
}

/* Views of the arguments or of the line. */
enum verb { GET, SET, ERASE, LIST, COMPACT, BATCH };
struct command { enum verb verb; const uint8_t *key, *value; size_t key_len, value_len; };

static const char *check(struct command *command) {
    const char *why = check_key(command->key, command->key_len);
    if (why) return why;
    return command->verb == SET && command->value_len > LONGEST_VALUE ? VALUE_TOO_LONG : 0;
}

static const char *from_arguments(int count, char **words, struct command *command) {
    if (count < 2) return USAGE;
    const char *verb = words[1];
    if (count == 2) {
        if (!strcmp(verb, "list")) command->verb = LIST;
        else if (!strcmp(verb, "compact")) command->verb = COMPACT;
        else if (!strcmp(verb, "batch")) command->verb = BATCH;
        else return USAGE;
        return 0;
    }
    command->key = (const uint8_t *)words[2];
    command->key_len = strlen(words[2]);
    if (count == 3) {
        if (!strcmp(verb, "get")) command->verb = GET;
        else if (!strcmp(verb, "delete")) command->verb = ERASE;
        else return USAGE;
        return check(command);
    }
    if (count != 4 || strcmp(verb, "set")) return USAGE;
    command->verb = SET;
    command->value = (const uint8_t *)words[3];
    command->value_len = strlen(words[3]);
    return check(command);
}

static const char *from_line(const uint8_t *line, size_t len, struct command *command) {
    if (len >= 4 && !memcmp(line, "get ", 4)) { command->verb = GET; command->key = line + 4; command->key_len = len - 4; return check(command); }
    if (len >= 7 && !memcmp(line, "delete ", 7)) { command->verb = ERASE; command->key = line + 7; command->key_len = len - 7; return check(command); }
    if (len < 4 || memcmp(line, "set ", 4)) return BAD_LINE;
    const uint8_t *space = memchr(line + 4, ' ', len - 4);
    if (!space) return BAD_LINE;
    command->verb = SET;
    command->key = line + 4;
    command->key_len = (size_t)(space - line) - 4;
    command->value = space + 1;
    command->value_len = len - (size_t)(space + 1 - line);
    return check(command);
}

static const char *check_path(const char *name) {
    if (name[0] == '/') return PATH_ESCAPES;
    if (!valid_utf8((const uint8_t *)name, strlen(name))) return INVALID_SEGMENT;
    for (const char *start = name;;) {
        const char *end = start + strcspn(start, "/");
        size_t len = (size_t)(end - start);
        if (len == 2 && start[0] == '.' && start[1] == '.') return PATH_ESCAPES;
        if (len == 0 || (len == 1 && start[0] == '.')) return INVALID_SEGMENT;
        for (const char *at = start; at < end; at++) if ((uint8_t)*at < ' ' || *at == 127 || *at == '\\' || *at == ':') return INVALID_SEGMENT;
        if (!*end) return 0;
        start = end + 1;
    }
}

static const char *flush_output(struct bytes *output) {
    const char *why;
    if (output->len == 0) return 0;
    if ((why = write_all(1, output->at, output->len))) return why;
    free(output->at);
    return reserve(output, OUTPUT_BYTES);
}

/* One command that only reads needs no lock. */
static const char *read_store(const char *name, const struct command *command) {
    struct store store;
    struct bytes output;
    const char *why;
    int fd = store_open(name, O_RDONLY, 0);
    if (fd < 0) return cause(OPEN_FAILED);
    if ((why = scan(&store, fd))) return why;
    if (store.damaged) return DAMAGED;
    if ((why = reserve(&output, 0))) return why;
    if (command->verb == GET) {
        struct arena scratch;
        int there;
        if ((why = arena_new(&scratch, SCRATCH_BYTES))) return why;
        if ((why = store_get(&store, fd, &scratch, command->key, command->key_len, &output, &there))) return why;
        if (!there) return NO_SUCH_KEY;
        if ((why = append(&output, "\n", 1))) return why;
    } else {
        struct keys all;
        if ((why = keys_of(&store, &all))) return why;
        for (size_t at = 0; at < all.count; at++) {
            if ((why = append(&output, all.names + all.rows[at].start, all.rows[at].end - all.rows[at].start))) return why;
            if ((why = append(&output, "\n", 1))) return why;
            if (output.len >= OUTPUT_BYTES && (why = flush_output(&output))) return why;
        }
    }
    return flush_output(&output);
}

/* true: the line was done; false: its key was not there. */
static const char *run_line(const uint8_t *line, size_t len, struct store *store, int fd, int end, struct arena *space, struct bytes *output, int *found) {
    struct command command;
    const char *why = from_line(line, len, &command);
    *found = 1;
    if (why) return why;
    if (command.verb == GET) {
        if ((why = store_get(store, fd, space, command.key, command.key_len, output, found)) || !*found) return why;
        return append(output, "\n", 1);
    }
    if (command.verb == SET) return store_set(store, end, command.key, command.key_len, command.value, command.value_len);
    if (!store_has(store, command.key, command.key_len)) { *found = 0; return 0; }
    return store_delete(store, end, command.key, command.key_len);
}

static const char *read_input(struct bytes *input) {
    const char *why = reserve(input, 65536);
    if (why) return why;
    for (;;) {
        if (input->cap == input->len) {
            uint8_t *grown = realloc(input->at, input->cap * 2);
            if (!grown) return NO_MEMORY;
            input->at = grown;
            input->cap *= 2;
        }
        ssize_t got = read(0, input->at + input->len, input->cap - input->len);
        if (got < 0) { if (errno == EINTR) continue; return READ_FAILED; }
        if (got == 0) return 0;
        input->len += (size_t)got;
    }
}

/* The lines of standard input. One that fails stops the batch, and what came before it is kept. */
static const char *batch(const char *name, struct store *store, int fd, uint64_t *missing) {
    struct bytes input, output;
    struct arena scratch;
    const char *why;
    if ((why = read_input(&input))) return why;
    int end = store_open(name, O_WRONLY | O_APPEND | O_CREAT, 0666);
    if (end < 0) return cause(OPEN_FAILED);
    if ((why = reserve(&output, OUTPUT_BYTES)) || (why = arena_new(&scratch, SCRATCH_BYTES))) return why;
    uint64_t number = 0;
    for (size_t start = 0; start < input.len;) {
        const uint8_t *newline = memchr(input.at + start, '\n', input.len - start);
        size_t stop = newline ? (size_t)(newline - input.at) : input.len;
        int found;
        number++;
        if ((why = run_line(input.at + start, stop - start, store, fd, end, &scratch, &output, &found))) {
            const char *later;
            if ((later = finish(store, end)) || (later = flush_output(&output))) return later;
            complain(number, why);
            return BATCH_STOPPED;
        }
        if (!found) {
            ++*missing;
            complain(number, NO_SUCH_KEY);
        }
        if (output.len >= OUTPUT_BYTES && (why = flush_output(&output))) return why;
        scratch.used = 0;
        start = stop + 1;
    }
    if ((why = finish(store, end))) return why;
    close(end);
    return flush_output(&output);
}

/* *again when the store had to be made or repaired first. */
static const char *write_once(const char *name, const struct command *command, int *again, uint64_t *missing) {
    struct store store;
    const char *why;
    int fd = store_open(name, O_RDONLY, 0);
    *again = 1;
    if (fd < 0) {
        if (errno != ENOENT || (command->verb != SET && command->verb != BATCH)) return cause(OPEN_FAILED);
        return replace_file(name, (const uint8_t *)MAGIC, MAGIC_LEN);
    }
    if ((why = scan(&store, fd))) { close(fd); return why; }
    if (store.damaged) { close(fd); return DAMAGED; }
    if (store.unfinished || command->verb == COMPACT) {
        struct bytes image;
        *again = store.unfinished;
        why = store.unfinished ? repair(&store, fd, &image) : compact(&store, fd, &image);
        /* Windows can refuse replacement while a reader still holds the old file.
         * The writer lock stays held through the replacement and any retry. */
        if (close(fd) && !why) why = "file close failed";
        if (why) return why;
        why = replace_file(name, image.at, image.len);
        free(image.at);
        if (!why && store.unfinished) complain(0, "dropped an unfinished write at the end of the store");
        return why;
    }
    *again = 0;
    if (command->verb == BATCH) why = batch(name, &store, fd, missing);
    else if (command->verb == ERASE && !store_has(&store, command->key, command->key_len)) why = NO_SUCH_KEY;
    else {
        int end = store_open(name, O_WRONLY | O_APPEND | O_CREAT, 0666);
        if (end < 0) why = cause(OPEN_FAILED);
        else {
            why = command->verb == SET ? store_set(&store, end, command->key, command->key_len, command->value, command->value_len)
                                       : store_delete(&store, end, command->key, command->key_len);
            if (!why) why = finish(&store, end);
            close(end);
        }
    }
    close(fd);
    return why;
}

static const char *write_store(const char *name, const struct command *command, uint64_t *missing) {
    char *lock = malloc(strlen(name) + 6);
    if (!lock) return NO_MEMORY;
    strcpy(lock, name);
    strcat(lock, ".lock");
    int made = store_open(lock, O_WRONLY | O_CREAT | O_EXCL, 0666);
    if (made < 0) return errno == EEXIST ? LOCKED : cause(OPEN_FAILED);
    close(made);
    const char *why;
    int again;
    do why = write_once(name, command, &again, missing); while (!why && again);
    unlink(lock);
    return why;
}

/* 0 when all went well, 1 when a key was not there, 2 when the program stopped. */
int main(int count, char **words) {
#ifdef _WIN32
    for (int fd = 0; fd < 3; fd++) _setmode(fd, _O_BINARY);
#endif
    struct command command = { 0 };
    uint64_t missing = 0;
    const char *why = count < 2 ? USAGE : from_arguments(count - 1, words + 1, &command);
    if (!why) why = check_path(words[1]);
    if (!why) {
        new_tables();
        why = command.verb == GET || command.verb == LIST ? read_store(words[1], &command) : write_store(words[1], &command, &missing);
    }
    if (why) {
        complain(0, why);
        return why == NO_SUCH_KEY ? 1 : 2;
    }
    return missing > 0;
}
