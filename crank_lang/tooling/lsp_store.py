"""What lets the language server answer an edit from a ModuleStore, and make the symbol index later.

A store says fast that a program has no fault, or which faults one module of it has. The server then publishes that, and puts a Later
in place of the Analysis. Whoever reads an analysis through Analyses gets the finished one: of the text that was
checked, never of an older one.
"""
from hashlib import sha256

from crank_lang.frontend.frontend import _TASK_FORMS_PARSED, clone_ast
from crank_lang.frontend.modules import ParseCache
from crank_lang.incremental.module_faults import FaultStore, Refused
from crank_lang.incremental.module_store import WholeProgram, source_words

MAX_STORES = 4  # programs whose checked modules are kept: those of the entries that were edited last
MAX_FACTS = 4096  # files whose text the stores of one session share: beyond it they are read as if new


class Superseded(BaseException):
    """The analysis is not needed any more. No handler for faults of a program may take it for one."""


class NeedsWhole(Exception):
    """An answer does not follow from the parts of the modules (lsp_index). later: the state that was asked, if it was made of them."""

    def __init__(self, later=None):
        super().__init__("the ordinary analysis")
        self.later = later


def error_text_uses(tree, *, words=None):
    """Program-wide error helpers named by this unmodified parse tree."""
    from crank_lang.frontend.error_handlers import _TEXT_NAMING_KINDS, TEXT_INTRINSICS, _values_found

    if any(node.value in TEXT_INTRINSICS for node in tree.children):
        raise NeedsWhole  # a declaration shadows a helper name
    # A store has already searched for these spellings. Limit the walk to
    # candidates present in this source so it can stop after the last hit.
    wanted = TEXT_INTRINSICS if words is None else words.intersection(TEXT_INTRINSICS)
    return _values_found(tree.children, _TEXT_NAMING_KINDS, wanted)


class EditorParseCache(ParseCache):
    """Offer the ordinary loader's pristine syntax to the module and index passes.

    A module check needs to know whether *this* source used a task or time
    form, even when a previous source already set the process-wide flag.
    Retain that bit with the tree so it shares its revision and eviction.
    """

    def __init__(self, **options):
        super().__init__(**options)
        self.store_hits = self.store_misses = 0
        self.share_edit = self.edit_copy = None
        self._preflighting = False

    def preflight(self, path, source):
        """Check syntax only. No caller receives a tree it can mutate.

        On a miss keep the parser's result itself. On a hit no private
        copy is needed either. A check gets a clone unless the first
        module store takes exclusive ownership via offer_opening.
        """
        self._preflighting = True
        try:
            self.parse(path, source)
        finally:
            self._preflighting = False

    def _parse(self, path, source, **options):
        before, _TASK_FORMS_PARSED[0] = _TASK_FORMS_PARSED[0], False
        try:
            return super()._parse(path, source, **options)
        finally:
            _TASK_FORMS_PARSED[0] |= before

    def _retain(self, key, result):
        return (result if self._preflighting else clone_ast(result)), _TASK_FORMS_PARSED[0]

    def _restore(self, key, held):
        tree, tasks = held
        result = tree if self._preflighting else clone_ast(tree)
        _TASK_FORMS_PARSED[0] |= tasks
        return result

    def take_unchecked(self, store):
        """Salvage pristine syntax from a discarded first-open store.

        ModuleStore pops a tree before giving it to the checker. Only the
        untouched parses left by interrupted discovery may enter this cache.
        Keys use the decoded text digest, since disk bytes may include CRLF.
        """
        pending = getattr(store, "parsed", {})
        while pending:
            path, tree = pending.popitem()
            key = str(path), bytes.fromhex(store.texts[path])
            old = self._by_path.get(key[0])
            if old == key:
                continue
            if old is not None:
                self._discard(old)
            self._by_path[key[0]] = key
            self._entries[key] = tree, path in store.tasks
            self._trim()

    def cached_error_text_uses(self, path, text_digest):
        # The index needs just the names. Inspect pristine syntax in place
        # without lending the tree to a caller or copying the module again.
        held = self._entries.get((str(path), bytes.fromhex(text_digest)))
        return None if held is None else error_text_uses(held[0])

    def offer_opening(self, path):
        """Hand the first entry's preview to its only consumer this refresh.

        As on an ordinary first open, the store owns the mutable tree. Drop
        all cache references before offering it. for_store still requires a
        matching path and text digest, and the refresh releases an unused offer.
        """
        key = self._by_path.get(path)
        if key is None: return
        tree, tasks = self._entries[key]
        self._discard(key)
        self.edit_copy = key, tree, tasks

    def offer_edit(self, path, text_digest, tree, tasks):
        """Pass one pristine copy to an importer in the same refresh."""
        key = str(path), bytes.fromhex(text_digest)
        if key in self._entries: return  # ordinary hits already get private trees
        try: copy = clone_ast(tree)
        except RecursionError: return  # the importer can parse independently
        self.edit_copy = key, copy, tasks

    def for_store(self, path, text_digest):
        # The store already hashed its decoded text. Its disk byte digest
        # can differ after newline conversion. Never populate the cache on
        # a miss here, or each keystroke would evict a loader snapshot.
        key = str(path), bytes.fromhex(text_digest)
        if self.edit_copy is not None and self.edit_copy[0] == key:
            _, tree, tasks = self.edit_copy
            self.edit_copy = None
            self.store_hits += 1
            _TASK_FORMS_PARSED[0] |= tasks
            return tree
        held = self._entries.get(key)
        if held is not None:
            try:
                result = self._restore(key, held)
            except RecursionError:
                # A deep tree can be parsed even when it cannot be copied.
                self._discard(key)
            else:
                self.store_hits += 1
                return result
        self.store_misses += 1
        return None


class DiscoveryCache:
    """Private parse view for rediscovering a previously checked import graph.

    Give the resolver the original imports, declaration signatures and
    parser metadata (including implicit enum dependencies). Only a matching
    graph can be reused. These copies must never reach the checker or index.
    """

    collect_identities = False

    def __init__(self, cache, previous):
        self.cache, self.previous = cache, previous

    def parse(self, path, source):
        if self.previous.get(str(path)) == source:
            held = self.cache._entries.get((str(path), sha256(source.encode()).digest()))
            if held is not None:
                from copy import deepcopy
                tree, tasks = held
                _TASK_FORMS_PARSED[0] |= tasks
                # Preserve aliases in the private copy, including references
                # to functions from traits. Never strip the cached tree.
                bodies = {id(node.children): [] for node in tree.children if node.kind == "fn"}
                return deepcopy(tree, bodies)
        return self.cache.parse(path, source)


class BufferStore(FaultStore):
    """A FaultStore that reads the open buffers before the disk, as the loader of the server does."""

    captured = None  # optional spans from the latest module checks
    # Edits replace Later before either entry has necessarily built an
    # index. Keep the donor hint with the graph, without retaining it.
    opening_importer = None
    refreshed_inputs = ()  # disk modules rechecked before workspace references
    # Stores.facts: (file, whether a buffer) -> what read_file last made of
    # it in any store of the session. A new store starts with an empty held.
    facts = None

    def clear_capture(self):
        if self.captured is not None:
            self.captured.clear()

    def __init__(self, entry, buffers):
        super().__init__(entry)
        self.buffers, self.from_buffers = buffers, set()
        self.turn, self.index = 0, None  # turn: counts the checks, as a Later belongs to one of them; index: lsp_index.IndexStore

    def _parse(self, path):
        program = super()._parse(path)
        # Importers resolve different names and omit the entry's tests.
        # Only the parser's untouched syntax can cross that boundary.
        if self.parse_cache is not None and path == self.parse_cache.share_edit and path == self.entry:
            self.parse_cache.offer_edit(path, self.texts[path], program, path in self.tasks)
        return program

    def check_modules(self):
        self.turn += 1
        self.refreshed_inputs = ()
        return super().check_modules()

    def exists(self, path): return str(path) in self.buffers or super().exists(path)

    def read_file(self, path):
        text = self.buffers.get(str(path))
        if (text is not None) != (path in self.from_buffers):
            # A buffer and a file with the same bytes are not one text: only the buffer keeps its "\r\n".
            self.held.pop(path, None)
            self.from_buffers ^= {path}
        facts, held = self.facts, self.held.get(path)
        if text is None:
            # The bytes are always read and hashed. What another store of
            # this session decoded from the same bytes needs no second
            # decoding, digest or search for words.
            seed = facts.get((path, False)) if held is None and facts is not None else None
            if seed is not None: self.held[path] = seed
            try: held = super().read_file(path)
            finally:
                if seed is not None: del self.held[path]
            return self._known(path, False, held)
        # Text with one digest for its bytes and itself is the text that was
        # hashed: the same text has the same digest.
        if held is not None and held[0] == held[2] and held[1] == text: return held
        known = None if facts is None else facts.get((path, True))
        if known is not None and known[1] == text: return known
        digest = sha256(text.encode("utf-8")).hexdigest()
        if held is None or held[0] != digest:
            held = digest, text, digest, source_words(text)
        return self._known(path, True, held)

    def _known(self, path, buffer, held):
        facts = self.facts
        if facts is not None and facts.get((path, buffer)) is not held:
            if len(facts) >= MAX_FACTS and (path, buffer) not in facts: facts.clear()
            facts[path, buffer] = held
        return held


class Stores:
    """The stores of the entries under edit."""

    def __init__(self, limit, factory=BufferStore, *, parse_cache=None):
        self.parse_cache = parse_cache
        self.factory = factory
        self.limit, self.held, self.refresh = limit, {}, 0  # entry -> [store, the refresh that used it last]
        self.facts = {}  # BufferStore.facts of every store here

    def begin_refresh(self):
        self.refresh += 1
        for store, _ in self.held.values():
            store.clear_capture()

    def check(self, entry, buffers, make, ownership=True, *, stop=None, first_factory=None):
        """(What the store found, the store), or None: then the ordinary check must answer. make: whether to start one.
        ownership: whether faults of ownership count."""
        held = self.held.get(entry)
        if held is None:
            if not make or not self.limit: return None
            if len(self.held) >= self.limit:
                # Entries that one edit reaches do not push each other out.
                oldest = min(self.held, key=lambda path: self.held[path][1])
                if self.held[oldest][1] == self.refresh: return None
                del self.held[oldest]
                self.facts.clear()
            held = self.held[entry] = [(first_factory or self.factory)(entry, buffers), self.refresh]
        held[1] = self.refresh
        if held[0].crowded(): held[0] = self.factory(entry, buffers)
        held[0].parse_cache = self.parse_cache
        held[0].facts = self.facts
        held[0].ownership, held[0].stop = ownership, stop
        try: return held[0].check_resident(), held[0]
        except Superseded:
            del self.held[entry]
            raise
        except WholeProgram: return None
        except Exception:
            # The ordinary check says what is wrong, such as a file that is not text.
            del self.held[entry]
            return None
        finally:
            held[0].stop = None


class Later:
    """The Analysis of a state that a store checked, made when something asks for it."""

    stop = None                 # as in SymbolIndex
    checks = lambda self: None  # told that modules are checked again, which leaves garbage

    def __init__(self, path, found, store, analyse, ownership):
        self.path, self.analyse, self.made = path, analyse, None
        self.store, self.turn, self.whole = store, store.turn, False  # whole: made by the ordinary analysis
        # As in the Analysis: after a fault of the source nothing more is read.
        self.texts, self.digests = {str(file): text for file, text in store.sources.items()}, store.digests
        self.sources = ({str(file): store.sources[file] for file in found.read}
                        if isinstance(found, Refused) else self.texts)
        self.grouped = {path: []}  # as in the Analysis
        for diagnostic in found.diagnostics: self.grouped.setdefault(diagnostic.token.file or path, []).append(diagnostic)
        self.loaded = not isinstance(found, Refused) or found.loaded  # whether the Analysis has a program
        self.ownership = ownership and isinstance(found, Refused)  # whether the Analysis has to find a fault of ownership again
        self.audit = ownership  # after a save: whether the Analysis checks the permissions again as well

    def entry_definition(self, position, encoding):
        """Try one qualified call before constructing a cold project's index."""
        if self.made is not None or self.audit: return None
        store = self.store
        from crank_lang.tooling.lsp_index import IndexStore, OpeningStore
        if (type(store) not in (BufferStore, OpeningStore) or self.turn != store.turn
                or not store.modules_checked or any(self.grouped.values())):
            return None
        from crank_lang.tooling.lsp_server import LineIndex
        try:
            if store.index is None: store.index = IndexStore()
            if store.index.sound: return None
            self.checks()
            offset = LineIndex(self.sources[self.path]).offset(position, encoding)
            return store.index.entry_definition(store, self.path, offset, self.stop, self.texts)
        except Superseded:
            store.clear_capture()
            raise
        except Exception:
            store.clear_capture()
            return None  # The ordinary index or whole analysis must answer.

    def analysis(self):
        """The ordinary analysis after a save, else one from the parts of the modules (lsp_index), if they are enough."""
        if self.made is None:
            if self.audit: return self.complete()
            try: self.made = self._from_parts()
            except Exception: return self.complete()  # NeedsWhole, or a fault of the parts that must not cost an answer
        return self.made

    def _from_parts(self):
        from crank_lang.tooling.lsp_index import Analysis, IndexStore, ModuleAnalysis, SymbolIndex
        if not self.loaded: return Analysis(self.sources, None, SymbolIndex(self.sources), self.grouped)
        if self.store.turn != self.turn: raise NeedsWhole
        self.checks()
        index = self.store.index
        try:
            if index is None:
                index = IndexStore()
                donor = self.store.opening_importer
                importer = donor() if donor is not None else None
                if importer is not None and importer.index is not None:
                    # Keep borrowed parts private until the full join has
                    # validated their declarations for this entry.
                    index.borrow_opening(self.store, importer.index, self.stop)
                else:
                    self.store.index = index
            answer = ModuleAnalysis(self, index.index(self.store, self, self.stop))
            self.store.index = index
            return answer
        finally:
            self.store.clear_capture()

    def complete(self):
        """The ordinary analysis."""
        if not self.whole:
            self.made = self.analyse(self)
            self.whole = True
            self.sources, self.texts, self.digests, self.analyse, self.store = self.made.sources, None, None, None, None
        return self.made


def finished(held): return held.analysis() if isinstance(held, Later) else held


class Analyses(dict):
    """entry -> Analysis, where a Later is finished before anybody reads it."""

    def __getitem__(self, entry): return finished(super().__getitem__(entry))
    def get(self, entry, default=None): return finished(super().get(entry, default))
    def values(self): return map(finished, super().values())
    def items(self): return ((entry, finished(held)) for entry, held in super().items())

    def from_parts(self):
        """The states that were answered without the ordinary analysis."""
        return [held for held in super().values() if isinstance(held, Later) and held.made is not None and not held.whole and held.loaded]

    def unfinished(self, entry):
        """The Analysis or the Later of an entry, or None: both have sources."""
        return super().get(entry)
