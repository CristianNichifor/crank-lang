"""What lets the language server answer an edit from a ModuleStore, and make the symbol index later.

A store says fast that a program has no fault, and nothing more. The server then publishes that, and puts a Later
in place of the Analysis. Whoever reads an analysis through Analyses gets the finished one: of the text that was
checked, never of an older one.
"""
from hashlib import sha256

from crank_lang.incremental.module_store import WORDS, ModuleStore, WholeProgram

MAX_STORES = 4  # programs whose checked modules are kept: those of the entries that were edited last


class Superseded(BaseException):
    """The analysis is not needed any more. No handler for faults of a program may take it for one."""


class BufferStore(ModuleStore):
    """A ModuleStore that reads the open buffers before the disk, as the loader of the server does."""

    def __init__(self, entry, buffers):
        super().__init__(entry)
        self.buffers, self.from_buffers = buffers, set()

    def exists(self, path): return str(path) in self.buffers or super().exists(path)

    def read_file(self, path):
        text = self.buffers.get(str(path))
        if (text is not None) != (path in self.from_buffers):
            # A buffer and a file with the same bytes are not one text: only the buffer keeps its "\r\n".
            self.held.pop(path, None)
            self.from_buffers ^= {path}
        if text is None: return super().read_file(path)
        digest, held = sha256(text.encode("utf-8")).hexdigest(), self.held.get(path)
        if held is None or held[0] != digest:
            held = digest, text, digest, frozenset(word for word in WORDS if word in text)
        return held


class Stores:
    """The stores of the entries under edit."""

    def __init__(self, limit):
        self.limit, self.held, self.refresh = limit, {}, 0  # entry -> [store, the refresh that used it last]

    def check(self, entry, buffers, make):
        """The store when it finds no fault, else None: then the ordinary check must answer. make: whether to start one."""
        held = self.held.get(entry)
        if held is None:
            if not make or not self.limit: return None
            if len(self.held) >= self.limit:
                # Entries that one edit reaches do not push each other out.
                oldest = min(self.held, key=lambda path: self.held[path][1])
                if self.held[oldest][1] == self.refresh: return None
                del self.held[oldest]
            held = self.held[entry] = [BufferStore(entry, buffers), self.refresh]
        held[1] = self.refresh
        if held[0].crowded(): held[0] = BufferStore(entry, buffers)
        try: held[0].check_resident()
        except WholeProgram: return None
        except Exception:
            # The ordinary check says what is wrong, such as a file that is not text.
            del self.held[entry]
            return None
        return held[0]


class Later:
    """The Analysis of a state without a fault, made when something asks for it."""

    def __init__(self, path, store, analyse):
        self.path, self.analyse, self.made = path, analyse, None
        self.sources = {str(file): text for file, text in store.sources.items()}
        self.digests = store.digests

    def analysis(self):
        if self.made is None:
            self.made = self.analyse(self)
            self.sources, self.digests, self.analyse = self.made.sources, None, None
        return self.made


def finished(held): return held.analysis() if isinstance(held, Later) else held


class Analyses(dict):
    """entry -> Analysis, where a Later is finished before anybody reads it."""

    def __getitem__(self, entry): return finished(super().__getitem__(entry))
    def get(self, entry, default=None): return finished(super().get(entry, default))
    def values(self): return map(finished, super().values())
    def items(self): return ((entry, finished(held)) for entry, held in super().items())

    def unfinished(self, entry):
        """The Analysis or the Later of an entry, or None: both have sources."""
        return super().get(entry)
