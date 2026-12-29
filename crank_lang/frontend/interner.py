"""String interning shared by the parser and the dense compiler data structures."""
from array import array

U32_MAX = 0xFFFFFFFF
NO_ID = U32_MAX

if array("I").itemsize != 4 or array("Q").itemsize != 8:  # pragma: no cover
    raise ImportError("compiler_data requires 32-bit 'I' and 64-bit 'Q' arrays")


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
    __slots__ = ("data", "ends", "_index", "texts", "_ids", "find")

    def __init__(self):
        self.data = bytearray()
        self.ends = array("I")
        self._index = None
        self.texts = []
        self._ids = {}
        # find(text) returns the SymbolId of an interned spelling, else None.
        # It is the memo's own lookup, so hot loops pay no Python call.
        self.find = self._ids.get

    @property
    def index(self):
        # The parser and its clones use only the text memo. Allocate the
        # portable hash table on the first byte lookup or explicit inspection.
        if self._index is None:
            from crank_lang.frontend.compiler_data import HashIndex
            self._index = HashIndex()
        return self._index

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
        from crank_lang.frontend.compiler_data import hash_bytes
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
        other._index = None if self._index is None else self._index.clone()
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
