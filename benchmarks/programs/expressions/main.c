#include <stdbool.h>
#include <stdint.h>
#include <inttypes.h>
#include <stdio.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

enum { INPUT_LIMIT = 1024 * 1024, DEPTH_LIMIT = 32 };
typedef struct { const uint8_t *data; size_t len, pos; } Parser;

static int peek(const Parser *p) {
    return p->pos == p->len ? EOF : p->data[p->pos];
}

static void skip_space(Parser *p) {
    int c;
    while ((c = peek(p)) == ' ' || c == '\t' || c == '\r') ++p->pos;
}

static bool checked(int64_t value, int32_t *out) {
    if (value < INT32_MIN || value > INT32_MAX) return false;
    *out = (int32_t)value;
    return true;
}

static bool expression(Parser *p, int depth, int32_t *out) {
    int32_t total = 0, term = 0;
    bool subtract = false, multiply = false;
    for (;;) {
        skip_space(p);
        int negatives = 0;
        while (peek(p) == '-') {
            if (depth + ++negatives > DEPTH_LIMIT) return false;
            ++p->pos;
            skip_space(p);
        }
        int32_t value = 0;
        if (peek(p) == '(') {
            if (depth + negatives >= DEPTH_LIMIT) return false;
            ++p->pos;
            if (!expression(p, depth + negatives + 1, &value) || peek(p) != ')') return false;
            ++p->pos;
        } else {
            int c = peek(p);
            if (c < '0' || c > '9') return false;
            while ((c = peek(p)) >= '0' && c <= '9') {
                if (!checked((int64_t)value * 10 + (c - '0'), &value)) return false;
                ++p->pos;
            }
        }
        if (negatives && value == INT32_MIN) return false;
        if (negatives % 2) value = -value;
        if (multiply) {
            if (!checked((int64_t)term * value, &term)) return false;
        } else {
            term = value;
        }
        skip_space(p);
        int c = peek(p);
        multiply = c == '*';
        if (!multiply) {
            if (!checked(subtract ? (int64_t)total - term : (int64_t)total + term, &total)) return false;
            if (c == EOF || c == '\n' || c == ')') {
                *out = total;
                return true;
            }
            subtract = c == '-';
            if (!subtract && c != '+') return false;
        }
        ++p->pos;
    }
}

static bool evaluate(Parser *p, int32_t *count, int32_t *sum) {
    for (;;) {
        skip_space(p);
        if (peek(p) == EOF) return true;
        if (peek(p) != '\n') {
            int32_t value;
            if (!expression(p, 0, &value) || !checked((int64_t)*sum + value, sum)) return false;
            ++*count;
            if (peek(p) == EOF) return true;
            if (peek(p) != '\n') return false;
        }
        ++p->pos;
    }
}

int main(void) {
#ifdef _WIN32
    (void)_setmode(_fileno(stdin), _O_BINARY);
    (void)_setmode(_fileno(stdout), _O_BINARY);
#endif
    static uint8_t data[INPUT_LIMIT + 1];
    size_t len = fread(data, 1, sizeof(data), stdin);
    Parser parser = {data, len, 0};
    int32_t count = 0, sum = 0;
    if (ferror(stdin) || len > INPUT_LIMIT || !evaluate(&parser, &count, &sum)) {
        puts("error");
        return 1;
    }
    printf("%" PRId32 " %" PRId32 "\n", count, sum);
    return 0;
}
