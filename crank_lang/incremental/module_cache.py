"""A ModuleStore on disk, for crank check.

docs/design/module-interfaces-design.md, sections 5 and 6. One folder belongs to one entry file. The
index says for each module what its check read, so a check without a change reads nothing else. What an
importer reads of a module is in a file of its own, named by the digest of its content: an edited module
gets a new file, and the old one stays for as long as an importer was checked against it.

The files hold plain data only, so reading one runs no code. A file that is gone, damaged or from another
compiler is a miss, and the program is checked again.
"""
from functools import cached_property
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import sys
import tempfile

from crank_lang.frontend.frontend import Diagnostic, Node, StaticTable, Token, Ty
from crank_lang.incremental.module_store import Checked, ModuleStore, WholeProgram
from crank_lang.incremental.module_unit import CheckedModule
from crank_lang.ir.stable_names import StableNames
from crank_lang.semantics.affine import Affine
from crank_lang.semantics.arena_provenance import Atom, Summary
from crank_lang.semantics.interface_facts import ImportedFunction
from crank_lang.semantics.module_interface import digest

FORMAT = "crank.check.v1"
FOLDER = ".crank-cache"
COMPILER = Path(__file__).resolve().parents[1]
_NODE, _TYPE, _LIST, _TUPLE, _DICT, _SET, _FROZEN, _AFFINE, _TABLE, _TOKEN, _BYTES, _ATOM, _SUMMARY, _FACTS, _PATH = range(15)
_PLAIN = frozenset({str, int, bool, float, type(None)})
_SUMMARY_FIELDS = tuple(Summary.__dataclass_fields__)
_FACT_FIELDS = tuple(ImportedFunction.__dataclass_fields__)
# What an importer, or a check of the module itself against a changed import, reads of a module.
_PARTS = ("forms", "mentions", "imported", "constant_names", "implementations", "error_enums", "hosts", "tables", "named", "items", "calls")


class Miss(Exception):
    """The files cannot be used."""


def cache_key():
    """The secret of this user that seals an index, made on first use and kept outside every project.

    A cache that came with a project was sealed with another key, so it is a miss: its results cannot stand in for a check."""
    path = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "crank" / "cache-key"
    try: key = path.read_bytes()
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, made = tempfile.mkstemp(dir=path.parent)  # mode 0600
        try:
            with os.fdopen(handle, "wb") as stream: stream.write(os.urandom(32))
            # A link never replaces the key another check made first, and no reader sees half a key.
            try: os.link(made, path)
            except FileExistsError: pass
        finally: Path(made).unlink(missing_ok=True)
        key = path.read_bytes()
    if len(key) < 32: raise Miss
    return key


def seal(key, body): return hmac.new(key, body, sha256).hexdigest().encode()


def compiler_digest():
    """Every source of the compiler, and the Python that runs it: another compiler must not read old results."""
    held = sha256(f"{FORMAT} {sys.version} {sys.implementation.cache_tag}".encode())
    for path in sorted(COMPILER.rglob("*.py")):
        source = path.read_bytes()
        held.update(f"\0{path.relative_to(COMPILER).as_posix()} {len(source)}\0".encode() + source)
    return held.hexdigest()


class _Writer:
    """Trees, types and facts as JSON. A list starts with the number of its kind; types, tokens and constants stand in tables."""

    def __init__(self):
        self.types, self.tokens, self.constants = [], [], []
        self.seen, self.known = {}, {}

    def _refer(self, kind, table, value, make):
        # The values stay alive while they are written, so an id names one of them.
        place = self.seen.get(id(value))
        if place is None:
            made = make(value)
            text = json.dumps(made) if kind != _TOKEN else None
            place = self.known.get((kind, text)) if text is not None else None
            if place is None: place = len(table); table.append(made)
            if text is not None: self.known[kind, text] = place
            self.seen[id(value)] = place
        return [kind, place]

    def value(self, value):
        kind = value.__class__
        if kind in _PLAIN: return value
        if kind is Node:
            return [_NODE, value.kind, self._refer(_TOKEN, self.tokens, value.token, self._token)[1], self.value(value.value),
                    [self.value(child) for child in value.children], {key: held if held.__class__ in _PLAIN else self.value(held) for key, held in value.attrs.items()}]
        if kind is Ty: return self._refer(_TYPE, self.types, value, lambda ty: [ty.name, self.value(ty.elem), self.value(ty.size), [self.value(part) for part in ty.args]])
        if kind is list: return [_LIST, *map(self.value, value)]
        if kind is tuple: return [_TUPLE, *map(self.value, value)]
        if kind is dict:
            if all(key.__class__ is str for key in value): return {key: self.value(held) for key, held in value.items()}
            return [_DICT, *([self.value(key), self.value(held)] for key, held in value.items())]
        if kind is set or kind is frozenset: return [_SET if kind is set else _FROZEN, *sorted(map(self.value, value), key=json.dumps)]
        if kind is Token: return self._refer(_TOKEN, self.tokens, value, self._token)
        if kind is StaticTable: return self._refer(_TABLE, self.constants, value, lambda table: [table.name, self.value(table.ty), self.value(table.values), table.symbol, table.key])
        if kind is Affine: return [_AFFINE, value.constant, self.value(value.terms), sorted(value.symbols)]
        if kind is Atom: return [_ATOM, value.kind, value.index, self.value(value.path)]
        if kind is Summary: return [_SUMMARY, *(self.value(getattr(value, name)) for name in _SUMMARY_FIELDS)]
        if kind is ImportedFunction: return [_FACTS, *(self.value(getattr(value, name)) for name in _FACT_FIELDS)]
        if kind is bytes: return [_BYTES, value.hex()]
        if isinstance(value, Path): return [_PATH, str(value)]
        raise TypeError(f"No stored form for {kind.__name__}")

    @staticmethod
    def _token(token):
        return [token.kind, token.text, token.start, token.end, token.line, token.col, token.file]


class _Reader:
    def __init__(self, document, constants):
        self.document, self.shared = document, constants
        self.types, self.tokens, self.constants = {}, {}, {}

    def type(self, place):
        if place not in self.types:
            name, elem, size, args = self.document["types"][place]
            self.types[place] = Ty(name, self.value(elem), self.value(size), tuple(self.value(part) for part in args))
        return self.types[place]

    def token(self, place):
        if place not in self.tokens: self.tokens[place] = Token(*self.document["tokens"][place])
        return self.tokens[place]

    def constant(self, place):
        """Every reference to a constant is one object, whichever module it was read from."""
        if place not in self.constants:
            name, ty, values, symbol, key = self.document["constants"][place]
            known = self.shared.get(key) if key is not None else None
            if known is None:
                known = object.__new__(StaticTable)
                known.name, known.ty, known.values, known.symbol, known.key = name, self.value(ty), self.value(values), symbol, key
                if key is not None: self.shared[key] = known
            self.constants[place] = known
        return self.constants[place]

    def value(self, value):
        if value.__class__ is dict: return {key: held if held.__class__ in _PLAIN else self.value(held) for key, held in value.items()}
        if value.__class__ is not list: return value
        kind = value[0]
        if kind == _NODE:
            _, name, token, held, children, attrs = value
            return Node(name, self.token(token), self.value(held), [self.value(child) for child in children], self.value(attrs))
        if kind == _TYPE: return self.type(value[1])
        if kind == _TOKEN: return self.token(value[1])
        if kind == _TABLE: return self.constant(value[1])
        rest = value[1:]
        if kind == _LIST: return [self.value(part) for part in rest]
        if kind == _TUPLE: return tuple([self.value(part) for part in rest])
        if kind == _DICT: return {self.value(key): self.value(held) for key, held in rest}
        if kind == _SET: return {self.value(part) for part in rest}
        if kind == _FROZEN: return frozenset([self.value(part) for part in rest])
        if kind == _AFFINE: return Affine(rest[0], self.value(rest[1]), frozenset(rest[2]))
        if kind == _ATOM: return Atom(rest[0], rest[1], self.value(rest[2]))
        if kind == _SUMMARY: return Summary(**dict(zip(_SUMMARY_FIELDS, map(self.value, rest), strict=True)))
        if kind == _FACTS: return ImportedFunction(**dict(zip(_FACT_FIELDS, map(self.value, rest), strict=True)))
        if kind == _BYTES: return bytes.fromhex(rest[0])
        if kind == _PATH: return Path(rest[0])
        raise Miss


class _Stored:
    """The values of a stored dictionary. Each is made anew whenever it is asked for, so that its reader may write into it."""

    def __init__(self, reader, values):
        self.reader, self.values = reader, values

    def __getitem__(self, name): return self.reader.value(self.values[name])
    def __contains__(self, name): return name in self.values
    def __iter__(self): return iter(self.values)
    def __len__(self): return len(self.values)
    def keys(self): return self.values.keys()
    def get(self, name): return self[name] if name in self.values else None


class StoredModule(CheckedModule):
    """A module from the files. Its parts are read when something asks for one."""

    def __init__(self, cache, path, identity):
        self.cache, self.path, self.identity = cache, path, identity
        self.placed, self._digests = {}, {}

    @cached_property
    def names(self):
        names, number = self.cache.names(), self.cache.numbers[self.path]
        return StableNames((*names[:number], "", *names[number + 1:]))

    @property
    def files(self): return [str(file) for file in self.cache.files]

    def __getattr__(self, name):
        if name not in _PARTS: raise AttributeError(name)
        reader, parts = self.cache.read(self.identity)
        self.forms, self.imported = _Stored(reader, parts["forms"]), _Stored(reader, parts["imported"])
        for part in _PARTS[4:]: setattr(self, part, reader.value(parts[part]))
        self.mentions, self.constant_names = parts["mentions"], parts["constant_names"]
        self.tables["trait_table"] = {trait: {method: self.forms[form] for method, form in methods.items()} for trait, methods in self.tables["trait_table"].items()}
        return getattr(self, name)

    def take(self, name): return self.forms[name]


class CachedStore(ModuleStore):
    """A ModuleStore that starts from the files in folder and leaves its modules there."""

    def __init__(self, entry, folder=None):
        super().__init__(entry)
        self.folder = (Path(folder) if folder else self.entry.parent / FOLDER) / ("check-" + sha256(str(self.entry).encode()).hexdigest()[:16])
        self.written, self.constants = None, {}
        self.compiler = compiler_digest()
        # Without the key nothing is read and nothing is written.
        try: self.key = cache_key()
        except (OSError, RuntimeError, Miss): self.key = None
        try: self._load()
        except (OSError, ValueError, KeyError, IndexError, TypeError, Miss): self._forget()

    def _forget(self):
        super().__init__(self.entry)
        self.constants = {}

    def check_modules(self):
        try: found = super().check_modules()
        except Miss:
            # Another check may have replaced a file since this one read the index.
            self._forget()
            found = super().check_modules()
        # A module that the program no longer imports needs no files.
        self.modules = {path: self.modules[path] for path in (*self.modules[self.entry].reach, self.entry)}
        return found

    def read(self, identity):
        """(reader, parts) of the file of one module."""
        try: text = (self.folder / f"{identity}.json").read_bytes()
        except OSError: raise Miss from None
        if sha256(text).hexdigest() != identity: raise Miss
        document = json.loads(text)
        return _Reader(document, self.constants), document["parts"]

    def _load(self):
        text = (self.folder / "index.json").read_bytes()
        if self.key is None: raise Miss
        held, _, body = text.partition(b"\n")
        # The index names every module file by its digest, so the seal of the index covers them all.
        if not hmac.compare_digest(seal(self.key, body), held): raise Miss
        index = json.loads(body)
        if index["compiler"] != self.compiler or index["files"][0] != str(self.entry): raise Miss
        self.files[:] = map(Path, index["files"])
        self.numbers = {path: number for number, path in enumerate(self.files)}
        self.checked_names, self.keeps_calls = tuple(index["names"]), index["keeps_calls"]
        stored = {}
        def module(number, identity):
            if (number, identity) not in stored: stored[number, identity] = StoredModule(self, self.files[number], identity)
            return stored[number, identity]
        for number, record in index["modules"].items():
            number = int(number)
            held = self.modules[self.files[number]] = module(number, record["identity"])
            held.source = record["source"]
            held.spellings = [(name, None) for name in record["imports"]]
            held.targets = {name: self.files[target] for name, target in record["targets"].items()}
            held.reach, held.direct = (tuple(self.files[below] for below in record[name]) for name in ("reach", "direct"))
            held.used = {self.files[int(below)]: module(int(below), identity) for below, identity in record["used"].items()}
            held.tasks, held.makes_arenas, held.asks_arenas = record["tasks"]
            held.meant = record["meant"]
            held.warnings = [Diagnostic(code, message, Token(*token), hint) for code, message, token, hint in record["warnings"]]
            held.warned = {self.files[int(below)]: source for below, source in record["warned"].items()}
        self.written = text

    def save(self):
        """Write what changed. A cache that cannot be written is no fault of the program."""
        try: self._save()
        except (OSError, RecursionError): return

    def _save(self):
        if self.key is None: return
        live = set()
        def identity(module):
            if getattr(module, "identity", None) is None: module.identity = self._write(module)
            live.add(module.identity)
            return module.identity
        modules = {}
        for path, held in self.modules.items():
            modules[self.numbers[path]] = {
                "identity": identity(held), "source": held.source,
                "imports": [name for name, _ in held.spellings], "targets": {name: self.numbers[target] for name, target in held.targets.items()},
                "reach": [self.numbers[below] for below in held.reach], "direct": [self.numbers[below] for below in held.direct],
                "used": {self.numbers[below]: identity(module) for below, module in held.used.items()},
                "tasks": [held.tasks, held.makes_arenas, held.asks_arenas], "meant": held.meant,
                "warnings": [[d.code, d.message, _Writer._token(d.token), d.hint] for d in held.warnings],
                "warned": {self.numbers[below]: source for below, source in held.warned.items()}}
        body = json.dumps({"compiler": self.compiler, "files": [str(path) for path in self.files], "names": self.checked_names,
                           "keeps_calls": self.keeps_calls, "modules": modules}, separators=(",", ":")).encode()
        text = seal(self.key, body) + b"\n" + body
        if text == self.written: return
        self._put("index.json", text)
        self.written = text
        for path in self.folder.glob("*.json"):
            if path.stem not in live and path.name != "index.json": path.unlink(missing_ok=True)

    def _write(self, module):
        writer = _Writer()
        tables = {**module.tables, "trait_table": {trait: {method: form.value for method, form in methods.items()} for trait, methods in module.tables["trait_table"].items()}}
        parts = {part: writer.value(getattr(module, part)) for part in _PARTS if part not in {"tables", "mentions", "constant_names"}}
        parts |= {"tables": writer.value(tables), "mentions": {name: sorted(held) for name, held in module.mentions.items()}, "constant_names": module.constant_names}
        text = json.dumps({"parts": parts, "types": writer.types, "tokens": writer.tokens, "constants": writer.constants}, separators=(",", ":")).encode()
        identity = sha256(text).hexdigest()
        self._put(f"{identity}.json", text)
        return identity

    def _put(self, name, text):
        if not self.folder.is_dir():
            self.folder.mkdir(parents=True, exist_ok=True)
            # No version control should hold these.
            (self.folder.parent / ".gitignore").write_text("*\n")
        # A reader must never see half a file.
        handle, path = tempfile.mkstemp(dir=self.folder)
        try:
            with os.fdopen(handle, "wb") as stream: stream.write(text)
            os.replace(path, self.folder / name)
        except BaseException:
            Path(path).unlink(missing_ok=True)
            raise


def check_cached(entry, folder=None):
    """(Checked, the store) of a program without a fault; (None, the store) when the ordinary check must answer."""
    store = CachedStore(entry, folder)
    try: found = store.check_modules()
    except WholeProgram: found = None
    store.save()
    return found, store


def differences(store):
    """What a new check of every module finds otherwise than the store: (module, declaration or part, fact group)."""
    fresh = ModuleStore(store.entry)
    fresh.numbers, fresh.files = dict(store.numbers), list(store.files)
    try: fresh.check_modules()
    except WholeProgram as reason: yield store.entry, "the program", str(reason); return
    for path, expected in fresh.modules.items():
        held = store.modules.get(path)
        if held is None: yield path, "the module", "missing"; continue
        for part in ("surface", "traits"):
            if getattr(held, part) != getattr(expected, part): yield path, part, "declared"
        for name in sorted(held.forms.keys() | expected.forms.keys()):
            if name not in held.forms or name not in expected.forms: yield path, expected.stable(name), "declared"; continue
            found, wanted = held.facts_of(name), expected.facts_of(name)
            for group in wanted:
                if digest(found.get(group)) != digest(wanted[group]): yield path, expected.stable(name), group
        for part in ("reach", "direct", "named"):
            if getattr(held, part) != getattr(expected, part): yield path, part, "program"
        if store.permissions is not None and digest(sorted(map(str, held.calls.items()))) != digest(sorted(map(str, expected.calls.items()))): yield path, "calls", "host"
