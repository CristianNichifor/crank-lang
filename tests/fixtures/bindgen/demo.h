#include <stdint.h>
#include <stddef.h>
#include <stdio.h>

#ifndef DEMO_H
#define DEMO_H
#define DEMO_VERSION 0x0103
#define DEMO_LIMIT (4096UL)
#define DEMO_MINUS -7
#define DEMO_BIG 5000000000
#define DEMO_SCALE 1.5
#define DEMO_HALF 0.5f
#define DEMO_NAME "demo"
#define DEMO_TWICE(x) ((x) * 2)
#define DEMO_SUM (DEMO_VERSION + 1)
typedef uint32_t demo_flags;
typedef double demo_real;
enum demo_mode { DEMO_FAST, DEMO_SMALL = 4, DEMO_LAST };
enum demo_sign { DEMO_NEG = -1, DEMO_POS = 1 };
struct demo_point { int32_t x; int32_t y; };
typedef struct demo_shape { struct demo_point origin; float scale[3]; _Bool visible; const char *label; } demo_shape;
typedef struct { int only; } demo_tagless;
struct demo_stream;
typedef struct demo_stream demo_stream;
struct demo_node { struct demo_node *next; uint64_t value; };
struct demo_bits { unsigned a : 3; unsigned b : 5; };
union demo_either { int i; float f; };
typedef int (*demo_compare)(const void *, const void *);

demo_stream *demo_open(const char *path, demo_flags flags);
void demo_close(demo_stream *stream);
size_t demo_read(demo_stream *stream, uint8_t *bytes, size_t count);
struct demo_point demo_move(struct demo_point p, int dx, int64_t dy);
double demo_area(const demo_shape *shape);
long long demo_wide(unsigned long long v);
int demo_log(const char *format, ...);
void demo_sort(void *base, size_t count, size_t size, demo_compare compare);
int demo_dump(FILE *out, enum demo_mode mode);
int demo_bits_get(struct demo_bits b);
long double demo_precise(void);
int demo_tagless_get(const demo_tagless *value);
int demo_tagless_twice(demo_tagless value);
static inline int demo_twice(int x) { return 2 * x; }
#endif
