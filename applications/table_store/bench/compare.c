// The work of table_store for `batch` into a new file, `lookup` and `scan` of one table,
// written in C the plain way, to compare instruction counts (measure.py beside this file). It writes the same
// bytes as the program in Crank for the same input. It knows no log, no lock, no far values
// and no recovery. Legacy reads trust the file but for the checksums and page numbers.
// scan-checked validates the pages it reads and uses the same cursor walk as Crank's
// full scan, for clean checkpoint-only files with inline values.
//     compare MIB FILE batch < changes      compare MIB FILE lookup TABLE < keys
//     compare MIB FILE scan TABLE      compare MIB FILE scan-checked TABLE
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

enum { PAGE = 4096, HEADER = 32, ROOM = PAGE - HEADER, HELD = 262144, LEAST = 1354, WAYS = 4 };
typedef uint8_t u8; typedef uint16_t u16; typedef uint32_t u32; typedef uint64_t u64;
typedef struct { u32 page, level; u64 keys; } Root;
typedef struct { const u8 *at; size_t len; } Text;

static void die(const char *why) { fprintf(stderr, "compare: %s\n", why); exit(2); }
static u16 get16(const u8 *p) { u16 v; memcpy(&v, p, 2); return v; }
static u32 get32(const u8 *p) { u32 v; memcpy(&v, p, 4); return v; }
static u64 get64(const u8 *p) { u64 v; memcpy(&v, p, 8); return v; }
static void put16(u8 *p, u16 v) { memcpy(p, &v, 2); }
static void put32(u8 *p, u32 v) { memcpy(p, &v, 4); }
static void put64(u8 *p, u64 v) { memcpy(p, &v, 8); }
static void *more(void *p, size_t size) { p = realloc(p, size ? size : 1); if (!p) die("allocation failed"); return p; }

static u32 rows[8][256];
static void make_rows(void) {
    for (u32 i = 0; i < 256; i++) { u32 v = i; for (int b = 0; b < 8; b++) v = v & 1 ? v >> 1 ^ 0xEDB88320 : v >> 1; rows[0][i] = v; }
    for (int r = 1; r < 8; r++) for (int i = 0; i < 256; i++) rows[r][i] = rows[r - 1][i] >> 8 ^ rows[0][rows[r - 1][i] & 255];
}
static u32 crc(const u8 *p, size_t n) {
    u32 s = ~0u;
    for (; n >= 8; n -= 8, p += 8) {
        u32 a = get32(p) ^ s, b = get32(p + 4);
        s = rows[7][a & 255] ^ rows[6][a >> 8 & 255] ^ rows[5][a >> 16 & 255] ^ rows[4][a >> 24]
          ^ rows[3][b & 255] ^ rows[2][b >> 8 & 255] ^ rows[1][b >> 16 & 255] ^ rows[0][b >> 24];
    }
    while (n--) s = s >> 8 ^ rows[0][(s ^ *p++) & 255];
    return ~s;
}
static int compare(Text a, Text b) {
    int order = memcmp(a.at, b.at, a.len < b.len ? a.len : b.len);
    return order ? order : (a.len > b.len) - (a.len < b.len);
}

// Pages that are read
typedef struct { u32 page; u64 used; } Slot;
static int in; static u8 *frames; static Slot *slots; static size_t sets; static u64 tick;
static void open_pages(const char *name, size_t memory) {
    if ((in = open(name, O_RDONLY)) < 0) die("cannot open the file");
    sets = memory / PAGE / WAYS + 1;
    frames = more(0, sets * WAYS * PAGE); slots = more(0, sets * WAYS * sizeof(Slot));
    for (size_t i = 0; i < sets * WAYS; i++) slots[i] = (Slot){ ~0u, 0 };
}
static const u8 *load(u32 page) {
    size_t first = page % sets * WAYS, oldest = first;
    tick++;
    for (size_t i = first; i < first + WAYS; i++) {
        if (slots[i].page == page) { slots[i].used = tick; return frames + i * PAGE; }
        if (slots[i].used < slots[oldest].used) oldest = i;
    }
    u8 *to = frames + oldest * PAGE;
    if (pread(in, to, PAGE, (off_t)page * PAGE) != PAGE || crc(to + 4, PAGE - 4) != get32(to) || get32(to + 8) != page) die("a damaged page");
    slots[oldest] = (Slot){ page, tick };
    return to;
}
static int count_of(const u8 *page) { return get16(page + 6); }
static const u8 *cell(const u8 *page, int i) { return page + get16(page + HEADER + 2 * i); }
static Text leaf_key(const u8 *c) { return (Text){ c + 6, get16(c) }; }
static Text inner_key(const u8 *c) { return (Text){ c + 6, get16(c + 4) }; }
static size_t leaf_size(const u8 *c) { return 6 + get16(c) + get32(c + 2); }
static int find(const u8 *page, Text key, int *found) {
    int low = 0, high = count_of(page);
    while (low < high) {
        int middle = (low + high) / 2, order = compare(leaf_key(cell(page, middle)), key);
        if (!order) { *found = 1; return middle; }
        if (order < 0) low = middle + 1; else high = middle;
    }
    *found = 0;
    return low;
}
static int find_child(const u8 *page, Text key) {
    int low = 0, high = count_of(page);
    while (high - low > 1) { int middle = (low + high) / 2; if (compare(inner_key(cell(page, middle)), key) <= 0) low = middle; else high = middle; }
    return low;
}
static const u8 *get(Root root, Text key) {
    if (!root.page) return 0;
    u32 page = root.page; int found;
    for (u32 level = root.level; level; level--) { const u8 *p = load(page); page = get32(cell(p, find_child(p, key))); }
    const u8 *p = load(page); int i = find(p, key, &found);
    return found ? cell(p, i) : 0;
}
static Root read_root(const u8 *p) { return (Root){ get32(p), get32(p + 4), get64(p + 8) }; }
static Root table_root(Root tables, Text name) {
    const u8 *c = get(tables, name);
    return c ? read_root(c + 6 + get16(c)) : (Root){ 0, 0, 0 };
}

// Pages that are written
static int out; static u8 held[HELD]; static size_t held_len; static u32 next_page; static u64 change;
static void write_all(int file, const u8 *p, size_t n) { while (n) { ssize_t did = write(file, p, n); if (did <= 0) die("write failed"); p += did; n -= did; } }
static void flush_pages(void) { write_all(out, held, held_len); held_len = 0; }
static u8 *begin(void) { if (held_len + PAGE > HELD) flush_pages(); u8 *p = held + held_len; memset(p, 0, PAGE); held_len += PAGE; return p; }
static u32 end(u8 *p, int kind, int level, int count, size_t used) {
    p[4] = kind; p[5] = level; put16(p + 6, count); put32(p + 8, next_page); put32(p + 12, 0);
    put64(p + 16, change); put32(p + 24, used); put32(p, crc(p + 4, PAGE - 4));
    return next_page++;
}
static void write_checkpoint(Root r) {
    u8 *p = begin(); memcpy(p + HEADER, "crank-table-store 1\n    ", 24);
    put32(p + 56, r.page); put32(p + 60, r.level); put64(p + 64, r.keys); end(p, 1, 0, 0, 72);
}

// A tree that is being built
typedef struct { u8 cells[2 * PAGE]; u32 starts[1024]; size_t len, count; } Level;
static Level levels[25]; static int height;
static size_t size(int l) { return levels[l].len + 2 * levels[l].count; }
static void write_level(int l, size_t most);
static u8 *new_cell(int l, size_t n) {
    if (l >= height) height = l + 1;
    if (size(l) + n + 2 > 2 * ROOM) write_level(l, ROOM);
    Level *v = &levels[l]; v->starts[v->count++] = v->len; v->len += n;
    return v->cells + v->len - n;
}
static void add_child(int l, u32 page, Text key) { u8 *c = new_cell(l, 6 + key.len); put32(c, page); put16(c + 4, key.len); memcpy(c + 6, key.at, key.len); }
static void write_level(int l, size_t most) {
    Level *v = &levels[l]; size_t count = v->count, stop = v->len;
    while (stop + 2 * count > most) stop = v->starts[--count];
    u8 *p = begin(), first[512];
    for (size_t i = 0; i < count; i++) put16(p + HEADER + 2 * i, HEADER + 2 * count + v->starts[i]);
    memcpy(p + HEADER + 2 * count, v->cells, stop);
    u32 page = end(p, l ? 3 : 2, l, count, HEADER + 2 * count + stop);
    Text key = l ? inner_key(v->cells) : leaf_key(v->cells); memcpy(first, key.at, key.len);
    v->len -= stop; memmove(v->cells, v->cells + stop, v->len); v->count -= count;
    for (size_t i = 0; i < v->count; i++) v->starts[i] = v->starts[i + count] - stop;
    add_child(l + 1, page, (Text){ first, key.len });
}
static void flush_level(int l) { while (size(l)) write_level(l, size(l) > ROOM ? size(l) / 2 : size(l)); }
static int can_graft(int l) {
    int waits = 0;
    for (int i = 0; i <= l; i++) { if (!size(i) && !waits) continue; if (size(i) < LEAST) return 0; waits = 1; }
    return 1;
}
static int is_highest(int l) { while (++l < height) if (levels[l].count) return 0; return 1; }
static Root finish(u64 keys) {
    if (is_highest(0) && !size(0)) return (Root){ 0, 0, 0 };
    int l = 0;
    while (!l || levels[l].count != 1 || !is_highest(l)) flush_level(l++);
    Root r = { get32(levels[l].cells), l - 1, keys }; levels[l].len = levels[l].count = 0;
    return r;
}

// Changes: head of 8 bytes, table, key, value. An item points at the key.
typedef struct { u64 prefix; u32 start, table; } Item;
typedef struct { u32 start, size, rank; } Name;
static u8 *text; static size_t text_len, text_room; static Item *items; static size_t item_count, item_room;
static Name names[256]; static u32 name_count;
static Text name_of(u32 n) { return (Text){ text + names[n].start, names[n].size }; }
static const u8 *head_of(const Item *i) { return text + i->start - names[i->table].size - 8; }
static Text item_key(const Item *i) { return (Text){ text + i->start, get16(head_of(i) + 2) }; }
static u64 prefix(Text k) { u8 b[8] = { 0 }; memcpy(b, k.at, k.len < 8 ? k.len : 8); return __builtin_bswap64(get64(b)); }
static void add(int act, Text table, Text key, Text value) {
    size_t n = 8 + table.len + key.len + value.len;
    if (text_len + n > text_room) text = more(text, text_room = 2 * (text_len + n));
    u8 *p = text + text_len;
    p[0] = act; p[1] = table.len; put16(p + 2, key.len); put32(p + 4, value.len);
    memcpy(p + 8, table.at, table.len); memcpy(p + 8 + table.len, key.at, key.len); memcpy(p + 8 + table.len + key.len, value.at, value.len);
    u32 t = item_count ? items[item_count - 1].table : 0;
    if (t >= name_count || compare(name_of(t), table)) for (t = 0; t < name_count && compare(name_of(t), table); t++) {}
    if (t == name_count) { if (t == 256) die("too many tables"); names[name_count++] = (Name){ text_len + 8, table.len, 0 }; }
    if (item_count == item_room) items = more(items, (item_room = 2 * item_room + 1024) * sizeof(Item));
    items[item_count++] = (Item){ prefix(key), text_len + 8 + table.len, t };
    text_len += n;
}
static int by_name(const void *a, const void *b) { return compare(name_of(*(const u32 *)a), name_of(*(const u32 *)b)); }
static int by_key(const void *a, const void *b) {
    const Item *x = a, *y = b;
    if (x->table != y->table) return names[x->table].rank < names[y->table].rank ? -1 : 1;
    if (x->prefix != y->prefix) return x->prefix < y->prefix ? -1 : 1;
    int order = compare(item_key(x), item_key(y));
    return order ? order : (x->start > y->start) - (x->start < y->start);
}
static size_t lower(size_t low, size_t high, Text key) {
    u64 first = prefix(key);
    while (low < high) {
        size_t middle = (low + high) / 2; const Item *i = &items[middle];
        if (i->prefix < first || (i->prefix == first && compare(item_key(i), key) < 0)) low = middle + 1; else high = middle;
    }
    return low;
}

static u64 added, removed;
static void add_change(const Item *i) {
    const u8 *h = head_of(i); u16 key = get16(h + 2); u32 value = get32(h + 4);
    if (h[0] != 1) return;
    if (6 + key + value > 1000) die("the value is too long for this program");
    u8 *c = new_cell(0, 6 + key + value);
    put16(c, key); put32(c + 2, value); memcpy(c + 6, text + i->start, key + value); added++;
}
static void visit(u32 page, u32 level, size_t first, size_t stop) {
    const u8 *p = load(page); int count = count_of(p);
    if (!level) {
        for (int i = 0; i < count; i++) {
            const u8 *c = cell(p, i); int replaced = 0;
            while (first < stop) {
                int order = compare(item_key(&items[first]), leaf_key(c));
                if (order > 0) break;
                add_change(&items[first++]);
                if (!order) { replaced = 1; removed++; break; }
            }
            if (!replaced) { size_t n = leaf_size(c); memcpy(new_cell(0, n), c, n); }
        }
        while (first < stop) add_change(&items[first++]);
        return;
    }
    for (int i = 0; i < count; i++) {
        p = load(page);
        size_t from = first;
        first = i + 1 == count ? stop : first < stop ? lower(first, stop, inner_key(cell(p, i + 1))) : first;
        if (from == first && can_graft(level - 1)) {
            for (u32 l = 0; l < level; l++) flush_level(l);
            add_child(level, get32(cell(p, i)), inner_key(cell(p, i)));
        } else visit(get32(cell(p, i)), level - 1, from, first);
    }
}
static Root one(Root old, size_t first, size_t stop) {
    added = removed = 0;
    if (old.page) visit(old.page, old.level, first, stop); else while (first < stop) add_change(&items[first++]);
    return finish(old.keys + added - removed);
}
static void sort_items(void) {
    u32 order[256];
    for (u32 i = 0; i < name_count; i++) order[i] = i;
    qsort(order, name_count, sizeof *order, by_name);
    for (u32 i = 0; i < name_count; i++) names[order[i]].rank = i;
    qsort(items, item_count, sizeof *items, by_key);
    size_t kept = 0;
    for (size_t i = 0; i < item_count; i++)
        if (i + 1 == item_count || items[i].table != items[i + 1].table || compare(item_key(&items[i]), item_key(&items[i + 1]))) items[kept++] = items[i];
    item_count = kept;
}
static Root fold(Root tables) {
    static struct { u8 name[64]; size_t len; Root root; } moved[256]; u32 count = 0;
    sort_items();
    for (size_t first = 0; first < item_count;) {
        size_t stop = first; u32 t = items[first].table;
        while (stop < item_count && items[stop].table == t) stop++;
        moved[count].len = names[t].size; memcpy(moved[count].name, name_of(t).at, names[t].size);
        moved[count++].root = one(table_root(tables, name_of(t)), first, stop); first = stop;
    }
    text_len = item_count = name_count = 0;
    for (u32 i = 0; i < count; i++) {
        u8 value[16]; put32(value, moved[i].root.page); put32(value + 4, moved[i].root.level); put64(value + 8, moved[i].root.keys);
        add(moved[i].root.page ? 1 : 2, (Text){ (const u8 *)"tables", 6 }, (Text){ moved[i].name, moved[i].len }, (Text){ value, 16 });
    }
    sort_items();
    tables = one(tables, 0, item_count);
    flush_pages(); text_len = item_count = name_count = 0;
    return tables;
}

// Lines of the input
static u8 *line_text; static size_t line_len, line_room, line_at; static int line_end;
static int next_line(Text *line) {
    for (size_t looked = line_at;;) {
        u8 *stop = looked < line_len ? memchr(line_text + looked, '\n', line_len - looked) : 0;
        if (stop) { *line = (Text){ line_text + line_at, stop - line_text - line_at }; line_at = stop - line_text + 1; return 1; }
        if (line_end) { *line = (Text){ line_text + line_at, line_len - line_at }; line_at = line_len; return line->len > 0; }
        if (line_at) { line_len -= line_at; memmove(line_text, line_text + line_at, line_len); line_at = 0; }
        looked = line_len;
        if (line_len + 65536 > line_room) line_text = more(line_text, line_room = line_len + 131072);
        ssize_t n = read(0, line_text + line_len, 65536); if (n < 0) die("read failed"); if (!n) line_end = 1; line_len += n;
    }
}
static Text field(Text *rest) {
    u8 *tab = memchr(rest->at, '\t', rest->len); Text f = { rest->at, tab ? (size_t)(tab - rest->at) : rest->len };
    size_t skip = f.len + (tab != 0); rest->at += skip; rest->len -= skip; return f;
}
static u8 said[131072]; static size_t said_len;
static void say(const void *p, size_t n) { memcpy(said + said_len, p, n); said_len += n; }
static void end_line(void) { said[said_len++] = '\n'; if (said_len >= 65536) { write_all(1, said, said_len); said_len = 0; } }
static void scan(u32 page, u32 level) {
    u8 p[PAGE]; memcpy(p, load(page), PAGE);
    for (int i = 0; i < count_of(p); i++) {
        const u8 *c = cell(p, i);
        if (level) { scan(get32(c), level - 1); continue; }
        say(c + 6, get16(c)); say("\t", 1); say(c + 6 + get16(c), get32(c + 2)); end_line();
    }
}

// The full scan in Crank uses a fixed pager budget regardless of the MIB argument.
enum { SCAN_MEMORY = 262144, SCAN_SETS = SCAN_MEMORY / PAGE / WAYS + 1,
       HIGHEST_LEVEL = 24, LONGEST_KEY = 512, LONGEST_VALUE = 1048576,
       LONGEST_CELL = 1000, LAST_CHANGE_SHIFT = 62 };
enum { CHECKPOINT = 1, LEAF = 2, INNER = 3, VALUE = 4, LOG = 5 };
typedef struct {
    u32 kind, level;
    size_t count;
    u32 number, base;
    u64 change;
    size_t used;
} Head;
typedef struct { u32 page; u64 used; Head head; } CheckedSlot;
typedef struct {
    int file;
    u32 pages;
    u64 tick;
    CheckedSlot *slots;
    u8 *frames;
} CheckedPager;

static Head check_page(const u8 *p, u32 page) {
    if (crc(p + 4, PAGE - 4) != get32(p)) die("page checksum mismatch");
    Head h = { p[4], p[5], get16(p + 6), page, get32(p + 12), get64(p + 16), get32(p + 24) };
    if (h.kind < CHECKPOINT || h.kind > LOG) die("unexpected page kind");
    int first = page == 0 && h.base == 0 && h.kind == CHECKPOINT;
    if (get32(p + 8) != page || (h.base >= page && !first)) die("wrong page position");
    if (h.used < HEADER || h.used > PAGE || h.change > (UINT64_C(1) << LAST_CHANGE_SHIFT))
        die("invalid page header");
    if (h.kind != LEAF && h.kind != INNER) return h;
    if ((h.kind == LEAF && h.level != 0) || (h.kind == INNER && (h.level == 0 || h.level > HIGHEST_LEVEL)))
        die("invalid tree level");

    size_t at = HEADER + 2 * h.count;
    if (!h.count || at > h.used) die("invalid cell count");
    for (size_t i = 0; i < h.count; i++) {
        if (get16(p + HEADER + 2 * i) != at || at + 6 > h.used) die("invalid cell offset");
        if (h.kind == LEAF) {
            size_t key = get16(p + at), value = get32(p + at + 2);
            if (!key || key > LONGEST_KEY || value > LONGEST_VALUE) die("invalid leaf cell");
            if (6 + key + value > LONGEST_CELL) die("scan-checked requires inline values");
            at += 6 + key + value;
        } else {
            u32 child = get32(p + at);
            size_t key = get16(p + at + 4);
            if (!child || child >= page || !key || key > LONGEST_KEY) die("invalid inner cell");
            at += 6 + key;
        }
        if (at > h.used) die("cell extends beyond used bytes");
    }
    if (at != h.used) die("cell lengths disagree with page header");
    return h;
}

static const u8 *load_checked(CheckedPager *p, u32 page, Head *head) {
    size_t first = page % SCAN_SETS * WAYS, oldest = first;
    p->tick++;
    for (size_t i = first; i < first + WAYS; i++) {
        if (p->slots[i].page == page) {
            p->slots[i].used = p->tick;
            *head = p->slots[i].head;
            return p->frames + i * PAGE;
        }
        if (p->slots[i].used < p->slots[oldest].used) oldest = i;
    }
    if (page >= p->pages) die("missing page");
    u8 *to = p->frames + oldest * PAGE;
    if (pread(p->file, to, PAGE, (off_t)page * PAGE) != PAGE) die("cannot read page");
    *head = check_page(to, page);
    p->slots[oldest] = (CheckedSlot){ page, p->tick, *head };
    return to;
}

static const u8 *load_checked_tree(CheckedPager *p, u32 page, u32 level, Head *head) {
    const u8 *data = load_checked(p, page, head);
    if (head->kind != (level ? INNER : LEAF) || head->level != level) die("unexpected tree page");
    return data;
}

static Root checked_root(const u8 *data, size_t len, u32 page) {
    if (len != 16) die("invalid root length");
    Root r = read_root(data);
    if (r.level > HIGHEST_LEVEL || r.keys > (UINT64_C(1) << LAST_CHANGE_SHIFT) ||
        (r.page == 0) != (r.keys == 0) || (r.page && r.page >= page))
        die("invalid root");
    return r;
}

static Root checked_table_root(CheckedPager *p, Root tables, Text name) {
    if (!tables.page) return (Root){ 0, 0, 0 };
    u32 page = tables.page;
    Head head;
    for (u32 level = tables.level; level; level--) {
        const u8 *data = load_checked_tree(p, page, level, &head);
        page = get32(cell(data, find_child(data, name)));
    }
    const u8 *data = load_checked_tree(p, page, 0, &head);
    int found, index = find(data, name, &found);
    if (!found) return (Root){ 0, 0, 0 };
    const u8 *c = cell(data, index);
    return checked_root(c + 6 + get16(c), get32(c + 2), tables.page);
}

typedef struct { u32 page, level; int index, count; } ScanStep;
typedef struct {
    ScanStep steps[HIGHEST_LEVEL];
    size_t depth;
    u8 leaf[PAGE];
    u8 last[LONGEST_KEY];
    int at, count;
} ScanCursor;

static void scan_descend(ScanCursor *s, CheckedPager *p, u32 page, u32 level) {
    Text from = { (const u8 *)"", 0 };
    Head head;
    while (level) {
        const u8 *data = load_checked_tree(p, page, level, &head);
        int index = find_child(data, from);
        s->steps[s->depth++] = (ScanStep){ page, level, index, head.count };
        page = get32(cell(data, index));
        level--;
    }
    const u8 *data = load_checked_tree(p, page, 0, &head);
    memcpy(s->leaf, data, PAGE);
    int found;
    s->count = head.count;
    s->at = find(s->leaf, from, &found);
}

static void scan_next_leaf(ScanCursor *s, CheckedPager *p) {
    Text first = leaf_key(cell(s->leaf, 0));
    Text last = leaf_key(cell(s->leaf, s->count - 1));
    if (compare(first, last) > 0) last = first;
    memcpy(s->last, last.at, last.len);
    last.at = s->last;
    s->count = s->at = 0;
    while (s->depth) {
        ScanStep *step = &s->steps[s->depth - 1];
        if (step->index + 1 < step->count) {
            Head head;
            step->index++;
            const u8 *data = load_checked_tree(p, step->page, step->level, &head);
            scan_descend(s, p, get32(cell(data, step->index)), step->level - 1);
            if (compare(leaf_key(cell(s->leaf, 0)), last) <= 0) die("leaves are out of order");
            return;
        }
        s->depth--;
    }
}

static void scan_checked(const char *file, Text name) {
    static const char magic[] = "crank-table-store 1\n    ";
    CheckedPager p = { 0 };
    p.frames = calloc(SCAN_SETS * WAYS, PAGE);
    p.slots = more(NULL, SCAN_SETS * WAYS * sizeof *p.slots);
    if (!p.frames) die("allocation failed");
    for (size_t i = 0; i < SCAN_SETS * WAYS; i++) p.slots[i] = (CheckedSlot){ .page = UINT32_MAX };
    if ((p.file = open(file, O_RDONLY)) < 0) die("cannot open the file");
    off_t size = lseek(p.file, 0, SEEK_END);
    if (size < PAGE || size % PAGE || (u64)(size / PAGE) >= UINT32_MAX) die("invalid file length");
    p.pages = size / PAGE;
    u8 start[HEADER + sizeof magic - 1];
    if (pread(p.file, start, sizeof start, 0) != sizeof start ||
        memcmp(start + HEADER, magic, sizeof magic - 1)) die("wrong file format");
    Head head;
    const u8 *checkpoint = load_checked(&p, p.pages - 1, &head);
    // Crank reloads the final checkpoint through the pager during recovery.
    checkpoint = load_checked(&p, p.pages - 1, &head);
    if (head.kind != CHECKPOINT || head.used != 72 ||
        memcmp(checkpoint + HEADER, magic, sizeof magic - 1))
        die("scan-checked requires a final checkpoint");
    Root tables = checked_root(checkpoint + 56, 16, head.number);
    Root root = checked_table_root(&p, tables, name);
    if (root.page) {
        ScanCursor s;
        s.depth = 0;
        scan_descend(&s, &p, root.page, root.level);
        while (s.count) {
            const u8 *c = cell(s.leaf, s.at);
            Text key = leaf_key(c);
            say(key.at, key.len);
            say("\t", 1);
            say(key.at + key.len, get32(c + 2));
            end_line();
            if (++s.at == s.count) scan_next_leaf(&s, &p);
        }
    }
    write_all(1, said, said_len);
    close(p.file);
    free(p.slots);
    free(p.frames);
}

int main(int n, char **words) {
    if (n < 4) die("usage: compare MIB FILE batch | lookup TABLE | scan TABLE | scan-checked TABLE");
    size_t memory = strtoul(words[1], 0, 10) << 20; Text line;
    make_rows();
    if (!strcmp(words[3], "batch")) {
        if ((out = open(words[2], O_WRONLY | O_CREAT | O_TRUNC | O_APPEND, 0666)) < 0) die("cannot make the file");
        write_checkpoint((Root){ 0, 0, 0 }); flush_pages(); fsync(out); open_pages(words[2], memory);
        change = 1; Root tables = { 0, 0, 0 };
        while (next_line(&line)) {
            Text verb = field(&line), table = field(&line), key = field(&line);
            add(verb.at[0] == 'p' ? 1 : 2, table, key, line);
            if (text_len + item_count * sizeof(Item) >= memory) tables = fold(tables);
        }
        if (text_len) tables = fold(tables);
        flush_pages(); fsync(out); write_checkpoint(tables); flush_pages(); return fsync(out);
    }
    if (!strcmp(words[3], "scan-checked")) {
        if (n != 5) die("usage: compare MIB FILE scan-checked TABLE");
        scan_checked(words[2], (Text){ (const u8 *)words[4], strlen(words[4]) });
        return 0;
    }
    open_pages(words[2], memory);
    off_t size = lseek(in, 0, SEEK_END);
    Root tables = read_root(load(size / PAGE - 1) + 56), root = table_root(tables, (Text){ (u8 *)words[4], strlen(words[4]) });
    if (!strcmp(words[3], "lookup")) {
        while (next_line(&line)) { const u8 *c = get(root, line); if (c) { say(line.at, line.len); say("\t", 1); say(c + 6 + get16(c), get32(c + 2)); end_line(); } }
    } else if (root.page) scan(root.page, root.level);
    write_all(1, said, said_len);
    return 0;
}
