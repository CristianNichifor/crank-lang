#include "demo.h"
struct demo_stream { int x; };
demo_stream *demo_open(const char *p, demo_flags f) { (void)p; (void)f; return 0; }
void demo_close(demo_stream *s) { (void)s; }
size_t demo_read(demo_stream *s, uint8_t *b, size_t n) { (void)s; (void)b; return n; }
struct demo_point demo_move(struct demo_point p, int dx, int64_t dy) { p.x += dx; p.y += (int)dy; return p; }
double demo_area(const demo_shape *s) { return s->scale[0]; }
long long demo_wide(unsigned long long v) { return (long long)v; }
void demo_sort(void *b, size_t c, size_t s, demo_compare k) { (void)b; (void)c; (void)s; (void)k; }
int demo_dump(FILE *o, enum demo_mode m) { (void)o; return (int)m; }
int demo_tagless_get(const demo_tagless *v) { return v->only; }
int demo_tagless_twice(demo_tagless v) { return 2 * v.only; }
