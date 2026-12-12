"""Dense-index data-layout primitives for the compiler.

Step 1 of docs/internals/compiler-data-layout.md.  Every structure here is a handful of
flat u32/u64 arrays plus scalars, so the self-hosted compiler can transcribe
it onto arena slices.  The intended Crank layout is stated next to each class.

Rules shared by all of them:

- Ids are dense u32 values assigned in insertion order, starting at zero.
  ``NO_ID`` (2**32 - 1) is the only sentinel.  Ids never depend on hash values,
  so iteration order and every derived artifact are deterministic.
- Tables are append-only.  Nothing is removed, so there are no tombstones.
- Hashing uses only arithmetic that cannot overflow u64, because Crank
  arithmetic is checked.
"""
from __future__ import annotations

from array import array
from typing import NewType

U32_MAX = 0xFFFFFFFF
NO_ID = U32_MAX

# Distinct index types.  Python keeps them as plain ints (no per-id object);
# a type checker rejects mixing them.  Crank: a thin record over u32 per kind,
# for example ``type SymbolId { raw: u32 }``.
SymbolId = NewType("SymbolId", int)
TokenId = NewType("TokenId", int)
NodeId = NewType("NodeId", int)
TypeId = NewType("TypeId", int)
DefId = NewType("DefId", int)
FileId = NewType("FileId", int)
BindingId = NewType("BindingId", int)

if array("I").itemsize != 4 or array("Q").itemsize != 8:  # pragma: no cover
    raise ImportError("compiler_data requires 32-bit 'I' and 64-bit 'Q' arrays")


def hash_bytes(data):
    """Byte fold for the compiler's own u32 index; result < 2**30.

    core.text.hash_bytes_unstable no longer uses this fold."""
    h = 7
    for byte in data:
        h = (h * 31 + byte) % 1000000007
    return h


def hash_u32(key):
    """Multiplicative u32 mix: key * 2654435761 < 2**64, so it cannot overflow."""
    return ((key * 2654435761) >> 15) & U32_MAX


class IndexVec:
    """Dense storage addressed by one id kind.

    ``typecode`` selects a flat scalar array (``"I"`` u32, ``"Q"`` u64, ``"B"`` u8,
    ...); without it the items are records.  ``items`` is the backing storage and
    may be read directly on hot paths.

    Crank: ``type IndexVec(Id, T) { items: []T, len: u32 }`` over an arena slice;
    ``push`` returns ``Id { raw: len }`` and grows by doubling.
    """
    __slots__ = ("id_type", "items")

    def __init__(self, id_type, typecode=None, items=()):
        self.id_type = id_type
        self.items = list(items) if typecode is None else array(typecode, items)

    def push(self, value):
        items = self.items
        index = len(items)
        if index >= NO_ID:
            raise OverflowError("IndexVec is limited to 2**32 - 1 items")
        items.append(value)
        return index

    def next_id(self):
        return len(self.items)

    def ids(self):
        return range(len(self.items))

    def __len__(self):
        return len(self.items)

    def __getitem__(self, index):
        if type(index) is not int or index < 0:
            raise IndexError(f"invalid {self.id_type.__name__}: {index!r}")
        return self.items[index]

    def __setitem__(self, index, value):
        if type(index) is not int or index < 0:
            raise IndexError(f"invalid {self.id_type.__name__}: {index!r}")
        self.items[index] = value

    def __iter__(self):
        return iter(self.items)


class HashIndex:
    """Open-addressing index from a caller-supplied hash to a dense entry id.

    Linear probing, power-of-two capacity, at most 3/4 full.  The stored hash
    filters probes and lets growth rehash without reading any key.  The caller
    owns the keys and supplies equality, so one index serves byte-string and
    scalar keys alike.

    Crank: ``type HashIndex { slots: []u32, hashes: []u32, used: u32 }``; a slot
    holds ``entry + 1`` and zero means empty, so a zeroed arena slice is an
    empty table.
    """
    __slots__ = ("slots", "hashes", "used")

    def __init__(self, capacity=16):
        if type(capacity) is not int or capacity < 4 or capacity & (capacity - 1):
            raise ValueError("capacity must be a power of two, at least 4")
        self.slots = array("I", bytes(4 * capacity))
        self.hashes = array("I", bytes(4 * capacity))
        self.used = 0

    def __len__(self):
        return self.used

    def find(self, hash_value, matches):
        """Return the entry whose stored hash and key match, else NO_ID."""
        slots, hashes = self.slots, self.hashes
        mask = len(slots) - 1
        position = hash_value & mask
        while True:
            slot = slots[position]
            if slot == 0:
                return NO_ID
            if hashes[position] == hash_value and matches(slot - 1):
                return slot - 1
            position = (position + 1) & mask

    def insert(self, hash_value, entry):
        """Add an entry the caller has just failed to find."""
        if not 0 <= entry < NO_ID:
            raise OverflowError("entry ids are limited to 2**32 - 2")
        if (self.used + 1) * 4 > len(self.slots) * 3:
            self._grow()
        self._place(self.slots, self.hashes, hash_value, entry + 1)
        self.used += 1

    @staticmethod
    def _place(slots, hashes, hash_value, slot):
        mask = len(slots) - 1
        position = hash_value & mask
        while slots[position] != 0:
            position = (position + 1) & mask
        slots[position] = slot
        hashes[position] = hash_value

    def _grow(self):
        capacity = len(self.slots) * 2
        slots = array("I", bytes(4 * capacity))
        hashes = array("I", bytes(4 * capacity))
        old_hashes = self.hashes
        for position, slot in enumerate(self.slots):
            if slot != 0:
                self._place(slots, hashes, old_hashes[position], slot)
        self.slots, self.hashes = slots, hashes

    def clone(self):
        other = object.__new__(HashIndex)
        other.slots = array("I", self.slots)
        other.hashes = array("I", self.hashes)
        other.used = self.used
        return other


class U32Map:
    """Insertion-ordered map from u32 keys to u32 values.

    Crank: ``type U32Map { keys: []u32, values: []u32, index: HashIndex }``;
    entry ``i`` is ``(keys[i], values[i])`` and iteration walks the dense arrays.
    """
    __slots__ = ("keys", "values", "index")

    def __init__(self):
        self.keys = array("I")
        self.values = array("I")
        self.index = HashIndex()

    def __len__(self):
        return len(self.keys)

    def _entry(self, key):
        keys = self.keys
        return self.index.find(hash_u32(key), lambda entry: keys[entry] == key)

    def __contains__(self, key):
        return self._entry(key) != NO_ID

    def get(self, key, default=NO_ID):
        entry = self._entry(key)
        return default if entry == NO_ID else self.values[entry]

    def set(self, key, value):
        entry = self._entry(key)
        if entry != NO_ID:
            self.values[entry] = value
            return
        self.keys.append(key)       # array("I") rejects values outside u32
        try:
            self.values.append(value)
        except (OverflowError, TypeError):
            self.keys.pop()
            raise
        self.index.insert(hash_u32(key), len(self.keys) - 1)

    def items(self):
        return zip(self.keys, self.values)


class Interner:
    """Byte-string interner: equal spellings get one dense SymbolId.

    The flat storage is the portable representation: ``data`` is one byte arena,
    symbol ``s`` spans ``data[ends[s - 1]:ends[s]]`` (from zero for the first),
    and ``index`` finds a spelling by hash.  ``find_bytes`` and ``data_of`` use
    nothing else.

    Python additionally keeps ``texts`` (one canonical ``str`` per symbol) and
    a ``str`` memo, so ``intern`` costs one dict probe and every token of a
    spelling can share one string object.  Because the memo already answers
    every ``str`` lookup, ``index`` is brought up to date only when
    ``find_bytes`` needs it.  The memo, ``texts`` and that laziness are host
    accelerators; the Crank port inserts into ``index`` on every new symbol.

    Crank: ``type Interner { data: []u8, ends: []u32, index: HashIndex }``,
    all in the arena of the compilation that owns the symbols.
    """
    __slots__ = ("data", "ends", "index", "texts", "_ids", "find")

    def __init__(self):
        self.data = bytearray()
        self.ends = array("I")
        self.index = HashIndex()
        self.texts = []
        self._ids = {}
        # find(text) returns the SymbolId of an interned spelling, else None.
        # It is the memo's own lookup, so hot loops pay no Python call.
        self.find = self._ids.get

    def __len__(self):
        return len(self.ends)

    def intern(self, text):
        symbol = self._ids.get(text)
        if symbol is not None:
            return symbol
        # UTF-8 is injective, so a memo miss is a new spelling.
        encoded = text.encode("utf-8")
        symbol = len(self.ends)
        end = len(self.data) + len(encoded)
        if symbol >= NO_ID or end > U32_MAX:
            raise OverflowError("Interner is limited to u32 ids and offsets")
        self.data += encoded
        self.ends.append(end)
        self.texts.append(text)
        self._ids[text] = symbol
        return symbol

    def find_bytes(self, encoded):
        """Flat-storage lookup: the path the Crank port implements."""
        data, ends, index = self.data, self.ends, self.index
        for symbol in range(len(index), len(ends)):
            index.insert(hash_bytes(data[ends[symbol - 1] if symbol else 0:ends[symbol]]), symbol)
        size = len(encoded)

        def matches(entry):
            end = ends[entry]
            start = ends[entry - 1] if entry else 0
            return end - start == size and data[start:end] == encoded

        return index.find(hash_bytes(encoded), matches)

    def data_of(self, symbol):
        if type(symbol) is not int or not 0 <= symbol < len(self.ends):
            raise IndexError(f"invalid SymbolId: {symbol!r}")
        return bytes(self.data[self.ends[symbol - 1] if symbol else 0:self.ends[symbol]])

    def text(self, symbol):
        if type(symbol) is not int or symbol < 0:
            raise IndexError(f"invalid SymbolId: {symbol!r}")
        return self.texts[symbol]

    def clone(self):
        """Independent copy that keeps every existing SymbolId."""
        other = object.__new__(Interner)
        other.data = bytearray(self.data)
        other.ends = array("I", self.ends)
        other.index = self.index.clone()
        other.texts = list(self.texts)
        other._ids = dict(self._ids)
        other.find = other._ids.get
        return other

    def extends(self, base):
        """True when every SymbolId of ``base`` names the same spelling here."""
        count = len(base.ends)
        if len(self.ends) < count:
            return False
        size = base.ends[count - 1] if count else 0
        return self.ends[:count] == base.ends and self.data[:size] == base.data[:size]


class BitSet:
    """Fixed-capacity set of dense ids with word-level set algebra.

    The in-place operations return whether the receiver changed, which is the
    termination test of a dataflow fixed point.

    Crank: ``type BitSet { words: []u64, size: u32 }``; bit ``i`` is bit
    ``i % 64`` of ``words[i / 64]``, and bits at or above ``size`` stay zero.
    """
    __slots__ = ("size", "words")

    def __init__(self, size):
        if type(size) is not int or not 0 <= size <= U32_MAX:
            raise ValueError("BitSet size must be a u32")
        self.size = size
        self.words = array("Q", bytes(8 * ((size + 63) >> 6)))

    def _check(self, index):
        if type(index) is not int or not 0 <= index < self.size:
            raise IndexError(f"bit {index!r} is outside a BitSet of {self.size}")

    def _same(self, other):
        if type(other) is not BitSet or other.size != self.size:
            raise ValueError("BitSet operands must have the same size")
        return other.words

    def __contains__(self, index):
        return (type(index) is int and 0 <= index < self.size
                and (self.words[index >> 6] >> (index & 63)) & 1 == 1)

    def add(self, index):
        self._check(index)
        word = self.words[index >> 6]
        updated = word | (1 << (index & 63))
        self.words[index >> 6] = updated
        return updated != word

    def discard(self, index):
        self._check(index)
        word = self.words[index >> 6]
        updated = word & ~(1 << (index & 63))
        self.words[index >> 6] = updated
        return updated != word

    def union_with(self, other):
        words, changed = self.words, False
        for position, theirs in enumerate(self._same(other)):
            mine = words[position]
            if mine | theirs != mine:
                words[position] = mine | theirs
                changed = True
        return changed

    def intersect_with(self, other):
        words, changed = self.words, False
        for position, theirs in enumerate(self._same(other)):
            mine = words[position]
            if mine & theirs != mine:
                words[position] = mine & theirs
                changed = True
        return changed

    def difference_with(self, other):
        words, changed = self.words, False
        for position, theirs in enumerate(self._same(other)):
            mine = words[position]
            if mine & theirs:
                words[position] = mine & ~theirs
                changed = True
        return changed

    def clear(self):
        self.words = array("Q", bytes(8 * len(self.words)))

    def copy(self):
        other = object.__new__(BitSet)
        other.size = self.size
        other.words = array("Q", self.words)
        return other

    def __eq__(self, other):
        if type(other) is not BitSet:
            return NotImplemented
        return self.size == other.size and self.words == other.words

    __hash__ = None

    def __len__(self):
        return sum(word.bit_count() for word in self.words)

    def __iter__(self):
        """Yield members in ascending order."""
        for position, word in enumerate(self.words):
            base = position << 6
            while word:
                low = word & -word
                yield base + low.bit_length() - 1
                word ^= low

    def __repr__(self):
        return f"BitSet({self.size}, {list(self)})"
