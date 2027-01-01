"""Deterministic local modules with selective imports and private declarations.

`import math.{sum}` loads math.crk relative to the importing file. Only `export`
declarations are importable; private helpers receive a module-qualified identity.
"""
from pathlib import Path
from collections import OrderedDict
import copy
import os
import re
SOURCE_SUFFIX = ".crk"


_BASE_ATOMIC = (Path(__file__).parents[2] / "base" / "atomic.crk").resolve()
from crank_lang.frontend.frontend import RAW_POINTER_TYPES, PTR_INTRINSIC_PREFIX, PTR_OPERATIONS
from crank_lang.frontend.c_interop import C_INTRINSIC_PREFIX, C_MODULE_TYPES, C_OPERATIONS
from crank_lang.frontend.target_files import TARGET_RESTRICTED_MODULES, PLATFORMS, TARGETS, asked, require_platform_module, compare_interfaces, file_target, has_module, module_stem, other_files, select_file
from crank_lang.semantics.affine import Affine
from crank_lang.frontend.frontend import Parser, Checker, construct_unit, Node, Ty, Fault, entry_place, TYPES, RESERVED_DECLARATIONS, TYPE_OPERAND_POSITIONS, type_operand, FIXED_SYMBOL_COUNT, replace_constant_names, substitute_constant_sizes, NUMERIC_INTRINSICS, _STATEMENT_BINDERS, _statement_bindings

_RESERVED_NAME = re.compile(r"m\d+__")
# The namespace pass of ModuleLoader.visit tests a node's kind against these sets once.
# Kinds that can spell namespace.member: a call, a member, a record literal and a match arm.
_NAMESPACE_KINDS = frozenset({"call", "member", "record", "arm"})
_PLAIN_LEAVES = frozenset({"name", "literal"})
# Kinds whose value is a module symbol and takes the module's name for it.
_RENAMED_KINDS = frozenset({"fn", "foreign_allocator", "type", "context", "enum", "record"})
# Attributes that hold a type, a key policy or a context to resolve, and attributes that hold nodes.
_RESOLVED_ATTRIBUTES = frozenset({"type", "resolved", "return", "trait_self", "enum_type", "instance_type",
                                  "key_policy_type", "key_policy_hash", "key_policy_equal", "using"})
_WALKED_ATTRIBUTES = frozenset({"params", "type_params", "body", "else", "arms", "fields"})
# Kinds that bind a local name, and the type of a type operand: one of each for every module of every load.
_LOCAL_BINDERS = frozenset({"bind", "param", "for"})
_TYPE_OPERAND = Ty("Type")
# An entry with at most this many functions is looked for by name; a larger one in the words of the source.
_FEW_ENTRY_NAMES = 8


def _entry_names_read(names, source):
    """The names that source spells as whole words: names.intersection(re.findall(r"\\w+", source)).

    A few names are searched for one by one, so that no list of every word of every module is made.
    The substring test is a plain scan; the word test runs only for a spelling that occurs.
    """
    if len(names) > _FEW_ENTRY_NAMES: return names.intersection(re.findall(r"\w+", source))
    return frozenset(name for name in names
                     if name in source and re.fullmatch(r"\w+", name)
                     and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", source))
# Names every non-core module sees without an import (core.host).
PRELUDE_NAMES = ("Host", "stdio", "Equal")
# The module each prelude name comes from.
PRELUDE_MODULES = {"Host": "core:host", "stdio": "core:host", "Equal": "base:equal"}

def _project_associated(loader, sites, scope, aliases, program):
    """Resolve concrete Name.Item annotations after all impl signatures are qualified."""
    from crank_lang.frontend.traits import _shape, conforms, impl_parameters, impl_self_type
    concrete = {n.value for n in loader.units
                if n.kind in {"type", "enum"} and not n.attrs.get("type_params") and not n.attrs.get("distinct")}
    candidates = {}
    for fn in loader.units:
        tag = fn.attrs.get("trait_impl")
        if not tag or tag[0] not in scope or fn.attrs.get("trait_generic"): continue
        owner = impl_self_type(fn)
        if owner.name not in concrete or owner.args: continue
        dispatcher = loader.trait_table[tag[0]].get(tag[1])
        if not dispatcher or not dispatcher.attrs.get("trait_types"): continue
        # Method-local compile-time parameters cannot fix a type for the entire impl.
        if any(p.attrs.get("method_comptime") for p in fn.attrs["params"]): continue
        bound = {}
        if conforms(_shape(fn, owner, len(impl_parameters(fn))), _shape(dispatcher, owner, 1),
                    dispatcher.attrs["trait_types"], bound):
            for member, actual in bound.items():
                candidates.setdefault((owner.name, member), {})[tag[0]] = actual

    def replace(t, node, nested=False):
        if not isinstance(t, Ty): return t
        if t.name == "@projection":
            owner, spelling, member = t.size
            key = owner, member
            choices = candidates.get(key, {})
            if len(choices) != 1:
                reason = "Ambiguous" if choices else "Unknown"
                loader.error("E392", f"{reason} associated type {spelling}.{member}", node.token,
                             "Bring exactly one trait with an impl fixing this name into scope.")
            if nested:
                loader.error("E392", f"An impl must fix a concrete type before projecting {spelling}.{member}", node.token)
            return replace(next(iter(choices.values())), node, True)
        if t.elem is None and not t.args: return t
        return Ty(t.name, replace(t.elem, node, nested), t.size,
                  tuple(replace(arg, node, nested) for arg in t.args))

    try:
        for name, target in aliases.items():
            aliases[name] = replace(target, program)
        for node in sites.values():
            for key, value in node.attrs.items():
                if isinstance(value, Ty): node.attrs[key] = replace(value, node)
    finally:
        replace = None  # its own closure cell would keep the loader until a full collection


class _NotRestored(Exception):
    """A retained parse tree gave no private tree: the cache parses the source again."""


class ParseCache:
    """Bounded, process-local cache of unmodified parse trees.

    Each loader still reads every reachable source and resolves/checks the whole
    program. Module IDs, imports, generic instances and checker state are never
    cached. Callers own the session; no disk deserialization or global state.
    """
    def __init__(self, max_entries=128, *, collect_identities=False):
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        if type(collect_identities) is not bool:
            raise ValueError("collect_identities must be a boolean")
        self.max_entries = max_entries
        self._collect_identities = collect_identities
        self._entries = OrderedDict()
        self._by_path = {}
        self._identities = {}
        self._item_docs = {}
        self.hits = 0
        self.misses = 0

    def parse(self, path, source):
        return self._parse(path, source)[0]

    @property
    def collect_identities(self):
        return self._collect_identities

    def parse_with_identity(self, path, source):
        if not self._collect_identities:
            raise ValueError("Syntax identity collection requires collect_identities=True")
        return self._parse(path, source)

    def parse_with_item_docs(self, path, source, item_docs):
        """Reuse only parsed documentation, filling this load's private metadata."""
        return self._parse(path, source, item_docs=item_docs)

    def _retain(self, key, result):
        """The private form this cache keeps of a tree it is about to hand out.

        Called once per miss, before the caller can change result. The form
        shares nothing mutable with result. RecursionError leaves it uncached.
        """
        return copy.deepcopy(result)

    def _restore(self, key, held):
        """A private tree for one request from the retained form.

        RecursionError or _NotRestored drops the entry and parses again.
        """
        return copy.deepcopy(held)

    def _parse(self, path, source, *, item_docs=None):
        import hashlib
        key = (str(path), hashlib.sha256(source.encode("utf-8")).digest())
        if key in self._entries and (item_docs is None or key in self._item_docs):
            try:
                result = self._restore(key, self._entries[key])
                if item_docs is not None:
                    item_docs.update(copy.deepcopy(self._item_docs[key]))
            except (RecursionError, _NotRestored):
                # Cache reuse must not lower the parser/checker's nesting limit.
                self._discard(key)
            else:
                self.hits += 1
                self._entries.move_to_end(key)
                return result, self._identities.get(key)
        self.misses += 1
        identity = None
        doc_options = {} if item_docs is None else {"item_docs": item_docs}
        if self._collect_identities:
            from crank_lang.incremental import semantic_identity
            identities = []
            def capture_identity(program, tokens):
                identities.append(semantic_identity.build_module_identity(
                    path, source, program, source_sha256=key[1].hex(), _tokens=tokens))
            result = _parse_module(path, source, _identity_sink=capture_identity, **doc_options)
            identity, = identities
        else:
            result = _parse_module(path, source, **doc_options)
        # Never hand private cached trees or metadata to module rewriting or checking.
        try:
            snapshot = self._retain(key, result)
            doc_snapshot = copy.deepcopy(item_docs) if item_docs is not None else None
        except RecursionError:
            return result, identity  # Valid deep trees remain usable without caching.
        # Keep only the current revision of a path within this session.
        old = self._by_path.get(key[0])
        if old is not None:
            self._discard(old)
        self._by_path[key[0]] = key
        self._entries[key] = snapshot
        if doc_snapshot is not None:
            self._item_docs[key] = doc_snapshot
        if identity is not None:
            self._identities[key] = identity
        self._trim()
        return result, identity

    def _discard(self, key):
        del self._entries[key]
        del self._by_path[key[0]]
        self._identities.pop(key, None)
        self._item_docs.pop(key, None)

    def _trim(self):
        while len(self._entries) > self.max_entries:
            self._discard(next(iter(self._entries)))


def _parse_module(path, source, *, _identity_sink=None, item_docs=None, _declaration_ends=None):
    parser = Parser(source, file=str(path), _lossless=_identity_sink is not None or item_docs is not None)
    try:
        program = parser.program(item_docs=item_docs, _declaration_ends=_declaration_ends)
    except RecursionError:
        raise Fault("E003", "Source nesting exceeds the frontend limit", parser.t)
    if parser.diagnostics:
        d = parser.diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint, notes=d.notes)
    # One test per distinct spelling; tokens are scanned only to place the error.
    # A reserved name holds "__", so most sources need no test at all.
    if "__" in source and any(_RESERVED_NAME.match(text) for text in parser.symbols.texts[FIXED_SYMBOL_COUNT:]):
        for token in parser.tokens:
            if token.kind == "id" and _RESERVED_NAME.match(token.text):
                raise Fault("E207", f"Identifier {token.text} is reserved for compiler-generated names", token)
    if _identity_sink is not None:
        _identity_sink(program, parser.lossless)
    if item_docs is not None:
        item_docs["comments"] = [token for token in parser.lossless
                                 if token.kind == "comment" and token.text.startswith("///")]
    return program


_THIS_FILE = Path(__file__).resolve()
_COMPILER_ROOT = _THIS_FILE.parents[2]
BUNDLED_CORE = _COMPILER_ROOT / "core"


_CASELESS = os.path.normcase("A") != "A"  # where two spellings of one path are equal


def is_below(path, folder):
    """folder in path.parents, for two paths, without a new path for each parent."""
    parts, above = path.parts, folder.parts
    if above and parts[:len(above)] == above: return len(parts) > len(above)
    return (_CASELESS or not above) and folder in path.parents


def bundled_core(path):
    """Whether a resolved module path is one of the bundled core.* modules, at any depth under core/."""
    return is_below(Path(path), BUNDLED_CORE)


# Collection roots (docs/reference/collections.md). base: admits only the freestanding
# modules: those written for it live in base/, the others in core/ until they move.
COLLECTION_ROOTS = {"base": BUNDLED_CORE, "core": BUNDLED_CORE}
_BUNDLED_FOLDERS = frozenset({BUNDLED_CORE, BUNDLED_CORE.parent / "base"})
BASE_DIRECTORY_MODULES = frozenset({"atomic", "cleanup", "equal", "iter", "task"})
BASE_MODULES = frozenset({"fixed_buffers", "mem", "pool", "views"}) | BASE_DIRECTORY_MODULES


def in_bundled_folder(path):
    """Whether a module file is shipped with the compiler: in base/ or core/, at any depth."""
    # In a fixed order: that of a set of paths differs between checkouts, and most of these files are in core/.
    return is_below(path, BUNDLED_CORE) or is_below(path, BUNDLED_CORE.parent / "base")


def bundled_root(collection, module_path):
    """The bundled directory that serves base:module_path or core:module_path, or None."""
    if collection == "base" and module_path in BASE_DIRECTORY_MODULES: return BUNDLED_CORE.parent / "base"
    return COLLECTION_ROOTS.get(collection)


# Modules the compiler provides without a source file. Each member maps to an
# intrinsic symbol that no source spelling can produce (E207 reserves "@").
from crank_lang.frontend.simd import OPERATIONS as SIMD_OPERATIONS
COMPILER_MODULES = {"base:simd": {name: "@simd." + name for name in ("Vector", *SIMD_OPERATIONS)},
                    "base:source": {"location": "@source.location"},
                    "base:ptr": {name: PTR_INTRINSIC_PREFIX + name for name in PTR_OPERATIONS},
                    "base:c": {name: C_INTRINSIC_PREFIX + name for name in C_OPERATIONS} | C_MODULE_TYPES}
# The error enums of task.* and base:c, names the compiler knows; a module that
# uses the namespace reads them from here.
COMPILER_ENUMS = _THIS_FILE.parent / "compiler_enums"
# vendor: is reserved and ships no binding yet, so it stays an unknown collection.
RESERVED_COLLECTIONS = frozenset({"base", "core", "vendor"})
# project: is implicit: the directory of the nearest crank.toml at or above the
# entry file, or the entry file's own directory without one. It cannot be rebound.
PROJECT_COLLECTION = "project"
CONFIG_FILE = "crank.toml"
# Pattern text, like the two import patterns below: re compiles and caches each at its first use, so a
# program that names no collection or import does not pay for it at startup.
_COLLECTION_NAME = r"[A-Za-z_]\w*"
# name -> absolute directory, from --collection name=dir. These override crank.toml.
_cli_collections = {}


def _collection_directory(name, folder):
    # Check the spelling before Path turns an empty string into "." or
    # collapses the slashes of a URL. Allow Windows drive letters.
    if not folder or "\x00" in folder or re.match(r"[A-Za-z][A-Za-z0-9+.-]+://", folder):
        raise ValueError(f"Collection {name} needs a local directory. Crank never downloads dependencies.")
    return Path(folder)


def _collection_flags(items):
    table = {}
    for item in items:
        name, separator, folder = item.partition("=")
        if not separator or not folder or not re.fullmatch(_COLLECTION_NAME, name):
            raise ValueError(f"--collection expects name=dir, got {item!r}")
        if name in table:
            raise ValueError(f"--collection names {name} twice")
        table[name] = _collection_directory(name, folder).absolute()
    _checked_collection_table(table)
    return table


def set_cli_collections(items):
    """Install the --collection name=dir flags of this process."""
    table = _collection_flags(items)
    _cli_collections.clear()
    _cli_collections.update(table)


class CollectionDirectoryError(ValueError):
    def __init__(self, name, root):
        super().__init__(f"Collection {name} root is not a directory: {root}")
        self.name = name
        self.root = root


def _checked_collection_table(table, *, pending_cache=None, resolve=None):
    roots, owners = {}, {}
    for name in sorted(table):
        if name in RESERVED_COLLECTIONS or name == PROJECT_COLLECTION:
            raise ValueError(f"Collection {name} is built in and cannot be rebound")
        if not re.fullmatch(_COLLECTION_NAME, name):
            raise ValueError(f"Collection name {name!r} is not an identifier")
        asked(table[name])
        try: root = table[name].resolve() if resolve is None else resolve(table[name])
        except (OSError, RuntimeError) as error:
            raise ValueError(f"Cannot resolve collection {name} directory {table[name]}: {error}") from None
        if not root.is_dir() and not (pending_cache and pending_cache(name, root)):
            raise CollectionDirectoryError(name, root)
        if root in owners:
            raise ValueError(f"Collections {owners[root]} and {name} name the same directory {root}")
        owners[root] = name
        roots[name] = root
    return roots


class _TransitiveRoots(dict):
    """Keep the resolution mode through lazy import callbacks for diagnostic hints."""


class _TransitiveError(ValueError):
    """A graph error for which command-line collection overrides cannot help."""


def named_collections(entry, seen=None, *, flags=None, pending_cache=None,
                      entry_document=None, on_transitive=None):
    """The sorted roots for one request, including the implicit project root.

    The default reads only the entry manifest, with command-line overrides.
    A transitive entry opts into a fresh offline walk without overrides.
    entry_document supplies the entry table for a preview or a prior read.
    """
    overrides = _cli_collections if flags is None else _collection_flags(flags)
    project = Path(entry).absolute().parent
    config = nearest_config(entry, seen)
    transitive = False
    table = {}
    if config is not None or entry_document is not None:
        from crank_lang.frontend.permissions import read_config, transitive_resolution
        if config is None: config = project / CONFIG_FILE
        project = config.parent
        document = entry_document if entry_document is not None else read_config(config)[1]
        try: transitive = transitive_resolution(document)
        except ValueError as error:
            raise ConfigError(f"{config}: {error}", "Use transitive = true or false.") from None
        section = document.get("collections", {})
        if transitive:
            from crank_lang.frontend.collection_graph import resolved_union
            if on_transitive is not None: on_transitive()
            if overrides:
                raise _TransitiveError("--collection overrides are unavailable with transitive resolution")
            try:
                project = project.resolve()
                roots = resolved_union(config, project, document)
            except ConfigError: raise
            except ValueError as error: raise _TransitiveError(str(error)) from None
            indirect = next((name for name in roots if name not in section), None)
            if indirect is not None and not isinstance(document.get("permissions"), dict):
                raise ConfigError(f"{config}: indirect collection {indirect} requires an entry [permissions] table",
                                  "Declare [permissions] in the entry manifest and list each library's allowed effects.")
        else:
            if not isinstance(section, dict) or not all(type(value) is str for value in section.values()):
                raise ValueError(f"{config}: [collections] must map names to directory strings")
            table = {name: project / _collection_directory(name, value)
                     for name, value in section.items() if name not in overrides}
    if not transitive:
        table.update(overrides)
        roots = _checked_collection_table(table, pending_cache=pending_cache)
    # One explicit name may refer to the entry project itself.
    roots[PROJECT_COLLECTION] = project if transitive else project.resolve()
    ordered = sorted(roots.items())
    return _TransitiveRoots(ordered) if transitive else dict(ordered)


class ConfigError(ValueError):
    """A crank.toml that cannot be read as TOML: E414, at its line when the file has one to show."""
    def __init__(self, message, hint, token=None):
        super().__init__(message)
        self.hint, self.token = hint, token

    def fault(self, token):
        return Fault("E414", str(self), self.token or token, self.hint)


def _config_in(folder):
    """Check exactly one directory, including case conflicts and failed listings."""
    config = folder / CONFIG_FILE
    asked(folder)
    asked(config)
    try: names = os.listdir(folder)
    except OSError: names = [CONFIG_FILE] if os.path.lexists(config) else []
    for name in names:
        if len(name) == len(CONFIG_FILE) and name != CONFIG_FILE and name.lower() == CONFIG_FILE:
            raise ConfigError(f"{folder / name} is not read, because the name is {CONFIG_FILE}", f"Rename it to {CONFIG_FILE}.")
    if CONFIG_FILE in names:
        if not config.is_file():
            raise ConfigError(f"{config} is not a file that can be read", "Make it a regular file or a link to one, or remove it.")
        return config
    return None


def nearest_config(entry, seen=None):
    """The crank.toml that governs entry, or None.

    ConfigError for one that is not a file or is spelled in another case: passing it over would
    switch off the permissions it holds. A folder that cannot be listed shows only the exact name.

    seen is a table that the caller keeps for one load or one command and no longer: folder as
    spelled, links unresolved -> the answer for a file in it. A folder in the table is not listed
    again, nor are those above it. Only an answer is kept, never a fault, so a fault is found again."""
    found, listed = None, []
    for folder in Path(entry).absolute().parents:
        if seen is not None and folder in seen:
            found = seen[folder]
            break
        listed.append(folder)
        found = _config_in(folder)
        if found is not None: break
    if seen is not None:
        for folder in listed: seen[folder] = found
    return found


def load_permissions(entry, token=None, seen=None, *, on_transitive=None, resolve_transitive=None):
    """The [permissions] table of the nearest crank.toml at or above entry, or None.

    Every build asks, so a program without a crank.toml pays a few file tests and no import.
    seen is the caller's table of nearest_config."""
    try:
        config = nearest_config(entry, seen)
        if config is None: return None
        from crank_lang.frontend.permissions import parse_permissions
        return parse_permissions(entry, config, token=token, on_transitive=on_transitive,
                                 resolve_transitive=resolve_transitive)
    except ConfigError as error: raise error.fault(token) from None


def module_owners(entry, imports, roots):
    """({source file: library}, [(import token, reason)]) of one program.

    The import decides: a module belongs to the collection that names it, and one
    found beside its importer to the library of the importer. Its place on disk only
    contradicts: a module below the root of a library, but imported as something
    else, has no certain owner, and neither has one that two libraries import as theirs.
    imports lists (importer, module spelling, file, token) in the order of discovery,
    so the owner of an importer is known before its imports."""
    from crank_lang.semantics.host_uses import UNOWNED
    project = roots[PROJECT_COLLECTION]
    by_depth = sorted(((root, name) for name, root in roots.items() if name != PROJECT_COLLECTION),
                      key=lambda item: -len(item[0].parts))
    def place(path):
        root, name = next(((root, name) for root, name in by_depth if root in path.parents), (None, None))
        # A root that is the project directory, or holds it, proves nothing about a file of the project.
        return None if root is None or project in path.parents and root in (project, *project.parents) else name
    owners, unclear = {entry: place(entry) or PROJECT_COLLECTION}, []
    for importer, spelling, path, token in imports:
        if in_bundled_folder(path): continue
        library = spelling.split(":", 1)[0] if ":" in spelling else owners.get(importer, UNOWNED)
        found = place(path)
        if found is not None and found != library:
            unclear.append((token, f"{path} is in library {found}, but {spelling} imports it as {library}",
                            f'Import it as "{found}:...".'))
            library = UNOWNED
        elif owners.setdefault(path, library) != library:
            unclear.append((token, f"{path} is imported both as {owners[path]} and as {library}",
                            "Import it one way, or give the library a directory of its own."))
            library = UNOWNED
        if library == UNOWNED: owners[path] = library
    return {str(path): library for path, library in owners.items()}, unclear


def source_libraries(checker):
    """Which library owns each source file of a checked program."""
    from crank_lang.semantics.host_uses import Libraries
    entry, imports = checker.module_imports
    permissions = getattr(checker, "permissions", None)
    if permissions is None:
        roots = named_collections(entry)
    else:
        roots = {name: Path(root) for name, root in permissions.roots}
    return Libraries(module_owners(entry, imports, roots)[0], _BUNDLED_FOLDERS)


def same_package(importer, target):
    """True when importer sits in target's directory or below it (pub(package) scope)."""
    package = Path(target).parent
    folder = Path(importer).parent
    return folder == package or package in folder.parents

_SELECTIVE_IMPORT = r"([A-Za-z_][\w.]*)\.\{([A-Za-z_][\w,]*)\};?"
_COLLECTION_IMPORT = (
    r'"([A-Za-z_]\w*):([A-Za-z_]\w*(?:/[A-Za-z_]\w*)*)"'
    r"(?:as([A-Za-z_]\w*))?;?")


def import_cycle_message(active, path):
    """Show the closed loop with enough path components to distinguish each file."""
    cycle = active[active.index(path):]
    labels = []
    for module in cycle:
        parts = module.parts
        for depth in range(1, len(parts) + 1):
            suffix = parts[-depth:]
            if all(other == module or other.parts[-depth:] != suffix for other in cycle):
                labels.append(Path(*suffix).as_posix())
                break
    return "Import cycle: " + " -> ".join([*labels, labels[0]])


def parse_import(node, named=None):
    """named() returns the named collection roots; without it only base: and core: exist.

    Split an import declaration into (module_name, names, namespace).

    `import math.{sum}` selects names and binds no namespace. Collection imports
    are qualified only: `import "core:text"` binds the namespace `text` (the last path
    segment, or the name after `as`) and selects nothing. A collection
    module_name keeps its `collection:path` spelling for resolve_import.
    """
    if not node.value.startswith('"'):  # a selective import starts with a name, never a quote
        match = re.fullmatch(_SELECTIVE_IMPORT, node.value)
        if not match:
            raise Fault("E203", "Use selective imports: import math.{sum,average}", node.token)
        module_name, names = match.groups()
        return module_name, tuple(names.split(',')), None
    match = re.fullmatch(_COLLECTION_IMPORT, node.value)
    if not match:
        raise Fault("E290", "Malformed collection import", node.token,
                    'Write import "core:text" or import "core:text" as t; collection imports are qualified only')
    collection, module_path, alias = match.groups()
    if collection not in COLLECTION_ROOTS:
        try:
            roots = {} if named is None or collection in RESERVED_COLLECTIONS else named()
        except ConfigError as error: raise error.fault(node.token) from None
        except ValueError as error:
            hint = ("Check [collections] in the entry and dependency manifests."
                    if isinstance(error, _TransitiveError) else
                    "Fix the --collection flags or the [collections] section of crank.toml")
            raise Fault("E296", f"Invalid collection table: {error}", node.token, hint) from None
        if collection not in roots:
            advice = ("declare a root in [collections] in crank.toml"
                      if isinstance(roots, _TransitiveRoots) else
                      "name a root with --collection name=dir or crank.toml")
            raise Fault("E291", f"Unknown collection {collection}", node.token,
                        "Known collections: " + ", ".join(sorted({*COLLECTION_ROOTS, *roots}))
                        + "; " + advice)
    if collection == "base" and module_path not in BASE_MODULES and f"base:{module_path}" not in COMPILER_MODULES:
        known = sorted({*BASE_MODULES, *(name.removeprefix("base:") for name in COMPILER_MODULES)})
        in_core = has_module(BUNDLED_CORE.joinpath(*module_path.split("/")).with_suffix(SOURCE_SUFFIX))
        raise Fault("E292", f"Module {module_path} is not part of base:", node.token,
                    "base: holds only freestanding modules; " + (
                        f'import "core:{module_path}"' if in_core else "it has " + ", ".join(known)))
    module_name = f"{collection}:{module_path}"
    return module_name, (), alias or module_path.rsplit('/', 1)[-1]


def bundled_spelling(name):
    """How a source imports the bundled module of this name, or None."""
    if name in BASE_MODULES or f"base:{name}" in COMPILER_MODULES: return f"base:{name}"
    return f"core:{name}" if has_module((BUNDLED_CORE / name).with_suffix(SOURCE_SUFFIX)) else None

def builtin_module_name(path):
    """The dotted name of a module shipped with the compiler (base/, core/), or None for user code."""
    return _resolved_builtin_module_name(Path(path).resolve())

def _resolved_builtin_module_name(path):
    """builtin_module_name for a path that is already resolved, with no file system work."""
    if not is_below(path, _COMPILER_ROOT): return None
    if path.parent == COMPILER_ENUMS: return f"compiler.{path.stem}"
    relative = path.parts[len(_COMPILER_ROOT.parts):]
    return ".".join([*relative[:-1], module_stem(path)]) if relative[0] in {"base", "core"} else None

def trait_module(methods):
    """The shipped module that declares a trait, read from its dispatcher table."""
    return next((fn.attrs.get("trait_module") for fn in methods.values()), None)

def resolve_import(importer, module_name, *, observe=None, named=None, target="native", token=None):
    """The one file an import names: beside the importer, or under the root of its collection.

    A module with files for single targets gives the one for target (target_files).
    observe receives whether the local file and each file for a single target
    exists. A missing plain file is reported by visit, not here.
    """
    if ':' in module_name:
        collection, module_path = module_name.split(':', 1)
        root = bundled_root(collection, module_path) or named()[collection]
        return select_file(root.joinpath(*module_path.split('/')).with_suffix(SOURCE_SUFFIX), target, token, observe)
    plain = Path(importer).parent.joinpath(*module_name.split('.')).with_suffix(SOURCE_SUFFIX)
    if observe is not None: observe(plain, plain.is_file())
    return select_file(plain, target, token, observe)


def _restamp(node, token):
    """Give node and everything under it the token."""
    from crank_lang.frontend.frontend import expression_children
    node.token = token
    for child in expression_children(node): _restamp(child, token)
    for child in node.children: _restamp(child, token)


def _walk_names(nodes, scope, visit):
    """Call visit(node, scope, called) for each name that nodes read; the owner in owner.member is left out.

    nodes are the statements of a block, or any other nodes. scope has the names that parameters, let,
    destructuring, for and match bindings declare there; a compile-time one is False, for it is no value."""
    for n in nodes:
        attrs, inner, children = n.attrs, scope, n.children
        if n.kind == "name": visit(n, scope, False)
        elif n.kind == "call" and children[0].kind == "name":
            visit(children[0], scope, True)
            children = children[1:]
        elif n.kind == "member" and children[0].kind == "name": children = ()
        if n.kind == "arm": inner = scope | dict.fromkeys([attrs["payload_name"], *(b.value for b in attrs.get("pattern", {}).values())], True)
        elif "params" in attrs:
            inner = (scope | {p.value: not p.attrs.get("comptime") for p in attrs["params"]}
                     | dict.fromkeys([*(p.value for p in attrs.get("type_params", ())), *attrs.get("trait_types", ())], False))
        # The binding of a for and the name of a task scope are visible in the body, not in the expression before it.
        _walk_names(children, inner, visit)
        if n.kind in {"for", "task_scope"}: inner = scope | {n.value: n.kind == "for"}
        for key in ("body", "else", "arms"):
            if attrs.get(key): _walk_names(attrs[key], inner, visit)
        if attrs.get("fields"): _walk_names(attrs["fields"].values(), inner, visit)
        if n.kind in _STATEMENT_BINDERS: scope = scope | dict.fromkeys(_statement_bindings(n), True)


def _validate_vector_alias(loader, target, token):
    if target.name == "@simd.Vector":
        from crank_lang.frontend.generic_data import valid_vector_shape
        if not valid_vector_shape(target):
            loader.error("E385", f"Unsupported SIMD shape {target}", token)
    if target.elem is not None:
        _validate_vector_alias(loader, target.elem, token)
    for argument in target.args:
        _validate_vector_alias(loader, argument, token)


class ModuleLoader:
    _digest_all_sources = False

    def __init__(self, parse_cache=None, *, stable_identities=False,
                 _certify_source_node=None, _certify_source_call=None, target=None, platform=None, item_docs=False):
        if type(stable_identities) is not bool:
            raise TypeError("stable_identities must be a boolean")
        if target is not None and target not in TARGETS: raise ValueError(f"Unknown target {target!r}")
        if platform is not None:
            if platform not in PLATFORMS: raise ValueError(f"Unknown platform {platform!r}")
            if target not in (None, PLATFORMS[platform]): raise ValueError(f"Platform {platform} is for target {PLATFORMS[platform]}, not {target}")
            target = PLATFORMS[platform]
        self.platform = platform  # None: any platform of the target, so no module is refused
        self.target = target  # None until visit reads it from the name of the entry file
        self.target_files = {}  # file for this target -> {file for another target: its text}
        self.parse_cache = parse_cache
        self.stable_identities = stable_identities
        self.item_docs = {"declarations": [], "constants": {}, "aliases": {}} if item_docs else None
        # One realpath per path in this load: each import resolves its target several times.
        self._real_paths = {}
        # Lexical facts about paths, asked once per import. They read no file, so they cannot go stale.
        self._core_paths = {}
        self._bundled_files = {}
        # The file each import spelling named in this load: (spelling, target[, importer folder]) -> file.
        # Only an answer is kept, never a fault, and the table dies with the loader.
        self._resolved_imports = {}
        self._parsed_imports = {}
        self._enum_files = {}  # core.name of an enum a builtin fails with -> its file for this target
        self._config_folders = {}  # the table of nearest_config for this load: the entry is asked about several times
        self.modules = {}
        self.read_for_enum = False  # a module was read for the enum of a builtin, see drop_unimported
        self.implicit_symbols = {}  # module of discover's implicit_modules -> its exported names
        self.unnamed_imports = set()  # modules that are part of the program although no import names them
        self.core_only = {}
        self.scopes = {}  # file -> (its namespaces, its imported names), for the names in a diagnostic
        self.exported_constants = {}
        self.exported_aliases = {}
        self.active = []
        self._active_paths = set()  # the members of active: a cycle test per import, whatever the depth
        self.followed_imports = []  # (module spelling, token) of the imports that lead to the file being read
        self.target_restricted_imports = {}  # module spelling: the import in the program's own source that led to it (E209)
        self.units = []
        self.sources = {}
        self.module_identities = {}
        self.type_spellings = {}
        self.type_operands = {}
        self.runtime_arity = {}
        self.entry_functions = frozenset()
        self.enums = set()
        # Distinct type names: Name.wrap(x) is a type operation, not a method call.
        self.distinct_types = set()
        # path -> source text for entries that are not files (compile_source).
        self.inline_sources = {}
        self._entry = None
        self._named_collections = None
        self.transitive = False
        self.lock_sha256 = None
        self.c_inputs = ()  # c_inputs.Library of each root that links C, in link order
        self.byte_digests = {}  # original bytes for named roots and translated newlines
        self.permissions = None
        self.library_name = None  # --library-name; the stem of the entry file without it
        self.imports = []  # (importer, module spelling, file, token) of every import of a source file
        self._certify_source_node = _certify_source_node
        self._closed_source_bodies = set()
        self._certify_source_call = _certify_source_call
        self._scalar_call_bodies = set()
        self._release_visit = None  # breaks the closure cycles of a visit that has not finished
    def import_parts(self, node):
        """Share a successful spelling within one load of one collection table.

        The result contains no location or file. Resolution, visibility and
        conflicts still use each importer's own paths, symbols and tokens.
        """
        parts = self._parsed_imports.get(node.value)
        if parts is None:
            parts = self._parsed_imports[node.value] = parse_import(node, self.named_collections)
        return parts
    def resolve_import(self, importer, module_name, token=None):
        # A collection import names one file whatever imports it; a file import one per importing folder.
        key = ((module_name, self.target) if ':' in module_name
               else (module_name, self.target, os.path.dirname(str(importer))))
        found = self._resolved_imports.get(key)
        if found is None:
            found = self._resolved_imports[key] = resolve_import(
                importer, module_name, named=self.named_collections, target=self.target, token=token)
        return found
    def check_target_files(self, path):
        """Record that path is for one target, and compare its interface with the module's other files."""
        if path in self.target_files: return
        others = self.target_files[path] = {file: self.read_source(file) for file in other_files(path)}
        for file, source in others.items():
            compare_interfaces(path, self.sources[str(self.real(path))], file, source, self.named_collections)
    def read_source(self, path):
        """Source text for a resolved module path; editors overlay unsaved buffers."""
        encoding = "utf-8" if self.item_docs is not None else None
        import io
        raw = path.read_bytes()
        # Hash the same bytes we parse. Universal newline translation loses the
        # exact CR/CRLF layout needed by foreign publication and crank.lock.
        if self._digest_all_sources or self._named_collections is not None or b"\r" in raw:
            from crank_lang.frontend.lockfile import bytes_digest
            self.byte_digests[str(path)] = bytes_digest(raw)
        with io.TextIOWrapper(io.BytesIO(raw), encoding=encoding) as stream: return stream.read()
    def _mark_transitive(self):
        self.transitive = True
    def named_collections(self, entry_document=None):
        """Freeze this build's roots on first use by an import or transitive validation."""
        if self._named_collections is None:
            self._named_collections = named_collections(self._entry, self._config_folders,
                                                        entry_document=entry_document,
                                                        on_transitive=self._mark_transitive)
        return self._named_collections
    def release_closures(self):
        """Break the closure cycles of a visit that failed; a finished visit broke its own."""
        release, self._release_visit = self._release_visit, None
        if release is not None: release()
    def load_permissions(self, token):
        """The [permissions] table that limits this program, or None; text compiled without a file has none."""
        if self._entry is None or self._entry in self.inline_sources: return None
        return load_permissions(self._entry, token, self._config_folders, resolve_transitive=self.named_collections)
    def collection_table(self):
        """The roots this build consulted, including unused roots of an opted-in graph."""
        return tuple((name, str(root)) for name, root in (self._named_collections or {}).items())
    def module_number(self, path):
        """The number in the names of a module's declarations; the entry is 0."""
        return len(self.modules)
    def error(self, code, message, token, hint=""):
        raise Fault(code, message, token, hint)

    def _stamp_declaration_identities(self, program, identity):
        from crank_lang.incremental.semantic_identity import _DECLARATIONS
        declarations = iter(identity.declarations)
        for node in program.children:
            if node.kind not in _DECLARATIONS:
                continue
            declaration = next(declarations)
            source_id = declaration.declaration_id
            node.attrs["source_declaration_id"] = (
                None if declaration.ambiguous else
                (source_id.module_path, source_id.namespace,
                 source_id.kind, source_id.name))
            node.attrs["source_signature_sha256"] = declaration.signature_sha256
            node.attrs["source_body_sha256"] = declaration.body_sha256
            node.attrs["source_location_sha256"] = declaration.source_location_sha256
            node.attrs["source_spelling_sha256"] = declaration.spelling_sha256
        try:
            next(declarations)
        except StopIteration:
            return
        raise ValueError("Syntax identity has declarations absent from the parsed program")

    def _resolve_traits(self, program, index, entry, decls, renamed, imported, mapping, public, qualified, builtin_module=None):
        """Give traits and impls declaration identity, as symbols have.

        A trait is m{index}__Name; impl tags, bounds and call scopes carry
        that id, so two modules' traits of one spelling never meet.
        """
        if not hasattr(self, "trait_table"): self.trait_table = {}
        ids = {}
        for name, node in program.attrs.get("traits", {}).items():
            if name in decls or name in imported:
                self.error("E104", f"Trait {name} conflicts with another declaration", node.token)
            ids[name] = name if entry else f"m{index}__{name}"
            self.trait_table[ids[name]] = {}
            if node.attrs.get("export"): public[name] = ids[name]
        mapping.update(ids)
        scope = {name: trait for name, trait in mapping.items() if trait in self.trait_table}
        def resolve(name, token):
            if "." in name and name not in scope:
                # A trait named through its module is in scope here, as a selected one is.
                trait = qualified(*name.split(".", 1), token)
                if trait in self.trait_table: scope[name] = trait
            if name not in scope: self.error("E220", f"Unknown trait {name}", token)
            return scope[name]
        for n in program.children:
            if n.kind != "fn" and not n.attrs.get("bounds"): continue
            for key in ("trait_dispatch", "trait_impl"):
                tag = n.attrs.get(key)
                if tag:
                    n.attrs[key] = (ids[tag[0]], tag[1])
                    if key == "trait_dispatch":
                        self.trait_table[ids[tag[0]]][tag[1]] = n
                        # Cleanup traits are known by the module that declares them, never by spelling.
                        if builtin_module: n.attrs["trait_module"] = builtin_module
            if n.attrs.get("dyn_return"):
                n.attrs["dyn_return"] = resolve(n.attrs["dyn_return"], n.token)
            if n.attrs.get("dyn_params"):
                for p in n.attrs["params"]:
                    if "dyn_trait" in p.attrs:
                        p.attrs["dyn_trait"] = resolve(p.attrs["dyn_trait"], p.token)
            if "trait_supers" in n.attrs:
                n.attrs["trait_supers"] = [resolve(trait, n.token) for trait in n.attrs["trait_supers"]]
            if n.attrs.get("bounds"):
                n.attrs["bounds"] = {parameter: [resolve(trait, n.token) for trait in traits]
                                     for parameter, traits in n.attrs["bounds"].items()}
        local_types = {name for name, node in decls.items() if node.kind in {"type", "enum", "context"}}
        checks = []
        for trait, self_type, token, methods in program.attrs.get("pending_impls", ()):
            resolved = resolve(trait, token)
            # Orphan rule: the trait is imported, so the type must be local.
            if self_type.name not in local_types:
                from crank_lang.frontend.traits import source_name
                if trait_module(self.trait_table[resolved]) == "base.cleanup" and source_name(resolved) == "Cleanup":
                    self.error("E330", f"impl Cleanup for {self_type.name} belongs in the module that declares {self_type.name}", token)
                self.error("E227", f"Orphan impl: neither {trait} nor {self_type.name} is declared in this module", token)
            required = self.trait_table[resolved]
            if methods[0].attrs.get("derived_unspelled"):
                self.error("E220", f"{trait} from fields cannot name its module {trait.split('.')[0]}, which has another meaning in the generated method",
                           token, "Import the module under another name.")
            for method in methods:
                name = method.attrs.pop("trait_pending")
                if name not in required: self.error("E222", f"Trait {trait} has no method {name}", method.token)
                method.attrs["trait_impl"] = (resolved, name)
                # == means this Equal. The mark stays when lowering has removed the trait itself.
                if trait_module(required) == "base.equal": method.attrs["base_equal"] = True
                checks.append((method, required[name], trait))
            provided = {method.attrs["trait_impl"][1] for method in methods}
            missing = [name for name in required if name and name not in provided and not required[name].attrs.get("trait_default")]
            if missing:
                from crank_lang.frontend.traits import missing_method_notes
                raise Fault("E222", f"Impl of {trait} for {self_type.name} is missing {', '.join(missing)}", token,
                            notes=missing_method_notes(required, missing))
        return scope, checks
    def real(self, path):
        found = self._real_paths.get(path)
        if found is None:
            found = self._real_paths[path] = Path(path).resolve()
            # A resolved path is its own answer: visit asks again with it.
            self._real_paths.setdefault(found, found)
        return found
    def source_exists(self, path):
        return path.is_file()
    def _bundled_core(self, path):
        found = self._core_paths.get(path)
        if found is None: found = self._core_paths[path] = bundled_core(path)
        return found
    def _file_in_bundled_folder(self, file):
        """Whether the source file of a token lies directly in base/ or core/."""
        found = self._bundled_files.get(file)
        if found is None: found = self._bundled_files[file] = Path(file).parent in _BUNDLED_FOLDERS
        return found
    def visit(self, path, entry=False, import_token=None):
        path = self.real(path)
        if self._entry is None:
            self._entry = path
            own = file_target(path)
            if self.target is None: self.target = own or "native"
            if own not in {None, self.target}: self.error("E297", f"{path.name} is a file for target {own}, not {self.target}", Parser("", file=str(path)).t)
        if len(self.active)>128: self.error("E201","Import nesting exceeds 128 modules",import_token)
        if path in self._active_paths: self.error("E201", import_cycle_message(self.active, path), import_token)
        if path in self.modules: return self.modules[path]
        asked(path)
        if path in self.inline_sources: source = self.inline_sources[path]
        elif not self.source_exists(path): self.error("E202", f"Module file not found: {path}", import_token)
        else: source = self.read_source(path)
        self.sources[str(path)] = source
        from crank_lang.support.compiler_profile import phase
        with phase("parse"):
            identity = None
            item_docs = self.item_docs if entry and self.item_docs is not None and "///" in source else None
            if self.stable_identities and (
                    self.parse_cache is None or not self.parse_cache.collect_identities):
                # Identity capture shares this parse's lossless token stream.
                # A non-identity ParseCache is bypassed rather than re-lexed.
                from hashlib import sha256
                from crank_lang.incremental.semantic_identity import build_module_identity
                identities = []
                def capture_identity(parsed, tokens):
                    identities.append(build_module_identity(
                        path, source, parsed,
                        source_sha256=sha256(source.encode("utf-8")).hexdigest(),
                        _tokens=tokens))
                doc_options = {} if item_docs is None else {"item_docs": item_docs}
                program = _parse_module(path, source, _identity_sink=capture_identity, **doc_options)
                identity, = identities
                self.module_identities[str(path)] = identity
            elif self.parse_cache is None:
                program = (_parse_module(path, source) if item_docs is None
                           else _parse_module(path, source, item_docs=item_docs))
            elif item_docs is not None:
                program, identity = self.parse_cache.parse_with_item_docs(path, source, item_docs)
                if identity is not None:
                    self.module_identities[str(path)] = identity
            elif self.parse_cache.collect_identities:
                program, identity = self.parse_cache.parse_with_identity(path, source)
                self.module_identities[str(path)] = identity
            else:
                program = self.parse_cache.parse(path, source)
            if self.stable_identities:
                if identity is None:
                    raise ValueError("Stable declaration IDs require parser-token identities")
                self._stamp_declaration_identities(program, identity)
        index = self.module_number(path)
        if not entry:
            # Only the root file's tests run (SPEC.md, Tests). Parsing has already
            # reported syntax errors in an imported test; its body is never checked.
            program.children = [n for n in program.children if n.kind != "test"]
        for node in program.children: node.attrs["module_id"] = index
        if path == _BASE_ATOMIC:
            # Cell access outside the atomic operations is E764, not the generic E206.
            for node in program.children: node.attrs["base_atomic"] = True
        decls = {n.value:n for n in program.children if n.kind in {"fn","foreign_allocator","type","context","enum"}}
        renamed = {
            name: f"@template_{index}_{name}" if node.attrs.get("type_params") else (
                name if entry else f"m{index}__{name}")
            for name, node in decls.items()
        }
        if entry: self.entry_functions = frozenset(name for name, node in decls.items() if node.kind == "fn")
        public = {name:renamed[name] for name,n in decls.items() if n.attrs.get("export")}
        exported_constants = program.attrs.get("exported_constants", {})
        pending_constants = program.attrs.get("pending_constants", {})
        for name in (*exported_constants, *program.attrs.get("exported_aliases", {}),
                     *(name for name, node in pending_constants.items() if node.attrs.get("export"))):
            public[name] = f"@constant_{index}_{name}"
        self.exported_constants[path] = exported_constants
        in_core = self._bundled_core(path)
        # A bundled host module can itself be the entry (e.g. crank test).
        # There is no import token then, so report at its module declaration.
        if entry and path.parent == BUNDLED_CORE:
            require_platform_module(f"core:{path.stem}", self.platform, program.token)
            if path.stem in TARGET_RESTRICTED_MODULES:
                self.target_restricted_imports[TARGET_RESTRICTED_MODULES[path.stem]] = program.token
        if in_core and Path(path).stem == "host":
            # Host tokens are affine without owning storage (ownership.affine).
            for n in decls.values():
                if n.kind == "type": n.attrs["capability"] = True
                n.attrs["capability_module"] = True
            self.host_symbols = dict(renamed)
        if in_core:
            # Bundled core.* functions may reach the host streams directly:
            # their Stream argument, not the IO context, carries the authority.
            for n in decls.values():
                if n.kind == "fn": n.attrs["core_module"] = True
        for n in decls.values():
            if (n.attrs.get("foreign") or n.attrs.get("c_layout") or n.attrs.get("c_export")) and in_core:
                self.error("E374", 'core: modules cannot declare extern "C" functions or types', n.token)
        self.core_only[path] = {name for name, n in [*decls.items(), *program.attrs.get("traits", {}).items()]
                                if n.attrs.get("export_core")} | set(program.attrs.get("package_constants", ()))
        for name, node in decls.items():
            if node.kind == "fn":
                operands, runtime = [], 0
                for i, param in enumerate(node.attrs["params"]):
                    if not param.attrs["comptime"]: runtime += 1
                    elif param.attrs["type"] == _TYPE_OPERAND: operands.append(i)
                self.type_operands[renamed[name]] = operands
                self.runtime_arity[renamed[name]] = runtime
            elif node.kind == "enum":
                self.enums.add(renamed[name])
            elif node.attrs.get("distinct"):
                self.distinct_types.add(renamed[name])
        self.modules[path] = public
        self.active.append(path)
        self._active_paths.add(path)
        in_bundled_folder = path.parent in _BUNDLED_FOLDERS
        imported = {}; constant_imports = {}; alias_imports = {}
        # Namespace name -> (module spelling, exported symbols, core-only names).
        namespaces, namespace_sites = {}, {}
        for n in program.children:
            if n.kind != "import": continue
            module_name, names, namespace = self.import_parts(n)
            if module_name in COMPILER_MODULES:
                if module_name == "base:simd": self.has_simd = True
                # Compiler-provided module: its members are intrinsics, not source.
                symbols, package_only, scope = COMPILER_MODULES[module_name], frozenset(), "base: modules"
            else:
                # Only a platform check or a restricted module needs the
                # chain back to the program's own import in a bundled file.
                restricted = module_name in TARGET_RESTRICTED_MODULES.values()
                if self.platform is not None or restricted:
                    own = None
                    if in_bundled_folder:
                        own = next((at for at in reversed(self.followed_imports)
                                    if not self._file_in_bundled_folder(at[1].file)), None)
                    site = n.token if own is None else own[1]
                    if self.platform is not None:
                        through = () if own is None else [name for name, _ in self.followed_imports[self.followed_imports.index(own):]]
                        require_platform_module(module_name, self.platform, site, through)
                    if restricted: self.target_restricted_imports.setdefault(module_name, site)
                target = self.resolve_import(path, module_name, n.token)
                if module_name.startswith(("core.", "base.")) and not target.is_file():
                    if has_module(Path(__file__).parents[2].joinpath(*module_name.split(".")).with_suffix(SOURCE_SUFFIX)):
                        spelled = module_name.replace(".", ":", 1).replace(".", "/")
                        self.error("E203", f'{module_name} is imported as a whole: import "{spelled}"', n.token,
                                   f"Qualify its names: {module_name.rsplit('.', 1)[-1]}.{names[0]}")
                if path in self.inline_sources and not module_name.startswith(("base:", "core:")):
                    self.error("E203", "A program given as text has no folder: it can import only base: and core: modules", n.token)
                resolved_target = self.real(target)
                self.imports.append((path, module_name, resolved_target, n.token))
                self.followed_imports.append((module_name, n.token))
                try: symbols = self.visit(target, import_token=n.token)
                finally: self.followed_imports.pop()
                if file_target(target): self.check_target_files(target)
                # Names the target exports only to its package, hidden from this importer.
                package_only = self.core_only[resolved_target]
                if package_only and same_package(path, resolved_target): package_only = frozenset()
                scope = "core.* modules" if self._bundled_core(target) else "modules in its package"
            if namespace is not None:
                if namespace in namespaces or namespace in imported or namespace in renamed:
                    self.error("E293", f"Namespace {namespace} conflicts with another module symbol", n.token,
                               f'Rename it: import "{module_name}" as other_name')
                namespaces[namespace] = (module_name, symbols, package_only, scope)
                namespace_sites[namespace] = n.token
                if module_name not in COMPILER_MODULES:
                    # Constants and aliases are read through the namespace under their dotted spelling.
                    for exported, found in ((self.exported_constants, constant_imports), (self.exported_aliases, alias_imports)):
                        found.update({f"{namespace}.{name}": value for name, value in exported.get(resolved_target, {}).items()
                                      if name not in package_only})
            for name in names:
                if name not in symbols: self.error("E204", f"{name} is not exported by {module_name}", n.token)
                if name in package_only:
                    self.error("E204", f"{name} is exported by {module_name} only to {scope}", n.token)
                if name in imported or name in renamed or name in constant_imports or name in alias_imports:
                    self.error("E104", f"Import conflicts with declaration {name}", n.token)
                if name in namespaces:
                    self.error("E293", f"Namespace {name} conflicts with another module symbol", n.token)
                if name in self.exported_constants.get(resolved_target, {}):
                    constant_imports[name] = self.exported_constants[resolved_target][name]
                elif name in self.exported_aliases.get(resolved_target, {}):
                    alias_imports[name] = self.exported_aliases[resolved_target][name]
                else: imported[name] = symbols[name]
        if pending_constants:
            # Constants that read imported ones: every import is visited now, and an
            # import cycle was refused before any value could be read through it.
            from crank_lang.frontend.frontend import evaluate_pending_constants
            known = {**program.attrs.get("local_constants", {}), **constant_imports}
            folded, faults = evaluate_pending_constants(pending_constants, known)
            if faults:
                d = faults[0]
                self.error(d.code, d.message, d.token, d.hint)
            constant_imports.update(folded)
            exported_constants.update({name: value for name, value in folded.items() if pending_constants[name].attrs.get("export")})
        if not in_core:
            # Prelude: Host and stdio need no import. Bound only when the module
            # names them, so modules that do not use them load nothing extra.
            declared = program.attrs.get("traits", {})
            # The substring test is a plain scan; the word test runs only for a spelling that occurs.
            wanted = [name for name in PRELUDE_NAMES if name not in imported and name not in renamed
                      and name not in declared and name in source and re.search(rf"\b{name}\b", source)]
        else:
            # Core modules see Equal without an import too; Host and stdio stay outside core.
            declared = program.attrs.get("traits", {})
            wanted = [] if ("Equal" not in source or "Equal" in imported or "Equal" in declared
                            or not re.search(r"\bEqual\b", source)) else ["Equal"]
        if wanted:
            token = program.children[0].token if program.children else None
            for module in dict.fromkeys(PRELUDE_MODULES[name] for name in wanted):
                prelude = self.resolve_import(path, module)
                # path is already real, and real() keeps one answer per spelling in this load.
                real_prelude = self.real(prelude)
                if real_prelude == path: continue
                self.unnamed_imports.add(real_prelude)
                symbols = self.visit(prelude, import_token=token)
                for name in wanted:
                    if PRELUDE_MODULES[name] == module: imported[name] = symbols[name]
        # The enums that the builtins called here fail with; no name is bound.
        enums_read = program.attrs.get("enums_read", ())
        for module in sorted(name for name in enums_read if name.startswith("core.") and name != "core.Error"):
            declared = self._enum_files.get(module)
            if declared is None:
                declared = self._enum_files[module] = select_file(
                    BUNDLED_CORE.parent.joinpath(*module.split(".")).with_suffix(SOURCE_SUFFIX), self.target)
            if self.real(declared) != path:
                self.visit(declared)
                self.read_for_enum = True
        if path.parent != COMPILER_ENUMS:
            for namespace in [name for name, (module, *_) in namespaces.items() if module == "base:c"]:
                if "non_null" in source or f"{namespace}.Error" in enums_read:
                    module, symbols, package_only, scope = namespaces[namespace]
                    namespaces[namespace] = module, {**symbols, **self.compiler_enum("c")}, package_only, scope
            # import "base:task" names task.Givable and task.Shareable; the task forms keep the
            # compiler-known members of the same namespace (task_forms.py).
            task_traits = frozenset(namespaces["task"][1]) if namespaces.get("task", ("",))[0] == "base:task" else frozenset()
            task_enum = ("task" not in namespaces or task_traits) and "task" in enums_read
            if task_enum:
                module, symbols, package_only, scope = namespaces.get("task", ("task", {}, frozenset(), ""))
                namespaces["task"] = module, {**symbols, **self.compiler_enum("task")}, package_only, scope
        else: task_enum, task_traits = False, frozenset()
        # A file that calls format.write needs what the calls are made of (format_calls.py); no name is bound.
        writers = {}
        for namespace, (module, symbols, *_) in namespaces.items():
            if module != "core:format" or not re.search(rf"\b{namespace}\s*\.\s*write\b", source): continue
            helpers = self.real(BUNDLED_CORE / f"format_write{SOURCE_SUFFIX}")
            if path == helpers: continue
            self.unnamed_imports.add(helpers)
            writers[namespace] = symbols, self.visit(helpers), self.visit(BUNDLED_CORE / f"text{SOURCE_SUFFIX}")
        self.scopes[str(path)] = namespaces, imported
        mapping = {**imported, **renamed}
        def qualified(namespace, member, token):
            if namespace not in namespaces:
                self.error("E294", f"Unknown namespace {namespace}", token,
                           f'Write import "{bundled_spelling(namespace)}"' if bundled_spelling(namespace) else
                           "Import the module that it names, for example import \"core:text\" for text.")
            module_name, symbols, package_only, scope = namespaces[namespace]
            if member not in symbols:
                self.error("E204", f"{member} is not exported by {module_name}", token)
            if member in package_only:
                self.error("E204", f"{member} is exported by {module_name} only to {scope}", token)
            return symbols[member]
        # Symbols that a namespace member resolved to. They are generated
        # names (E207 keeps them out of source), so none is a key of mapping.
        resolved_symbols = set()
        local_binders = _LOCAL_BINDERS
        shadowing = None  # the faults of check_local, once there is a first one
        def shadows(code, message, token, hint="", name=None, *, namespace=None):
            """Raise the first fault of check_local with every other one of this file."""
            nonlocal shadowing
            if namespace is not None:
                notes = ((f"{namespace} is imported here", namespace_sites[namespace]),)
            else:
                declared = decls.get(name)
                if declared is None and name in mapping:
                    declared = next((n for n in self.units if n.value == mapping[name]), None)
                notes = () if declared is None else ((f"{name} is declared here", declared.token),)
            fault = Fault(code, message, token, hint, notes=notes)
            if shadowing is not None:
                shadowing.setdefault(token.start, fault.diagnostic)
                return
            shadowing = {token.start: fault.diagnostic}
            for n in program.children: verify_declaration(n)
            fault.more = tuple(shadowing.values())[1:]
            try: raise fault
            finally: fault = None  # its traceback holds this frame
        def check_local(node):
            """Refuse a local name that shadows a module symbol (E205) or a namespace (E293)."""
            if node.kind in local_binders:
                if node.value in mapping:
                    shadows("E205", f"Local name {node.value} shadows a module symbol", node.token, name=node.value)
                if node.value in namespaces and not (task_enum and node.value == "task"):
                    spelled = namespaces[node.value][0]
                    shadows("E293", f"Local name {node.value} shadows an imported namespace", node.token,
                            f'Rename the local, or the namespace: import "{spelled}" as {spelled.split(":")[0]}_{node.value}',
                            namespace=node.value)
            if node.attrs:
                if "pattern" in node.attrs:  # a destructuring let or a match arm with named fields
                    for binding in node.attrs["pattern"].values():
                        if binding.value in mapping: shadows("E205", f"Local name {binding.value} shadows a module symbol", binding.token, name=binding.value)
                if node.kind == "arm" and node.attrs["payload_name"] in mapping:
                    shadows("E205", "Pattern binding shadows a module symbol", node.token, name=node.attrs["payload_name"])
        def release():
            """Empty the cells of the recursive closures below.

            Each closure is in its own cell, and together they hold this loader and the
            tree of the module: without this only a full collection would free them.
            """
            nonlocal verify_local, bind_namespace_members, ty, rewrite
            verify_local = bind_namespace_members = ty = rewrite = None
        # Every import is visited by now, so no other visit is unfinished past this point.
        self._release_visit = release
        def verify_local(node):
            """The shadowing check alone: every node that can bind a local, in source order."""
            attrs = node.attrs
            if (node.kind in local_binders and (node.value in mapping or node.value in namespaces)
                    or attrs and ("pattern" in attrs or node.kind == "arm")):
                check_local(node)
            for c in node.children:
                if c.children or c.attrs or c.kind not in _PLAIN_LEAVES: verify_local(c)
            if attrs and not _WALKED_ATTRIBUTES.isdisjoint(attrs):
                for key in ("params", "body", "else", "arms"):
                    for c in attrs.get(key, ()): verify_local(c)
        def verify_declaration(n):
            if n.kind in {"fn","test"}: verify_local(n)
            for parameter in n.attrs.get("type_params", ()): verify_local(parameter)
        def bind_namespace_members(n, verify=False, top=False):
            """Replace every namespace.member expression by the symbol it names.

            With verify, the same walk makes the shadowing check of verify_local for the
            nodes that check reaches. The caller reports through verify_declaration when
            this walk fails, so a diagnostic never depends on the two being one walk.
            """
            kind, attrs = n.kind, n.attrs
            if verify and (kind in local_binders and (n.value in mapping or n.value in namespaces)
                           or attrs and ("pattern" in attrs or kind == "arm")):
                check_local(n)
            # Only these four kinds can spell a namespace; every other node is just walked.
            if kind in _NAMESPACE_KINDS:
                if (writers and kind == "call" and n.children[0].kind == "member" and n.children[0].value == "write"
                        and n.children[0].children[0].kind == "name" and n.children[0].children[0].value in writers):
                    from crank_lang.frontend.format_calls import attach
                    attach(n, *writers[n.children[0].children[0].value])
                if kind == "call" and n.children[0].kind == "member" and n.children[0].value == "location":
                    member = n.children[0]
                    owner = member.children[0]
                    if owner.kind == "name" and owner.value in namespaces and namespaces[owner.value][0] == "base:source":
                        if len(n.children) != 1:
                            self.error("E108", "source.location expects no arguments", n.token)
                        # Resolve before specialization. Never embed the checkout directory.
                        at = member.token
                        filename = path.name.encode("utf-8", "replace").decode("utf-8")
                        n.kind, n.value, n.children = "literal", f"{filename}:{at.line}:{at.col}", []
                        return
                if (kind == "member" and n.children[0].kind == "name" and n.children[0].value in namespaces
                        and (n.value == "Error" or n.children[0].value != "task" or not task_enum or n.value in task_traits)):
                    symbol = qualified(n.children[0].value, n.value, n.token)
                    if symbol == "@source.location":
                        self.error("E108", "Call source.location() directly", n.token)
                    resolved_symbols.add(symbol)
                    n.kind, n.value, n.children = "name", symbol, []
                    return
                if (kind == "call" and n.children[-1].attrs.get("variant_payload") and n.children[0].children[0].kind == "name"
                        and n.children[0].children[0].value in namespaces):
                    # An uppercase namespace: Name.Record { ... } is a record, not a variant.
                    record = n.children[-1]
                    n.kind, n.value, n.children, n.token = "record", f"{n.children[0].children[0].value}.{n.children[0].value}", [], record.token
                    n.attrs = {"fields": record.attrs["fields"]}
                    kind, attrs = "record", n.attrs
                if kind == "record" and "." in n.value:
                    namespace, member = n.value.split(".", 1)
                    written, n.value = n.value, qualified(namespace, member, n.token)
                    target = alias_imports.get(written)
                    if target is not None and target.elem is None and target.size is None and "instance_type" not in attrs:
                        # namespace.Alias { ... } constructs the alias's record; the type pass resolves the arguments.
                        if target.args: attrs["instance_type"] = Ty(written)
                        n.value = target.name
                    resolved_symbols.add(n.value)
                if kind == "arm" and "." in attrs["enum"]:
                    namespace, member = attrs["enum"].split(".", 1)
                    attrs["enum"] = qualified(namespace, member, n.token)
                    resolved_symbols.add(attrs["enum"])
            for c in n.children:
                # A name or literal with neither children nor attributes binds and declares nothing.
                if c.children or c.attrs or c.kind not in _PLAIN_LEAVES: bind_namespace_members(c, verify)
            if attrs and not _WALKED_ATTRIBUTES.isdisjoint(attrs):
                # verify_local reads neither record fields nor the type parameters of a nested node.
                for c in attrs.get("params", ()): bind_namespace_members(c, verify)
                for c in attrs.get("type_params", ()): bind_namespace_members(c, top)
                for key in ("body", "else", "arms"):
                    for c in attrs.get(key, ()): bind_namespace_members(c, verify)
                fields = attrs.get("fields")
                if fields:
                    for c in fields.values(): bind_namespace_members(c)
        trait_scope, trait_checks = self._resolve_traits(program, index, entry, decls, renamed, imported, mapping, public, qualified,
                                                         _resolved_builtin_module_name(path))
        if entry and self.item_docs is not None:
            self.item_docs["constants"].update(constant_imports)
            self.item_docs["symbols"] = {**mapping, **{
                f"{namespace}.{name}": symbol
                for namespace, (_, symbols, package_only, _) in namespaces.items()
                for name, symbol in symbols.items() if name not in package_only
            }}
            self.item_docs["aliases"].update(alias_imports)
        # In the order of their spellings here: the names of traits hold the numbers of modules.
        trait_ids = tuple(dict.fromkeys(trait_scope[name] for name in sorted(trait_scope)))
        projections = {}
        local_applied = program.attrs.get("applied_aliases", {})
        alias_operands = set()
        def ty(t, context, parameters, strict=False, argument=False):
            if not isinstance(t,Ty):
                for symbol in sorted(t.symbols) if isinstance(t, Affine) else ():
                    if "." in symbol:  # every exported integer constant is replaced by now
                        if symbol.split(".", 1)[0] not in namespaces:
                            self.error("E180", f"Array length {symbol} is not a compile-time value", context.token,
                                       "Use a literal, a constant, a comptime parameter or a constant of an imported module")
                        qualified(*symbol.split(".", 1), context.token)
                        self.error("E705", f"{symbol} is not an integer constant", context.token)
                return t
            if context.attrs.get("dyn_return") and t.name.startswith(("dyn$", "mutdyn$")):
                return Ty(t.name.partition("$")[0] + "$" + context.attrs["dyn_return"])
            if context.attrs.get("dyn_trait"):
                if context.kind in {"bind", "field"}:
                    trait = context.attrs["dyn_trait"]
                    identity = (qualified(*trait.split(".", 1), context.token)
                                if "." in trait else trait_scope.get(trait))
                    if identity not in self.trait_table:
                        self.error("E220", f"Unknown trait {trait}", context.token)
                    context.attrs["dyn_trait"] = identity
                return Ty(("mutdyn$" if context.attrs.get("dyn_mut") else "dyn$") + context.attrs["dyn_trait"])
            if t.name == "@simd.Vector":
                return Ty(t.name, ty(t.elem, context, parameters, strict, argument=True),
                          ty(t.size, context, parameters, strict))
            if t.name not in parameters and t.elem is None and t.size is None and not t.args:
                # The context is the whole type operand, including for a
                # nested argument. Save the fully resolved type at that root.
                if context.kind in {"name", "call"} and (t.name in operand_aliases or t.name in local_applied):
                    if t.name not in operand_aliases:
                        # The alias is declared outside the caller's type parameters.
                        operand_aliases[t.name] = ty(local_applied[t.name], context, frozenset(), argument=True)
                    alias_operands.add(id(context))
                    return operand_aliases[t.name]
                if t.name in alias_imports:
                    return alias_imports[t.name]
            if "." in t.name and t.name.split(".")[0] not in parameters:
                namespace, member = t.name.split(".", 1)
                if namespace not in namespaces and namespace in mapping and not t.args and t.elem is None:
                    projections[id(context)] = context
                    return Ty("@projection", size=(mapping[namespace], namespace, member))
                name = qualified(namespace, member, context.token)
                known = True
            else:
                # T.Item, an associated type of a type parameter, stays as written.
                # A type with an element is one of the compiler's own forms: a declaration named slice is not []T.
                name = t.name if t.elem is not None or t.name in parameters else mapping.get(t.name, t.name)
                known = (t.name in parameters or t.name in mapping or t.name in TYPES or t.name == "IO"
                         or t.elem is not None or t.name in resolved_symbols
                         or t.name in RAW_POINTER_TYPES or t.name in {"Opaque", "CFn"}
                         or t.name.split(".")[0] in parameters)
            if not known and (strict or argument or t.args):
                code = "E130" if argument or t.args else "E102"
                self.error(code, f"Unknown type {t.name} in this module", context.token)
            if name == "@simd.Vector":
                if len(t.args) != 2 or t.size is None:
                    self.error("E385", "Vector expects an element type and a comptime lane count", context.token)
                return Ty(name, ty(t.args[0], context, parameters, strict, argument=True),
                          ty(t.size, context, parameters, strict))
            if t.name.endswith(".Vector") and Ty("@simd.count") in t.args:
                self.error("E130", "Generic data arguments must be types", context.token)
            # An absent element or length and an integer length are returned as they are: no call for them.
            element = t.elem
            if element is not None: element = ty(element, context, parameters, strict, argument)
            args = tuple(ty(arg, context, parameters, strict, argument=True) for arg in t.args) if t.args else ()
            size = t.size
            if t.name.endswith(".Vector"): size = None
            elif size is not None and type(size) is not int: size = ty(size, context, parameters, strict)
            # Rebuild even an unchanged type. Separate worker parses
            # do not share the parser's singleton types across modules.
            return Ty(name, element, size, args)
        # Imported targets already carry the declaring module's symbols.
        operand_aliases = {name: target for name, target in alias_imports.items()
                           if target.name == "@simd.Vector" or target.name.startswith("@template_")}
        if operand_aliases:
            for namespace, (_, symbols, _, _) in namespaces.items():
                for member, symbol in symbols.items():
                    target = operand_aliases.get(f"{namespace}.{member}")
                    if target is not None:
                        operand_aliases[symbol] = target
        if any(module_name == "base:simd" for module_name, *_ in namespaces.values()):
            for alias, target in program.attrs.get("vector_aliases", {}).items():
                target = substitute_constant_sizes(target, constant_imports, program.token)
                target = ty(target, program, frozenset())
                _validate_vector_alias(self, target, program.token)
                if target.name == "@simd.Vector":
                    operand_aliases[alias] = target
        # An exported alias names its target in this module's spelling.
        self.exported_aliases[path] = {name: ty(substitute_constant_sizes(target, constant_imports, program.token)
                                                 if target.name.endswith(".Vector") else target,
                                                 program, frozenset())
                                       for name, target in program.attrs.get("exported_aliases", {}).items()}

        def check_type_operand(operand, parameters, *, argument=False):
            # Keep value members out of type positions. A named declaration
            # can also supply an associated type after all impls are known.
            try:
                raw = type_operand(operand, parameters=parameters)
            except Fault as fault:
                if fault.diagnostic.code != "E130": raise
                raw = type_operand(operand, parameters=parameters | mapping.keys())
                resolved = ty(raw, operand, parameters, argument=argument)
                if id(operand) not in projections: raise
                operand.attrs["projected_operand"] = resolved
                return
            resolved = ty(raw, operand, parameters, argument=argument)
            if id(operand) in alias_operands:
                operand.attrs["alias_type_operand"] = resolved

        def check_applied_operand(operand, parameters):
            if (operand.kind == "name" and operand.value not in parameters
                    and (operand.value in operand_aliases or operand.value in local_applied)):
                check_type_operand(operand, parameters, argument=True)
                return
            if operand.kind == "member" and operand.children[0].kind == "name" and operand.children[0].value in mapping:
                check_type_operand(operand, parameters)
            if operand.kind == "call":
                head = operand.children[0]
                if head.kind != "name": return
                container = (len(operand.children) == 2 and head.value in {"Buffer", "Slab", "Id", "[]"})
                if mapping.get(head.value, head.value).startswith("@template_") or (
                        container and (local_applied or operand_aliases)):
                    check_type_operand(operand, parameters)
        # Trait methods resolve on the receiver type in the checker.
        trait_methods = {method for trait in trait_ids for method in self.trait_table[trait]}
        # A method of a trait this module cannot see must not resolve here.
        known_methods = {method for methods in self.trait_table.values() for method in methods}
        def check_function_operands(callee, parts, parameters, strict, name=None):
            if name is None: name = mapping.get(callee.value)
            if (strict and name is None and callee.value not in RESERVED_DECLARATIONS and callee.value not in RAW_POINTER_TYPES
                    and callee.value not in NUMERIC_INTRINSICS and callee.value not in trait_methods and callee.value != "dyn"
                    and not calls_local(callee)):
                if callee.value in {"wrapping_add", "wrapping_mul"}: self.error("E384", f"{callee.value} is spelled int.{callee.value}", callee.token)
                import difflib  # only a failed lookup needs suggestions
                hint = difflib.get_close_matches(callee.value, [name for name, symbol in mapping.items() if symbol in self.runtime_arity], n=1)
                self.error("E101", f"Unknown function {callee.value} in this module", callee.token, f"Did you mean {hint[0]}?" if hint else "")
            operands = self.type_operands.get(name, ())
            # A call that omits its whole comptime block has no type operands to resolve.
            if not operands or len(parts) == self.runtime_arity[name] + 1: return
            for index in operands:
                if index + 1 < len(parts):
                    check_type_operand(parts[index + 1], parameters, argument=True)
        certify_node = self._certify_source_node
        certify_call = self._certify_source_call
        certifying = has_calls = False
        # The callees of the current declaration that name a local, found once one of them is no known function.
        declaration = local_callees = None
        def calls_local(callee):
            nonlocal local_callees
            if local_callees is None:
                local_callees = found = set()
                _walk_names([declaration], {}, lambda n, scope, called: found.add(id(n)) if called and scope.get(n.value) else None)
            if id(callee) not in local_callees: return False
            # The functions of the entry keep their names, so the passes that look a callee up by its name need to know.
            if callee.value in self.entry_functions: callee.attrs["names_local"] = True
            return True
        def is_enum(name): return mapping.get(name, name) in self.enums
        def rewrite(n, parameters=frozenset(), strict=not entry, *, _call_head=False, _callee=False):
            nonlocal certifying, has_calls
            # One read of the kind chooses the work of this node. A name, the commonest node, is done
            # after one test, and a node without attributes reads none. The order of every check of
            # one node is the order it had when each kind was tested in turn.
            kind = n.kind
            if kind == "member":
                if not _callee:
                    construct_unit(n, is_enum)
                    kind = n.kind
            elif kind == "call" and len(n.children) == 1: construct_unit(n, is_enum)
            attrs = n.attrs
            if attrs and attrs.get("type_params"):
                parameters = {param.value for param in attrs["type_params"]}
                strict = True
            elif kind == "fn":
                parameters = {param.value for param in attrs["params"] if param.attrs["comptime"]}
                # A trait's associated types are names of its signatures only.
                parameters |= set(attrs.get("trait_types", ()))
                strict = not entry or any(param.attrs["comptime"] and param.attrs["type"] == _TYPE_OPERAND
                                          for param in attrs["params"])
            if kind == "name":
                value = n.value
                if value in namespaces and not (task_enum and value == "task"):
                    self.error("E294", f"Namespace {value} is not a value", n.token,
                               f"Call one of its exported functions: {value}.name(...)")
                n.value = mapping.get(value, value)
            elif kind == "call":
                # Resolution only reads a few type positions. Keep the
                # callee at slot zero instead of copying every argument list.
                parts = n.children
                callee = parts[0]
                if callee.kind == "name":
                    if callee.value in resolved_symbols:
                        # namespace.function(...) is a direct call of the export.
                        if self.type_operands.get(callee.value):
                            check_function_operands(callee, parts, parameters, strict, callee.value)
                    else:
                        check_function_operands(callee, parts, parameters, strict)
                        if callee.value in {"key_hash", "key_equal", "key_policy_check"}:
                            for operand in parts[1:3 if callee.value == "key_policy_check" else 2]:
                                ty(type_operand(operand), operand, parameters, argument=True)
                        type_index = TYPE_OPERAND_POSITIONS.get(callee.value)
                        if type_index is not None and type_index + 1 < len(parts):
                            operand = parts[type_index + 1]
                            check_applied_operand(operand, parameters)
                            if not entry and operand.kind == "name" and "alias_type_operand" not in operand.attrs:
                                ty(Ty(operand.value), operand, parameters, argument=True)
                elif callee.kind == "member":
                    owner = callee.children[0]
                    if callee.value in known_methods:
                        # bind_namespace_members checked the export of ns.Trait. The call
                        # can be its only use here, with no bound or impl in trait_ids.
                        if owner.kind == "name" and owner.value in resolved_symbols and owner.value in self.trait_table:
                            n.attrs["trait_scope"] = (owner.value,)
                        else:
                            n.attrs["trait_scope"] = trait_ids
                    head = owner.children[0] if owner.kind == "call" else owner
                    if head.kind == "name" and mapping.get(head.value, head.value) in self.enums:
                        check_applied_operand(owner, parameters)
                    if not (owner.kind == "name" and (owner.value in mapping or owner.value in resolved_symbols)):
                        # For an invalid value.method() retain only an unambiguous
                        # source spelling. Never resolve a call by this hint.
                        if owner.kind == "name" and callee.value not in mapping:
                            candidates = [(f"{alias}.{callee.value}", symbols[callee.value])
                                          for alias, (_, symbols, private, _) in namespaces.items()
                                          if callee.value not in private and symbols.get(callee.value) in self.runtime_arity]
                            if callee.value in trait_methods:
                                candidates.extend((f"{name}.{callee.value}", symbol)
                                                  for name, symbol in trait_scope.items()
                                                  if callee.value in self.trait_table[symbol])
                            if len(candidates) == 1:
                                n.attrs["receiver_hint"] = candidates[0]
                        callee.value = mapping.get(callee.value, callee.value)
            elif kind in _RENAMED_KINDS:
                if kind == "record":
                    if ("instance_type" not in attrs and "variant_payload" not in attrs
                            and n.value in alias_imports and n.value not in parameters):
                        # A record literal that names an imported alias constructs the alias's record.
                        target = alias_imports[n.value]
                        if target.elem is None and target.size is None:
                            # Left as the alias: the type pass below replaces it by the exporter's resolved type.
                            if target.args: attrs["instance_type"] = Ty(n.value)
                            n.value = target.name
                    if strict and "instance_type" not in attrs and "variant_payload" not in attrs and (
                            n.value not in mapping and n.value != "IO" and n.value not in resolved_symbols):
                        self.error("E102", f"Unknown record {n.value} in this module", n.token)
                n.value = mapping.get(n.value, n.value)
            elif kind == "arm":
                if strict and not entry and attrs["enum"] not in mapping and attrs["enum"] not in parameters and attrs["enum"] not in resolved_symbols:
                    self.error("E102", f"Unknown enum {attrs['enum']} in this module", n.token)
                attrs["enum"] = mapping.get(attrs["enum"], attrs["enum"])
            elif kind == "with":
                if strict and not entry and n.value not in mapping and n.value != "IO":
                    self.error("E102", f"Unknown context {n.value} in this module", n.token)
                n.value = mapping.get(n.value, n.value)
            if attrs and not _RESOLVED_ATTRIBUTES.isdisjoint(attrs):
                for key in ("type", "resolved", "return", "trait_self", "enum_type", "instance_type", "key_policy_type"):
                    if key in attrs: attrs[key] = ty(attrs[key], n, parameters, strict)
                for policy_member in ("key_policy_hash", "key_policy_equal"):
                    if policy_member in attrs:
                        policy_name = attrs[policy_member]
                        if "." in policy_name: attrs[policy_member] = qualified(*policy_name.split("."), n.token)
                        elif policy_name in mapping: attrs[policy_member] = mapping[policy_name]
                        else: self.error("E101", f"Unknown policy function {policy_name} in this module", n.token)
                using = attrs.get("using")
                if using:
                    if not entry and using not in mapping and using != "IO":
                        self.error("E102", f"Unknown context {using} in this module", n.token)
                    attrs["using"] = mapping.get(using, using)
            children = n.children
            if (certifying and certify_call is not None
                    and kind == "call" and certify_call(n)):
                has_calls = True
                # A direct callee is resolved as a function name, not a local
                # expression. Rewrite it normally without the lexical test.
                rewrite(children[0], parameters, strict, _call_head=True, _callee=True)
                callee, children = None, children[1:]
            else:
                if certifying and not _call_head and not certify_node(n):
                    certifying = False
                callee = children[0] if kind == "call" else None
            for c in children:
                # Half of all nodes are names and literals without children or attributes:
                # a call would do for them only what stands here.
                if c.kind in _PLAIN_LEAVES and not c.attrs and not c.children:
                    if c.kind == "name":
                        value = c.value
                        if value in namespaces:
                            rewrite(c, parameters, strict)
                            continue
                        c.value = mapping.get(value, value)
                    if certifying and not certify_node(c): certifying = False
                else: rewrite(c, parameters, strict, _callee=c is callee)
            if attrs and not _WALKED_ATTRIBUTES.isdisjoint(attrs):
                for key in ("params", "type_params", "body", "else", "arms"):
                    for c in attrs.get(key, ()): rewrite(c, parameters, strict)
                fields = attrs.get("fields")
                if fields:
                    for c in fields.values(): rewrite(c, parameters, strict)
        # Imported constants become typed literals under the same scoping as
        # module-local ones: a local binding of the same name hides them.
        if constant_imports:
            for n in program.children:
                if n.kind == "import": continue
                replace_constant_names(n, constant_imports,
                                       lambda t, hidden, token=n.token: substitute_constant_sizes(t, constant_imports, token, hidden))
        # A function of the entry keeps its name, so a read of that name where nothing here declares it gets one that
        # nothing has. Bundled modules read no such name.
        unseen = frozenset()
        if self.entry_functions and not entry and not in_bundled_folder:
            unseen = _entry_names_read(self.entry_functions, source) - mapping.keys() - namespaces.keys() - TYPES - RESERVED_DECLARATIONS
        def hide(n, scope, called):
            if n.value in unseen and not called and n.value not in scope: n.value = f"m{index}__{n.value}"
        # Import names are not runtime namespace objects. A local binding may not
        # shadow a module declaration/import; this keeps resolution unambiguous.
        for n in program.children:
            if not namespaces: verify_declaration(n)
            else:
                # One walk checks local names and binds namespace members. Shadowing is reported
                # before any binding fault of the declaration, in the order of its own walk:
                # binding removes only namespace names and so nothing that the check reads.
                try: bind_namespace_members(n, n.kind in {"fn","test"}, True)
                except Exception:
                    verify_declaration(n)
                    raise
            original = n.value
            certifying = certify_node is not None and n.kind == "fn"
            has_calls = False
            declaration, local_callees = n, None
            rewrite(n)
            if unseen: _walk_names([n], {}, hide)
            if certifying:
                candidates = self._scalar_call_bodies if has_calls else self._closed_source_bodies
                candidates.add(id(n))
            if n.kind in {"fn","foreign_allocator","type","context","enum"}:
                if n.kind in {"type", "enum"} and n.value != original:
                    self.type_spellings[n.value] = original
                if not entry: n.attrs["export"]=False
            if n.kind not in {"module","import"}: self.units.append(n)
        from crank_lang.frontend.traits import _shape, conforms, impl_parameters, impl_self_type
        if projections: _project_associated(self, projections, trait_ids, self.exported_aliases[path], program)
        associated = {}
        for method, dispatcher, trait in trait_checks:
            self_type = impl_self_type(method)
            bound = associated.setdefault((method.attrs["trait_impl"][0], str(self_type)), {})
            if not conforms(_shape(method, self_type, len(impl_parameters(method))), _shape(dispatcher, self_type, 1),
                            dispatcher.attrs.get("trait_types", ()), bound):
                self.error("E221", f"{method.attrs['trait_impl'][1]} does not match the signature in trait {trait}", method.token)
        self._active_paths.discard(self.active.pop())
        self.release_closures()
        return public
    def adapt_entry(self):
        """Mint the Host token: main(host: Host) becomes main() with a minted local,
        and a root test "name" (host: Host) block gets its own minted test Host.

        C exports whose first parameter is host: Host and root
        test "name" (host: Host) blocks get the same adapter. It is the only
        caller of core.host.mint outside core.*, so every backend sees an
        ordinary record value and no token exists without an entry.
        """
        host = getattr(self, "host_symbols", {})
        for unit in self.units:
            if unit.attrs.get("module_id", 0) != 0:
                continue
            if unit.kind == "fn" and unit.value == "main":
                params = unit.attrs["params"]
                if not params: continue
                p = params[0]
                if (len(params) != 1 or "Host" not in host or p.attrs["type"] != Ty(host["Host"])
                        or p.attrs.get("comptime")):
                    self.error("E143", "main takes no parameters or exactly (host: Host) from core.host", p.token,
                               "Declare fn main() or fn main(host: Host).")
            elif unit.kind == "test":
                params = unit.attrs.get("params", [])
                if not params: continue
                p = params[0]
                if (len(params) != 1 or "Host" not in host or p.attrs["type"] != Ty(host["Host"])
                        or p.attrs.get("comptime")):
                    self.error("E143", "A test takes no parameters or exactly (host: Host) from core.host", p.token,
                               'Declare test "name" { } or test "name" (host: Host) { }.')
            elif unit.kind == "fn" and unit.attrs.get("c_export"):
                # C enters a C export too: a leading host: Host is minted here
                # and is not part of the C signature.
                params = unit.attrs["params"]
                if (not params or "Host" not in host or params[0].attrs["type"] != Ty(host["Host"])
                        or params[0].attrs.get("comptime")):
                    continue
                p = params[0]
            else:
                continue
            minted = Parser(f"fn m() {{ let {p.value} = {host['mint']}() }}").program().children[0].children[0]
            _restamp(minted, p.token)
            unit.attrs["params"] = unit.attrs["params"][1:]
            unit.children.insert(0, minted)
    def compiler_enum(self, name):
        self.read_for_enum = True
        return self.visit(COMPILER_ENUMS / f"{name}{SOURCE_SUFFIX}")
    def drop_unimported(self):
        """Keep only the error enums of a module that was read for a builtin and is not imported."""
        if not self.read_for_enum: return
        used = {self._entry, *self.unnamed_imports}
        while added := {target for source, _, target, _ in self.imports if source in used} - used: used |= added
        unused = {str(path) for path in self.modules.keys() - used}
        self.units = [unit for unit in self.units if unit.attrs.get("error_enum") or unit.token.file not in unused]
    def discover(self, path, implicit_modules=()):
        """Resolve and rewrite fresh module trees without running the checker.

        implicit_modules names bundled core.* modules a backend compiles into
        the program although no source imports them; their export maps land
        in implicit_symbols.
        """
        from crank_lang.support.compiler_profile import phase
        with phase("resolution"):
            try:
                self.visit(path,entry=True)
                if file_target(self._entry): self.check_target_files(self._entry)
                self.adapt_entry()
                implicit = {name: select_file(BUNDLED_CORE.parent.joinpath(*name.split('.')).with_suffix(SOURCE_SUFFIX), self.target)
                            for name in implicit_modules}
                self.unnamed_imports |= {self.real(declared) for declared in implicit.values()}
                self.implicit_symbols = {name: self.visit(declared) for name, declared in implicit.items()}
                self.drop_unimported()
            finally:
                self.release_closures()
        token = self.units[0].token if self.units else Parser("").t
        self.permissions = self.load_permissions(token)
        if self.permissions is not None:
            roots = {name: Path(root) for name, root in self.permissions.roots}
            for at, reason, hint in module_owners(self._entry, self.imports, roots)[1]:
                raise Fault("E414", f"No library owns this module for certain: {reason}", at, hint)
        if self._named_collections and self._entry not in self.inline_sources:
            # check_pinned only reads pins for roots reached by this program.
            from crank_lang.frontend.lockfile import check_pinned
            interfaces = None
            if self.target_files:
                interfaces = {}
                # Charge each sibling interface read to the first import of its module.
                tokens = {target: at for _, _, target, at in reversed(self.imports)}
                for selected, others in self.target_files.items():
                    at = tokens.get(self.real(selected), token)
                    for file, text in others.items():
                        interfaces[file] = (text, at)
            try:
                brought = []
                self.lock_sha256 = check_pinned(self._entry, self.imports, self._named_collections,
                                                self.sources, self.byte_digests, interfaces=interfaces, c_inputs=brought)
                self.c_inputs = tuple(brought)
            except ConfigError as error: raise error.fault(token) from None
            if self.c_inputs and self.permissions is not None:
                from crank_lang.frontend.permissions import require_extern
                for library in self.c_inputs:
                    require_extern(self.permissions, f"linking the C inputs of {library.name}", library.name, library.name)
        program=Node("program",token,children=self.units)
        if self.c_inputs: program.attrs["c_inputs"] = self.c_inputs
        if getattr(self, "has_simd", False): program.attrs["has_simd"] = True
        if any(node.attrs.get("type_params") for node in self.units):
            program.attrs["type_spellings"] = self.type_spellings
        if any(node.attrs.get("c_export") for node in self.units):
            from crank_lang.frontend.c_interop import c_library_name
            program.attrs["c_library"] = self.library_name or c_library_name(self._entry)
        from crank_lang.ir.stable_names import module_names
        program.attrs["made_at"] = entry_place(str(self.real(self._entry)), self.units)
        program.attrs["module_names"] = module_names(tuple(self.modules), self.real(self._entry), self.imports)
        return program
    def public_names(self):
        """The exported declarations of every module of the program, as the program names them."""
        return frozenset(name for public in self.modules.values() for name in public.values())
    def check(self, program, *, _source_body_reuse=None, _owned_generic_data=False, index_sink=None,
              imported=None, reached_only=False, _share_source_tokens=False):
        from crank_lang.frontend.instance_chains import release_owner
        from crank_lang.support.compiler_profile import phase
        checker=Checker(program, _source_body_reuse=_source_body_reuse,
                        _owned_generic_data=_owned_generic_data)
        checker.source_folder = self.real(self._entry).parent if self._entry else None
        checker.source_collections = self.collection_table()
        checker.public_names = self.public_names()
        checker.index_sink = index_sink
        checker._share_source_tokens = _share_source_tokens
        checker.reached_only = reached_only
        checker.backend_entries = frozenset(name for symbols in self.implicit_symbols.values() for name in symbols.values())
        if imported is not None: checker.imported = imported
        checker.source_inputs = dict(self.sources)
        checker.source_byte_digests = dict(self.byte_digests)
        checker.lock_sha256 = self.lock_sha256
        checker.c_inputs = self.c_inputs
        checker.module_scopes = self.scopes
        # What the backends compare with the target they emit for (target_files.require_target).
        checker.target_restricted_imports = dict(self.target_restricted_imports)
        checker.target_files = (self.target, tuple(sorted({module_stem(path) for path in self.target_files}))) if self.target_files else None
        with phase("checking"):
            try:
                diagnostics=checker.check()
            except RecursionError:
                raise Fault("E003", "Type or expression nesting exceeds the frontend limit", program.token) from None
            finally:
                release_owner(checker)
        checker.module_imports = self._entry, tuple(self.imports)
        checker.permissions = self.permissions  # set last: checking own fn values replaces the state of the checker
        return checker, diagnostics
    def load(self, path, *, reached_only=False):
        program = self.discover(path)
        checker, diagnostics = self.check(program, **({"reached_only": True} if reached_only else {}))  # some loaders have a check of their own
        return program,checker,diagnostics,self.sources

def compile_path(path, *, parse_cache=None, target=None, platform=None, reached_only=False):
    """target selects among the files of a module that has one per target; without it the target
    in the name of the entry file, or native. platform (target_files.PLATFORMS) also refuses the
    modules that its runtime does not have. reached_only leaves out the functions of core: modules
    that the program does not reach, for a caller that runs or builds it and reports on nothing else."""
    return ModuleLoader(parse_cache=parse_cache, target=target, platform=platform).load(path, reached_only=reached_only)


def _compile_path_owned(path, implicit_modules=(), library_name=None, target=None, platform=None, *, compiler_jobs=1, reached_only=True):
    """Check a fresh no-cache parse whose AST the caller never sees.

    Generic data expansion may consume the parser's declaration graphs, as
    on the unexposed session path. The caller must lower the checker once
    with owned lowering and then discard it. compiler_jobs is an experiment: the
    most processes that may parse, this one included. reached_only leaves out the functions of core:
    modules that the program does not reach: lowering would only carry them to a backend that drops them.
    """
    loader = ModuleLoader(target=target, platform=platform)
    loader.library_name = library_name
    if compiler_jobs == 1: program = loader.discover(path, implicit_modules)
    else:
        from crank_lang.incremental.parallel_parse import ParallelParse
        # The workers end with the block, so that later phases have the whole budget.
        with ParallelParse(path, workers=compiler_jobs - 1, target=target, platform=platform) as loader.parse_cache:
            program = loader.discover(path, implicit_modules)
        loader.parse_cache = None  # checking takes this for a load without a cache
    checker, diagnostics = loader.check(program, _owned_generic_data=True, reached_only=reached_only)
    checker.implicit_symbols = loader.implicit_symbols
    return checker, diagnostics, loader.sources
