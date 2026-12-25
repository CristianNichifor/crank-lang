"""A second reading of the file format of table_store, and a model of its commands, in Python.

Written from the description in README.md and in pages/layout.crk, without the program."""
from bisect import bisect_left
import struct
import zlib

PAGE, HEADER = 4096, 32
ROOM = PAGE - HEADER
CHECKPOINT, LEAF, INNER, VALUE, LOG = 1, 2, 3, 4, 5
FIRST, LAST = 1, 2
MAGIC = b"crank-table-store 1\n    "
LONGEST_CELL = 1000


class Damaged(Exception):
    pass


def seal(kind, number, base, change, body, level=0, count=0):
    """A whole page around body."""
    head = struct.pack("<BBHIIQII", kind, level, count, number, base, change, HEADER + len(body), 0)
    page = head + body.ljust(ROOM, b"\0")
    return struct.pack("<I", zlib.crc32(page)) + page


def checkpoint(number, base, change, root=0, level=0, keys=0):
    return seal(CHECKPOINT, number, base, change, MAGIC + struct.pack("<IIQ", root, level, keys))


def tree_body(cells):
    starts, at = [], HEADER + 2 * len(cells)
    for cell in cells:
        starts.append(at)
        at += len(cell)
    return struct.pack(f"<{len(cells)}H", *starts) + b"".join(cells)


def leaf_cell(key, value): return struct.pack("<HI", len(key), len(value)) + key + value
def far_cell(key, size, first): return struct.pack("<HI", len(key), size) + key + struct.pack("<I", first)
def inner_cell(page, key): return struct.pack("<IH", page, len(key)) + key


def entry(act, table, key=b"", value=b""):
    """A change as it stands in the log."""
    return struct.pack("<BBHI", {"put": 1, "delete": 2, "drop": 3}[act], len(table), len(key), len(value)) + table + key + value


class Page:
    def __init__(self, data, number):
        if len(data) != PAGE or struct.unpack_from("<I", data)[0] != zlib.crc32(data[4:]): raise Damaged(number)
        self.kind, self.level, self.count, self.number, self.base, self.change, used = struct.unpack_from("<BBHIIQI", data, 4)
        if self.number != number or used > PAGE: raise Damaged(number)
        self.body, self.data = data[HEADER:used], data

    def cells(self):
        starts = struct.unpack_from(f"<{self.count}H", self.data, HEADER)
        return [self.data[a:b] for a, b in zip(starts, (*starts[1:], HEADER + len(self.body)))]


def entries(data):
    at = 0
    while at < len(data):
        act, table, key, value = struct.unpack_from("<BBHI", data, at)
        at += 8
        parts = []
        for size in (table, key, value):
            parts.append(data[at:at + size])
            at += size
        yield ("put", "delete", "drop")[act - 1], *parts


class Reading:
    """What a file says: tables, a dict of dicts, and end, the pages that count."""

    def __init__(self, data):
        self.data, self.live, self.fill = data, 0, []
        whole = len(data) // PAGE
        last = next(page for page in (self.try_page(number) for number in reversed(range(whole))) if page)
        base = last if last.kind == CHECKPOINT else self.page(last.base)
        assert base.kind == CHECKPOINT and base.body.startswith(MAGIC)
        self.base, self.change = base.number, base.change
        root, level, keys = struct.unpack_from("<IIQ", base.body, len(MAGIC))
        self.tables = {}
        for name, value in self.tree(root, level, keys):
            self.tables[name] = dict(self.tree(*struct.unpack("<IIQ", value)))
        self.end, held = base.number + 1, b""
        for number in range(base.number + 1, whole):
            page = self.try_page(number)
            if not page or page.kind != LOG or page.base != self.base or page.change != self.change + 1: break
            if bool(page.level & FIRST) == bool(held): break
            held += page.body
            if page.level & LAST:
                for change in entries(held): apply(self.tables, *change)
                self.end, self.change, held = number + 1, page.change, b""

    def page(self, number): return Page(self.data[number * PAGE:(number + 1) * PAGE], number)

    def try_page(self, number):
        try: return self.page(number)
        except Damaged: return None

    def tree(self, root, level, keys):
        found = list(self.walk(root, level)) if root else []
        names = [key for key, _ in found]
        assert len(found) == keys and names == sorted(set(names)), "a tree is not in order"
        return found

    def walk(self, number, level):
        page = self.page(number)
        assert page.kind == (INNER if level else LEAF) and page.level == level
        self.live += 1
        self.fill.append((level, len(page.body)))
        for cell in page.cells():
            if level:
                child, size = struct.unpack_from("<IH", cell)
                below = list(self.walk(child, level - 1))
                assert below[0][0] >= cell[6:6 + size], "a key is before the key of its page"
                yield from below
                continue
            size, length = struct.unpack_from("<HI", cell)
            key, rest = cell[6:6 + size], cell[6 + size:]
            if 6 + size + length > LONGEST_CELL:
                first, pages = struct.unpack("<I", rest)[0], -(-length // ROOM)
                self.live += pages
                rest = b"".join(self.page(at).body for at in range(first, first + pages))
            assert len(rest) == length
            yield key, rest


def apply(tables, act, table, key=b"", value=b""):
    """One change of a dict of dicts. A table is there as long as it has a key."""
    if act == "put": tables.setdefault(table, {})[key] = value
    elif act == "delete": tables.get(table, {}).pop(key, None)
    else: tables.pop(table, None)
    if not tables.get(table, True): del tables[table]


def between(rows, start=b"", end=b"", limit=None):
    keys = sorted(rows)
    keys = keys[bisect_left(keys, start):bisect_left(keys, end) if end else None]
    return keys[:limit]


def lines(changes):
    """The changes as the input of a batch."""
    return b"".join(b"\t".join((change[0].encode(), *change[1:])) + b"\n" for change in changes)


def scan(rows, *bounds): return b"".join(key + b"\t" + rows[key] + b"\n" for key in between(rows, *bounds))
def dump(tables): return b"".join(b"put\t" + name + b"\t" + key + b"\t" + tables[name][key] + b"\n" for name in sorted(tables) for key in sorted(tables[name]))
