"""Offline editor restart trial. Only an authenticated, exact opening can seed the editor.

The server does not import this module. The trial supplies its own private
directory. One atomic file pairs checked interfaces and opening captures.
"""
from contextlib import contextmanager
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
from stat import S_ISREG
import tempfile
from time import perf_counter_ns
from unittest.mock import patch
from weakref import ref

from crank_lang.frontend import lockfile
from crank_lang.frontend.frontend import Diagnostic, Node, Token
from crank_lang.frontend.modules import CONFIG_FILE
from crank_lang.incremental import module_cache as cache
from crank_lang.incremental.module_unit import CheckedModule, WholeProgram
from crank_lang.ir.stable_names import StableNames
from crank_lang.tooling.lsp_index import IndexStore, OpeningStore, _Sink
from crank_lang.tooling.lsp_server import name_span, short_name, signature
from crank_lang.tooling.lsp_store import Superseded

FORMAT = "crank.editor-restart.v2"
MAX_BYTES = 16 << 20
MAX_MODULES = 256
MAX_SPANS = 250_000
MAX_TABLE = 100_000
_FIELDS = (*cache._PARTS, "spellings", "targets", "reach", "direct", "warned",
           "tasks", "makes_arenas", "asks_arenas")
_ERRORS = (cache.Miss, WholeProgram, OSError, RuntimeError, ValueError, LookupError,
           TypeError, AttributeError, OverflowError)


def _require(condition):
    if not condition: raise cache.Miss


class _Writer(cache._Writer):
    """Reuse the ordered file table instead of repeating paths for every token."""

    def __init__(self, slots):
        super().__init__()
        self.slots = slots

    def _refer(self, kind, table, value, make):
        if (kind != cache._TYPE or type(value.size) not in (str, int, type(None))
                or (value.elem is not None and type(value.elem) is not cache.Ty)
                or (value.args and any(type(arg) is not cache.Ty for arg in value.args))):
            return super()._refer(kind, table, value, make)
        # Intern a type by its already-interned children, avoiding both
        # per-type JSON strings and recursive hashing of a shared type DAG.
        place = self.seen.get(id(value))
        if place is None:
            made = make(value)
            name, elem, size, args = made
            key = (name, tuple(elem) if elem is not None else None, size, tuple(map(tuple, args)))
            place = self.known.setdefault(key, len(table))
            if place == len(table): table.append(made)
            self.seen[id(value)] = place
        return [kind, place]

    def _token(self, token):
        file = self.slots[token.file] if token.file else token.file
        return [token.kind, token.text, token.start, token.end, token.line, token.col, file]


def _file(files, slot):
    _require(type(slot) is int and 0 <= slot < len(files))
    return files[slot]


class _Reader(cache._Reader):
    """Retain the module cache's fixed data vocabulary with bounded table references."""

    def __init__(self, record, constants, files):
        for key in ("tokens", "types", "constants"):
            _require(type(record[key]) is list and len(record[key]) <= MAX_TABLE)
        super().__init__(record, constants)
        self.files = files

    def token(self, place):
        _require(type(place) is int and 0 <= place < len(self.document["tokens"]))
        if place not in self.tokens:
            kind, text, start, end, line, col, slot = self.document["tokens"][place]
            file = slot if slot is None or slot == "" else _file(self.files, slot)
            self.tokens[place] = Token(kind, text, start, end, line, col, file)
        return self.tokens[place]

    def type(self, place):
        _require(type(place) is int and 0 <= place < len(self.document["types"]))
        return super().type(place)

    def constant(self, place):
        _require(type(place) is int and 0 <= place < len(self.document["constants"]))
        return super().constant(place)


def _compiler():
    # The trial's own schema and code are outside crank_lang.
    return [cache.compiler_digest(), sha256(Path(__file__).read_bytes()).hexdigest()]


def _config(store):
    _, lock, config = lockfile.lock_place(store.entry)
    paths = [lock]
    if config is not None: paths.append(config)
    if store.transitive:
        paths.extend(root / CONFIG_FILE for root in store.named.values())
    files = {}
    for path in dict.fromkeys(paths):
        try:
            _require(S_ISREG(path.stat().st_mode))
            raw = path.read_bytes()
        except FileNotFoundError:
            _require(not path.is_symlink())
            files[str(path)] = None
        else: files[str(path)] = [str(path.resolve()), sha256(raw).hexdigest()]
    return dict(files=files, transitive=store.transitive, pins=store.lock_sha256,
                permissions=store.permissions.identity if store.permissions is not None else None,
                roots=[[name, str(root)] for name, root in store.named.items()])


def _eligible(store):
    _require(type(store) is OpeningStore and not store.ownership and not lockfile.unlocked())
    _require(set(store.buffers) == {str(store.entry)})
    _require(store.entry.is_file() and store.entry.read_bytes() == store.buffers[str(store.entry)].encode("utf-8"))


def _complete(store):
    _eligible(store)
    _require(store.turn == 1 and store.modules_checked and store.found is None
             and not store.pins_differ and not store.c_inputs)
    _require(0 < len(store.files) == len(store.modules) <= MAX_MODULES)
    _require(set(store.files) == store.modules.keys() == store.sources.keys())
    _require(store.buffers[str(store.entry)] == store.sources[store.entry])


def _generation(files, digests):
    ordered = [(file, digests[file]) for file in files]
    return sha256(json.dumps(ordered, separators=(",", ":")).encode()).hexdigest()


def _navigation_digest(path, generation, record):
    # An importer can retain its interface while a target moves in another
    # file. Bind each capture to the entire source generation, including
    # positions that would still be in bounds after such a move.
    fields = [str(path), generation, record["indexes"], record["generic"],
              record["occurrences"], record["closures"]]
    return sha256(json.dumps(fields, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def _encode(store, path, generation, slots):
    module = store.modules[path]
    version, capture = store.opening_parts[path]
    _require(version is module.graph_version)
    sink, forms, generic, reach = capture
    _require(reach == module.reach and sink.file == str(path))
    _require(all(store.modules[dep] is module.used[dep] for dep in module.reach))
    # Keep one copy of each list shared between declaration forms.
    headers, indexes = [], []
    for form in forms:
        if not headers or form is not headers[-1]: headers.append(form)
        indexes.append(len(headers) - 1)
    writer = _Writer(slots)
    facts = {name: getattr(module, name) for name in _FIELDS}
    traits = {name: {method: form.value for method, form in methods.items()}
              for name, methods in module.tables["trait_table"].items()}
    facts["tables"] = {**module.tables, "trait_table": traits}
    warnings = [(d.code, d.message, d.token, d.hint, d.notes, d.follows) for d in module.warnings]
    data = writer.value((facts, warnings, headers, sink.missing_texts, store.parsed_helpers.get(path)))
    _require(max(len(writer.types), len(writer.tokens), len(writer.constants)) <= MAX_TABLE)
    occurrences = {
        file: [(start, end, hover, None if target is None else (slots[target[0]], target[1], target[2]))
               for start, end, hover, target in items]
        for file, items in sink.occurrences.items()}
    closures = [((slots[file], start, end), label) for (file, start, end), label in sink.closures.items()]
    record = dict(source=module.source, data=data, types=writer.types, tokens=writer.tokens,
                  constants=writer.constants, indexes=indexes, generic=generic,
                  occurrences=occurrences, closures=closures)
    record["navigation_digest"] = _navigation_digest(path, generation, record)
    return record


def _remaining_spans(parts):
    """Charge all captures already resident, including new checks in a partial restore."""
    remaining = MAX_SPANS
    for _, (sink, _, _, _) in parts.values():
        remaining -= len(sink.closures) + sum(map(len, sink.occurrences.values()))
        _require(remaining >= 0)
    return remaining


def _document(store):
    _complete(store)
    _require(store.opening_parts is not None and store.opening_parts.keys() == store.modules.keys())
    _remaining_spans(store.opening_parts)
    files = list(map(str, store.files))
    slots = {name: index for index, name in enumerate(files)}
    generation = _generation(files, store.digests)
    return dict(format=FORMAT, compiler=_compiler(), files=files,
                names=list(store.names()), digests=store.digests, config=_config(store),
                modules=[_encode(store, path, generation, slots) for path in store.files])


def save(store, folder, *, stop=None, stats=None):
    """Atomically publish a complete initial opening. Never persist an overlay."""
    try:
        start = perf_counter_ns()
        document = _document(store)
        packed = perf_counter_ns()
        body = json.dumps(document, allow_nan=False, separators=(",", ":")).encode()
        del document
        if stats is not None:
            stats.update(encoded_bytes=len(body) + 65, pack_ms=(packed - start) / 1e6,
                         serialize_ms=(perf_counter_ns() - packed) / 1e6)
        if len(body) + 65 > MAX_BYTES: raise cache.Miss("record byte limit")
        tag = cache.seal(cache.cache_key(), body)
        directory = Path(folder)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(tag + b"\n")
                stream.write(body)
            if stop is not None and stop(): raise Superseded
            os.replace(temporary, directory / "restart.json")
        finally:
            Path(temporary).unlink(missing_ok=True)
        return True
    except _ERRORS as error:
        if stats is not None:
            stats["write_failure"] = type(error).__name__
            if isinstance(error, cache.Miss) and error.args:
                stats["write_failure"] = str(error)
        return False


def _unique(items):
    result = dict(items)
    _require(len(result) == len(items))
    return result


def _read(folder):
    path = Path(folder) / "restart.json"
    info = path.lstat()
    _require(S_ISREG(info.st_mode) and info.st_size <= MAX_BYTES)
    with path.open("rb") as stream:
        text = stream.read(MAX_BYTES + 1)
    _require(65 < len(text) <= MAX_BYTES and text[64] == 10)
    body = text[65:]
    _require(hmac.compare_digest(cache.seal(cache.cache_key(), body), text[:64]))
    data = json.loads(body, object_pairs_hook=_unique, parse_constant=_miss)
    _require(data.keys() == {"format", "compiler", "files", "names", "digests", "config", "modules"})
    _require(data["format"] == FORMAT and data["compiler"] == _compiler())
    _require(0 < len(data["files"]) == len(data["names"]) == len(data["modules"]) <= MAX_MODULES)
    return data


def _prepare(store, data):
    _require(all(type(data[key]) is list for key in ("files", "names", "modules")))
    _require(all(type(name) is str for name in data["names"]))
    files = [Path(name) for name in data["files"]]
    _require(files[0] == store.entry and len(set(files)) == len(files))
    _require(all(path.is_absolute() for path in files))
    _require(set(data["files"]) == data["digests"].keys())
    store.files[:] = files
    store.numbers = {path: slot for slot, path in enumerate(files)}
    store.checked_names = names = tuple(data["names"])
    store.keeps_calls = data["config"]["permissions"] is not None
    constants, captures = {}, []
    for slot, (path, record) in enumerate(zip(files, data["modules"], strict=True)):
        if store.stop is not None and store.stop(): raise Superseded
        _require(record.keys() == {"source", "data", "types", "tokens", "constants", "indexes",
                                   "generic", "occurrences", "closures", "navigation_digest"})
        # The module cache reader accepts only fixed compiler data tags.
        reader = _Reader(record, constants, data["files"])
        facts, warnings, headers, missing, helpers = reader.value(record["data"])
        _require(facts.keys() == set(_FIELDS))
        _require(type(facts["spellings"]) is list and all(
            type(name) is str and type(token) is Token for name, token in facts["spellings"]))
        _require(type(facts["forms"]) is dict and all(type(node) is Node for node in facts["forms"].values()))
        _require(type(facts["reach"]) is tuple and type(facts["direct"]) is tuple)
        _require(type(facts["targets"]) is dict and set(facts["targets"].values()) <= store.numbers.keys())
        module = CheckedModule(path, record["source"], facts["spellings"], facts["targets"])
        for name in _FIELDS: setattr(module, name, facts[name])
        _require(all(type(value) is bool for value in (module.tasks, module.asks_arenas, module.makes_arenas)))
        module.files = list(data["files"])
        module.names = StableNames((*names[:slot], "", *names[slot + 1:]))
        module.warnings = [Diagnostic(*warning) for warning in warnings]
        module.tables["trait_table"] = {
            trait: {method: module.forms[key] for method, key in methods.items()}
            for trait, methods in module.tables["trait_table"].items()}
        if module.tasks: store.tasks.add(path)
        if helpers is not None:
            _require(helpers[0] == module.source)
            store.parsed_helpers[path] = helpers
        store.modules[path] = module
        # These tables are already materialized in this module. Release
        # their JSON containers before expanding the next module.
        for key in ("data", "tokens", "types", "constants"): del record[key]
        captures.append((record, headers, missing))
    for module in store.modules.values():
        _require(module.path not in module.reach and len(set(module.reach)) == len(module.reach))
        module.used = {path: store.modules[path] for path in module.reach}
        _require(set(module.direct) <= module.used.keys())
    return captures


def _attach(store, captures, original, relocated):
    files = list(map(str, store.files))
    generation = _generation(files, original)
    # Saved offsets are valid only in unchanged files. The selective arm
    # can replace a direct call target with an independently resolved one.
    lengths = {str(path): len(text) for path, text in store.sources.items() if path not in store.opening_parts}
    remaining = _remaining_spans(store.opening_parts)

    def valid(file, start, end):
        _require(type(start) is int and type(end) is int and 0 <= start < end <= lengths.get(file, 0))

    parts = dict(store.opening_parts)
    for path, (record, headers, missing) in zip(store.files, captures, strict=True):
        _require(record["navigation_digest"] == _navigation_digest(path, generation, record))
        if path in parts: continue
        module = store.modules[path]
        indexes, generic = record["indexes"], record["generic"]
        _require(type(generic) is bool and len(indexes) == (2 if generic else 3))
        _require(1 <= len(headers) <= len(indexes))
        _require(all(type(i) is int and 0 <= i < len(headers) for i in indexes))
        _require(set(indexes) == set(range(len(headers))))
        _require(type(missing) is set and all(type(name) is str for name in missing))
        _require(all(type(form) is list and all(type(node) is Node for node in form) for form in headers))
        forms = tuple(headers[i] for i in indexes)
        sink = _Sink(None, str(path), frozenset())
        sink.reached_bodies, sink.missing_texts = True, missing
        for file, items in record["occurrences"].items():
            remaining -= len(items)
            _require(remaining >= 0 and file in lengths)
            resolved = sink.occurrences[file] = []
            for start, end, hover, target in items:
                valid(file, start, end)
                _require(type(hover) is str)
                if target is not None:
                    _require(type(target) is list and len(target) == 3)
                    target = _file(files, target[0]), target[1], target[2]
                    _require(type(target[1]) is type(target[2]) is int)
                    if path == store.entry and target in relocated:
                        target = relocated[target]
                    else:
                        valid(*target)
                resolved.append((start, end, hover, target))
        remaining -= len(record["closures"])
        _require(remaining >= 0)
        for site, signature in record["closures"]:
            _require(type(site) is list and len(site) == 3 and type(signature) is str)
            site = _file(files, site[0]), site[1], site[2]
            valid(*site)
            sink.closures[site] = signature
        parts[path] = module.graph_version, (sink, forms, generic, module.reach)
    store.opening_parts = parts


def _miss(*args, **kwargs):
    raise cache.Miss


def _call_targets(store, previous):
    """Relocate direct calls to ordinary functions only. No saved source is needed."""
    file = str(previous.path)
    text = store.sources[previous.path]
    current = store.modules[previous.path]
    entry = store.modules[store.entry]
    targets = {}
    for name in entry.items[previous.path]:
        old, new = previous.forms[name], current.forms[name]
        _require(old.kind == new.kind == "fn" and old.token.file == new.token.file == file)
        _require(old.token.text == new.token.text == "fn" and signature(old) == signature(new))
        # Accept the canonical old spelling only when the authenticated
        # reference actually points there. Unmatched spans fail in _attach.
        short = short_name(name)
        start = old.token.end + 1
        key = file, start, start + len(short)
        span = name_span(text, new.token.start, name)
        _require(short.isidentifier() and span is not None and text[slice(*span)] == short)
        _require(key not in targets)
        targets[key] = file, *span
    return targets


def _partial_check(store, data, stats, selective, relocated, entry_files):
    """Check independent changed dependencies and validate or recheck their sole importer."""
    start, check = store._start, store._check
    fresh, times = {}, {}

    def discover():
        start()
        changed = [Path(file) for file, digest in store.digests.items() if data["digests"][file] != digest]
        if not changed: return
        _require(len(store.modules) > 2)
        entry = store.modules[store.entry]
        providers = set(changed)
        # Only the entry may depend on a changed file. This also excludes
        # changes where one edited provider imports another, even indirectly.
        _require(providers <= set(entry.direct))
        _require(providers <= {file for name, file in entry.targets.items() if name.startswith("project:")})
        _require(all(providers.isdisjoint(module.reach) for module in store.modules.values() if module is not entry))
        reuse = selective
        for path in changed:
            previous = store.modules[path]
            _require(path.parent == store.entry.parent)
            _require(previous.source != store.texts[path] and previous.targets == store.targets[path][1])
            _require([s[0] for s in previous.spellings] == [s[0] for s in store.targets[path][0]])
            # Every provider must qualify before the entry can be retained.
            # ModuleStore._current_below still compares all inferred facts and
            # used declarations. Never retain tokens from any changed source.
            reuse = (reuse and store.numbers[path] not in entry_files and bool(entry.items.get(path))
                     and all(f.kind == "fn" and not f.children for f in previous.forms.values()))
        for item in (changed if reuse else [*changed, store.entry]):
            fresh[item] = store.modules.pop(item)
            if item not in store.parsed: store.parsed_helpers.pop(item, None)

    def recheck(path):
        if path == store.entry and fresh and path not in fresh:
            # The normal semantic check requested a fresh importer.
            fresh[path] = store.modules[path]
        _require(path in fresh)
        # Discovering dependencies can recurse from the entry into the
        # provider. Charge that nested interval only to the provider.
        before = sum(times.values())
        started = perf_counter_ns()
        check(path)
        times[path.name] = perf_counter_ns() - started - (sum(times.values()) - before)

    store._start, store._check = discover, recheck
    try: result = store.check_resident()
    finally: del store._start, store._check
    _require(set(store.opening_parts) == fresh.keys() and set(result.modules) == set(map(str, fresh)))
    if fresh:
        _require(len(fresh) < len(store.modules))
        providers = fresh.keys() - {store.entry}
        for path in providers:
            _require(fresh[path].declares_the_same(store.modules[path]))
        if store.entry in fresh:
            old, current = fresh[store.entry], store.modules[store.entry]
            _require(old.targets == current.targets and old.direct == current.direct and old.reach == current.reach)
        else:
            _require(selective)
            for path in providers:
                # The file is part of each key. Same-spelled declarations
                # at identical byte positions in siblings must stay distinct.
                relocated.update(_call_targets(store, fresh[path]))
        if stats is not None:
            stats["module_check_ms"] = {name: ns / 1e6 for name, ns in times.items()}
    return result


def _restore(entry, buffers, folder, stop=None, stats=None, *, partial=False, selective=False):
    store = OpeningStore(entry, buffers)
    # Keep the normal shared text facts private until discovery succeeds.
    store.ownership, store.stop, store.facts = False, stop, {}
    _eligible(store)
    start = perf_counter_ns()
    data = _read(folder)
    decoded = perf_counter_ns()
    relocated = {}
    entry_files = {token[-1] for token in data["modules"][0]["tokens"]} if selective else set()
    captures = _prepare(store, data)
    prepared = perf_counter_ns()
    # Discovery resolves current targets, policy, permissions and pins.
    # An edit must not use a previous interface to validate old spans.
    if partial or selective:
        result = _partial_check(store, data, stats, selective, relocated, entry_files)
    else:
        store._check = store._parse = _miss
        try: result = store.check_resident()
        finally: del store._check, store._parse
        _require(not result.modules)
    _complete(store)
    _require(not result.diagnostics and list(store.names()) == data["names"])
    changed = {file for file, digest in store.digests.items() if data["digests"][file] != digest}
    _require(changed == set(result.modules) - {str(store.entry)})
    _require(_config(store) == data["config"])
    validated = perf_counter_ns()
    _attach(store, captures, data["digests"], relocated)
    if stats is not None:
        stats.update(decode_ms=(decoded - start) / 1e6, prepare_ms=(prepared - decoded) / 1e6,
                     validate_ms=(validated - prepared) / 1e6, attach_ms=(perf_counter_ns() - validated) / 1e6)
    if stop is not None and stop(): raise Superseded
    store.stop = None
    return result, store


def restore(entry, buffers, folder):
    """A fully validated OpeningStore with private captures, or None for a fresh opening."""
    try: return _restore(entry, buffers, folder)[1]
    except _ERRORS: return None


class _RestartIndex(IndexStore):
    """Use the existing checked relocation proof after a private dependency edit."""

    def entry_definition(self, store, file, offset, stop, sources):
        if store.prior_entry is not None:
            # The direct lookup would discard the saved entry by rechecking
            # its body. The normal join can relocate that entry, and falls
            # back to a check if any affected declaration no longer matches.
            return None
        return super().entry_definition(store, file, offset, stop, sources)


@contextmanager
def installed(server, folder, stats, *, publish=True, partial=False, selective=False):
    """Offer restart on one eligible open in an isolated profiling process."""
    stores, original = server.stores, server.stores.check
    restored = None

    def check(entry, buffers, make, ownership=True, *, stop=None, first_factory=None):
        nonlocal restored

        def normal():
            result = original(entry, buffers, make, ownership, stop=stop, first_factory=first_factory)
            if result is not None and restored is not None and result[1] is restored():
                store = result[1]
                # Installing an index at restore time would suppress the
                # capture of the first edit. Wait for the proof inputs.
                if store.index is None and store.prior_entry is not None:
                    store.index = _RestartIndex()
            return result

        if (not make or ownership or stores.held or not stores.limit or stores.refresh != 1
                or first_factory is not OpeningStore):
            return normal()
        start = perf_counter_ns()
        try:
            answer, store = _restore(entry, buffers, folder, stop, stats, partial=partial, selective=selective)
        except _ERRORS as error:
            stats["miss"] = type(error).__name__
        else:
            restored = ref(store)
            store.parse_cache = stores.parse_cache
            stores.facts.update(store.facts)
            store.facts = stores.facts
            stores.held[entry] = [store, stores.refresh]
            stats.update(status="partial" if answer.modules else "hit", modules=len(store.modules),
                         rechecked=len(answer.modules), checked_files=[Path(name).name for name in answer.modules])
            return answer, store
        finally:
            stats["read_ms"] = (perf_counter_ns() - start) / 1e6

        result = normal()
        start = perf_counter_ns()
        if result is not None and not result[0].diagnostics and (stop is None or not stop()):
            stats.update(modules=len(result[1].modules), rechecked=len(result[0].modules))
            if publish and save(result[1], folder, stop=stop, stats=stats): stats["status"] = "saved"
        stats["write_ms"] = (perf_counter_ns() - start) / 1e6
        return result

    stats.update(status="miss", read_ms=0, write_ms=0, bytes=0)
    with patch.object(stores, "check", check):
        yield
    if stats["status"] in ("saved", "hit", "partial"):
        try: stats["bytes"] = (Path(folder) / "restart.json").stat().st_size
        except OSError: pass
