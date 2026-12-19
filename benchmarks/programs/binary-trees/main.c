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

/* Decimal digits with one optional trailing LF; -1 when malformed or above limit. */
static int64_t parse_count(const uint8_t *data, size_t size, size_t max_digits, int64_t limit) {
    if (size > 0 && data[size - 1] == '\n') --size;
    if (size == 0 || size > max_digits) return -1;
    int64_t n = 0;
    for (size_t i = 0; i < size; ++i) {
        if (data[i] < '0' || data[i] > '9') return -1;
        n = n * 10 + (data[i] - '0');
    }
    return n > limit ? -1 : n;
}

/* Index arena: one allocation per tree, preorder nodes, child 0 means none. The
   links are 32-bit, as the ids of a slab in main.crk. */
struct node { uint32_t left, right; };
struct tree { struct node *nodes; size_t len; };

static uint32_t build(struct tree *t, int depth) {
    uint32_t index = (uint32_t)t->len++;
    t->nodes[index].left = 0;
    t->nodes[index].right = 0;
    if (depth > 0) {
        uint32_t left = build(t, depth - 1);
        uint32_t right = build(t, depth - 1);
        t->nodes[index].left = left;
        t->nodes[index].right = right;
    }
    return index;
}

static int64_t check(const struct node *nodes, uint32_t index) {
    const struct node n = nodes[index];
    if (n.left == 0) return 1;
    return 1 + check(nodes, n.left) + check(nodes, n.right);
}

static int make(struct tree *t, int depth) {
    t->len = 0;
    t->nodes = malloc((((size_t)1 << (depth + 1)) - 1) * sizeof *t->nodes);
    return t->nodes ? 0 : -1;
}

static int64_t tree_check(int depth) {
    struct tree t;
    if (make(&t, depth)) return -1;
    int64_t result = check(t.nodes, build(&t, depth));
    free(t.nodes);
    return result;
}

static int fail(void) {
    puts("error");
    return 1;
}

int main(void) {
#ifdef _WIN32
    if (_setmode(_fileno(stdin), _O_BINARY) < 0 || _setmode(_fileno(stdout), _O_BINARY) < 0) return 1;
#endif
    uint8_t *data = NULL;
    size_t size = 0;
    int64_t parsed = read_input(&data, &size) ? -1 : parse_count(data, size, 2, 20);
    free(data);
    if (parsed < 4) return fail();
    int n = (int)parsed;
    int64_t stretch = tree_check(n + 1);
    if (stretch < 0) return fail();
    printf("stretch tree of depth %d check %lld\n", n + 1, (long long)stretch);
    struct tree long_lived;
    if (make(&long_lived, n)) return fail();
    uint32_t long_root = build(&long_lived, n);
    for (int depth = 4; depth <= n; depth += 2) {
        int32_t iterations = (int32_t)1 << (n - depth + 4);
        int64_t total = 0;
        for (int32_t i = 0; i < iterations; ++i) {
            int64_t c = tree_check(depth);
            if (c < 0) return fail();
            total += c;
        }
        printf("%d trees of depth %d check %lld\n", iterations, depth, (long long)total);
    }
    printf("long lived tree of depth %d check %lld\n", n,
           (long long)check(long_lived.nodes, long_root));
    free(long_lived.nodes);
    return 0;
}
