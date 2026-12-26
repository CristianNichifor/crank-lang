/* Loaded before a program (LD_PRELOAD): gives libcrypto an allocator that can fail once, at request
   number FAIL_AT, and that looks for the bytes of KEY in each block as it is freed and at the end.
   At the end it writes "requests N, failed N, key left in N freed and N live blocks" to stderr. */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef void *(*malloc_fn)(size_t, const char *, int);
typedef void *(*realloc_fn)(void *, size_t, const char *, int);
typedef void (*free_fn)(void *, const char *, int);
int CRYPTO_set_mem_functions(malloc_fn, realloc_fn, free_fn);

struct head { struct head *next, *previous; size_t size, unused; };
static struct head blocks = { &blocks, &blocks, 0, 0 };
static long requests, failed, fail_at, freed_with_key;
static const char *key;

static int holds_key(const struct head *block) {
    return key && memmem(block + 1, block->size, key, strlen(key)) != NULL;
}
static int fails(void) { return ++requests == fail_at && ++failed; }
static void *take(size_t size, const char *file, int line) {
    struct head *block;
    if (size == 0 || fails()) return NULL;
    block = malloc(sizeof *block + size);
    if (!block) return NULL;
    block->size = size;
    block->next = blocks.next; block->previous = &blocks;
    blocks.next->previous = block; blocks.next = block;
    return block + 1;
}
static void give(void *memory, const char *file, int line) {
    struct head *block = (struct head *)memory - 1;
    if (!memory) return;
    freed_with_key += holds_key(block);
    block->next->previous = block->previous; block->previous->next = block->next;
    memset(block, 0xdd, sizeof *block + block->size);
    free(block);
}
static void *resize(void *memory, size_t size, const char *file, int line) {
    void *grown;
    if (!memory) return take(size, file, line);
    if (size == 0) { give(memory, file, line); return NULL; }
    grown = take(size, file, line);
    if (!grown) return NULL;
    struct head *old = (struct head *)memory - 1;
    memcpy(grown, memory, old->size < size ? old->size : size);
    give(memory, file, line);
    return grown;
}
__attribute__((constructor)) static void begin(void) {
    const char *number = getenv("FAIL_AT");
    key = getenv("KEY");
    fail_at = number ? atol(number) : 0;
    if (!CRYPTO_set_mem_functions(take, resize, give)) { fputs("libcrypto has allocated before\n", stderr); _Exit(99); }
}
__attribute__((destructor)) static void end(void) {
    long live = 0;
    for (struct head *block = blocks.next; block != &blocks; block = block->next) live += holds_key(block);
    fprintf(stderr, "requests %ld, failed %ld, key left in %ld freed and %ld live blocks\n", requests, failed, freed_with_key, live);
}
