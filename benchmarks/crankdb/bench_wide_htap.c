/* CrankScope C peer. One reusable PAX page, with a fixed column stride. */
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

enum { COLUMNS = 1500, CHUNK_ROWS = 65536, PAGE_ROWS = 256, MAX_ROWS = 100000000 };

struct totals {
    size_t rows, chunks, pages, selected;
    uint64_t sum, weighted;
};

/* A canonical positive decimal followed by LF and EOF. Zero signals bad input. */
static size_t read_rows(void) {
    int ch = getchar();
    if (ch < '1' || ch > '9') return 0;
    size_t rows = 0;
    do {
        rows = rows * 10 + (size_t)(ch - '0');
        if (rows > MAX_ROWS) return 0;
        ch = getchar();
    } while (ch >= '0' && ch <= '9');
    return ch == '\n' && getchar() == EOF && !ferror(stdin) ? rows : 0;
}

static void fill_page(uint64_t *page, size_t first, size_t count) {
    for (size_t c = 0; c < COLUMNS; ++c) {
        uint64_t *column = page + c * PAGE_ROWS;
        for (size_t i = 0; i < count; ++i) {
            column[i] = ((first + i) * 17 + c * 31 + 7) % 1024;
        }
    }
}

static void scan_page(const uint64_t *page, size_t count, struct totals *out) {
    uint8_t selected[PAGE_ROWS];
    for (size_t i = 0; i < count; ++i) {
        selected[i] = page[i] < 256;
        out->selected += selected[i];
    }
    for (size_t c = 0; c < COLUMNS; ++c) {
        const uint64_t *column = page + c * PAGE_ROWS;
        uint64_t sum = 0, matched = 0;
        for (size_t i = 0; i < count; ++i) {
            sum += column[i];
            if (selected[i]) matched += column[i];
        }
        out->sum += sum;
        out->weighted += matched * (c + 1);
    }
    out->rows += count;
    ++out->pages;
}

int main(void) {
#ifdef _WIN32
    if (_setmode(_fileno(stdin), _O_BINARY) < 0 || _setmode(_fileno(stdout), _O_BINARY) < 0) return 1;
#endif
    const size_t rows = read_rows();
    if (!rows) return 1;
    uint64_t *page = calloc(COLUMNS * PAGE_ROWS, sizeof *page);
    if (!page) return 1;
    struct totals out = {0};
    while (out.rows < rows) {
        size_t end = out.rows + CHUNK_ROWS;
        if (end > rows) end = rows;
        while (out.rows < end) {
            size_t count = end - out.rows;
            if (count > PAGE_ROWS) count = PAGE_ROWS;
            fill_page(page, out.rows, count);
            scan_page(page, count, &out);
        }
        ++out.chunks;
    }
    free(page);
    if (printf("%zu\n%d\n%zu\n%zu\n%zu\n%" PRIu64 "\n%" PRIu64 "\n",
               out.rows, COLUMNS, out.chunks, out.pages, out.selected,
               out.sum, out.weighted) < 0) return 1;
    return fflush(stdout) == EOF;
}
