"""crank.lock: the SHA-256 of every source file a build may read from a named root.

Section 3 of docs/design/tooling-design.md. "crank lock" and "crank add" write pins. A
build checks each file it read from a named root against the lock (E802) and
refuses unsafe or extern in a root that [package] allow-unsafe does not list
(E805). project: is not pinned: version control tracks it. base: and core: ship
with the compiler.

Both checks apply to every program below a crank.toml that reads a named root.
A single file without a crank.toml needs no lock; one that exists is verified.
"""
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import unicodedata

from crank_lang.frontend.frontend import Fault

LOCK_FILE = "crank.lock"
LOCK_FORMAT = 1
PACKAGE = "package"
PACKAGE_KEYS = ("name", "allow-unsafe", "allow-c")
HEADER = '# crank.lock: written by "crank lock"; do not edit'
_NAME = re.compile(r"[A-Za-z_][\w-]*")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_SHOWN_NAMES = 40  # of the C library, in one line of crank lock
_UNSAFE_WORD = re.compile(r"\b(?:unsafe|extern)\b")
# --unlocked: skip the lock for this one command. There is no manifest key for it.
_unlocked = False


def set_unlocked(value):
    global _unlocked
    _unlocked = bool(value)


def unlocked():
    return _unlocked


@dataclass(frozen=True)
class Package:
    """The [package] table of the root crank.toml."""
    config: str
    name: str | None
    allow_unsafe: tuple[str, ...]
    allow_c: tuple[str, ...] = ()  # the roots whose C inputs the program accepts (c_inputs.py)


class LockError(ValueError):
    """A crank.lock that cannot be read."""


def bytes_digest(raw):
    """The digest of one file, over its bytes as they are on disk."""
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def tree_digest(files):
    """One digest for a root: over its sorted 'path<TAB>digest' lines."""
    lines = "".join(f"{path}\t{digest}\n" for path, digest in sorted(files.items()))
    return "sha256:" + hashlib.sha256(lines.encode("utf-8")).hexdigest()


def pinned_roots(roots):
    """The named roots a lock pins: all but project: and a root that is the project directory."""
    from crank_lang.frontend.modules import PROJECT_COLLECTION
    project = roots.get(PROJECT_COLLECTION)
    return {name: root for name, root in roots.items() if name != PROJECT_COLLECTION and root != project}


def pinned_owner(path, pinned, project):
    """(name, path below the root) of the innermost pinned root that holds path, or None.

    A root that holds the project directory does not pin the files of the project."""
    from crank_lang.frontend.modules import is_below
    for name, root in sorted(pinned.items(), key=lambda item: -len(item[1].parts)):
        if is_below(path, root):
            if project is not None and root in project.parents and (project == path.parent or project in path.parents): return None
            return name, path.relative_to(root).as_posix()
    return None


def _check_file_path(relative, where):
    # File keys are shared across hosts. A drive or backslash in a POSIX
    # name could redirect a Windows join. Tabs and newlines frame tree rows.
    from crank_lang.frontend.modules import SOURCE_SUFFIX
    if (not relative.lower().endswith(SOURCE_SUFFIX) or any(c in relative for c in "\\:\x00\t\r\n")
            or any(not part or part.startswith(".") for part in relative.split("/"))):
        raise LockError(f"{where}: invalid root-relative file path {relative!r}")


def root_files(root, project=None):
    """{path below root: digest} of every source file under root, hidden folders left out."""
    from crank_lang.frontend.modules import SOURCE_SUFFIX
    from stat import S_ISREG

    def scan_error(error):
        # A partial scan must never publish an apparently complete lock.
        raise LockError(f"cannot scan {root}: {error}") from None

    files = {}
    for folder, directories, names in os.walk(root, onerror=scan_error):
        folder = Path(folder)
        directories[:] = sorted(name for name in directories
                                if not name.startswith(".") and folder / name != project)
        for name in sorted(names):
            # Inventory the same suffixes on case-sensitive and case-insensitive hosts.
            if name.startswith(".") or not name.lower().endswith(SOURCE_SUFFIX): continue
            path = folder / name
            try:
                if S_ISREG(path.stat().st_mode):
                    relative = path.relative_to(root).as_posix()
                    if project is not None: _check_file_path(relative, root)
                    files[relative] = bytes_digest(path.read_bytes())
            except OSError as error: raise LockError(f"{path} cannot be read: {error}") from None
    return files


def compiler_identity():
    """What pins base: and core:, which ship with the compiler: a digest of their sources."""
    from crank_lang.frontend.modules import BUNDLED_CORE
    hasher = hashlib.sha256()
    for folder in (BUNDLED_CORE.parent / "base", BUNDLED_CORE):
        for path, digest in sorted(root_files(folder).items()):
            hasher.update(f"{folder.name}/{path}\t{digest}\n".encode("utf-8"))
    return "crank sha256:" + hasher.hexdigest()


def _quote(text):
    # TOML basic strings also require escaping DEL, which JSON leaves literal.
    return plain(json.dumps(text, ensure_ascii=False))


def relative_root(root, project):
    """Only store a hint when a relative UTF-8 path is available."""
    if root.anchor.lower() != project.anchor.lower():
        return None
    try:
        relative = Path(os.path.relpath(root, project)).as_posix()
        relative.encode("utf-8")
        return relative
    except ValueError:
        # Windows can reject distinct mounts. POSIX paths decoded with
        # surrogateescape may not be representable in a UTF-8 lock.
        return None


def lock_text(project, roots, origins=None, *, staged=None):
    """The bytes of crank.lock for these named roots: sorted by name then path, so it is byte-stable."""
    from crank_lang.frontend.c_inputs import read_inputs
    origins = origins or {}
    lines = [HEADER, f"lock = {LOCK_FORMAT}", f"compiler = {_quote(compiler_identity())}"]
    for name, root in sorted(pinned_roots(roots).items()):
        # A package preview reads the staged candidate but records the
        # destination path that will be used by the actual writer.
        source = staged.get(name, root) if staged else root
        files = root_files(source, project)
        lines += ["", "[[root]]", f"name = {_quote(name)}"]
        relative = relative_root(root, project)
        if relative is not None: lines.append(f"path = {_quote(relative)}")
        if origins.get(name): lines.append(f"origin = {_quote(origins[name])}")
        brought = read_inputs(source)
        inputs = {} if brought is None else dict(brought.digests)
        if inputs:
            from crank_lang.backends.c.c_input_objects import replaced_in
            replaced_in(source, brought)  # nobody pins an object that no build would link
        lines.append(f"tree = {_quote(tree_digest({**files, **inputs}))}")
        lines.append("files = [")
        lines += [f"  [{_quote(path)}, {_quote(digest)}]," for path, digest in sorted(files.items())]
        lines.append("]")
        if inputs:
            lines.append("c-inputs = [")
            lines += [f"  [{_quote(path)}, {_quote(digest)}]," for path, digest in sorted(inputs.items())]
            lines.append("]")
    return "\n".join(lines) + "\n"


def read_lock(path):
    """{root name: {"path", "tree", "origin", "files": {path: digest}, "inputs": {path: digest}}} of a crank.lock, or LockError."""
    return _lock_snapshot(path)[0]


def _lock_snapshot(path):
    """Return parsed roots and the exact bytes used for their validation."""
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
    except OSError as error: raise LockError(f"{path} cannot be read: {error.strerror}") from None
    except UnicodeDecodeError as error: raise LockError(f"{path}: {error}") from None
    return _validated_roots(path, text), raw


def read_lock_text(text):
    """Parse named roots from an in-memory lock."""
    return _validated_roots(LOCK_FILE, text)


def _validated_roots(path, text):
    # lock --check parses separately so it can report all stale trees
    # alongside changes on disk. Readers require internally consistent pins.
    roots = _parse_lock(path, text)[1]
    for name, root in roots.items():
        if root["tree"] is None: continue
        expected = tree_digest({**root["files"], **root["inputs"]})
        if root["tree"] != expected:
            raise LockError(f"{path}: root {name} tree differs from its file list: "
                            f"lock has {root['tree']}, file list has {expected}")
    return roots


def _parse_lock(path, text):
    """Compiler identity and named roots validated from the same lock snapshot."""
    import tomllib
    from crank_lang.frontend.c_inputs import INPUTS_FILE, _WORDS
    try: document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error: raise LockError(f"{path}: {error}") from None
    version = document.get("lock")
    if type(version) is not int or version != LOCK_FORMAT:
        raise LockError(f"{path}: lock = {LOCK_FORMAT} is the only format this compiler reads")
    if "compiler" in document and type(document["compiler"]) is not str:
        raise LockError(f"{path}: compiler must be a string")
    entries = document.get("root", [])
    if not isinstance(entries, list): raise LockError(f"{path}: root must be an array of tables")
    roots = {}
    for entry in entries:
        files = entry.get("files") if isinstance(entry, dict) else None
        if (not isinstance(entry, dict) or type(entry.get("name")) is not str or not isinstance(files, list)
                or not all(isinstance(pair, list) and len(pair) == 2 and all(type(part) is str for part in pair) for pair in files)):
            raise LockError(f"{path}: a [[root]] needs a name and files = [[path, digest], ...]")
        if entry["name"] in roots: raise LockError(f"{path}: root {entry['name']} is listed twice")
        for field in ("path", "tree", "origin"):
            if field in entry and type(entry[field]) is not str:
                raise LockError(f"{path}: root {entry['name']} {field} must be a string")
        inputs = entry.get("c-inputs", [])
        if (not isinstance(inputs, list) or not all(isinstance(pair, list) and len(pair) == 2 and all(type(part) is str for part in pair)
                                                    for pair in inputs)):
            raise LockError(f"{path}: c-inputs of root {entry['name']} must be [[path, digest], ...]")
        digests, brought = {}, {}
        for held, pairs in ((digests, files), (brought, inputs)):
            for relative, digest in pairs:
                if relative in digests or relative in brought:
                    raise LockError(f"{path}: root {entry['name']} lists {relative} twice")
                held[relative] = digest
        for relative in brought:
            if relative != INPUTS_FILE and (not relative.endswith((".o", ".a")) or re.fullmatch(_WORDS["path"], relative) is None):
                raise LockError(f"{path}: root {entry['name']} has a bad C input {ascii(relative)}")
        for relative in digests: _check_file_path(relative, f"{path}: root {entry['name']}")
        for relative, digest in (*digests.items(), *brought.items()):
            if not _DIGEST.fullmatch(digest):
                raise LockError(f"{path}: {entry['name']}:{relative} needs a lowercase SHA-256 digest, got {digest!r}")
        roots[entry["name"]] = {"path": entry.get("path"), "tree": entry.get("tree"), "origin": entry.get("origin"),
                                "files": digests, "inputs": brought}
    return document.get("compiler"), roots


def lock_place(entry, seen=None):
    """(project directory, path of crank.lock, crank.toml or None) for the build that compiles entry.

    seen is the caller's table of nearest_config."""
    from crank_lang.frontend.modules import nearest_config
    config = nearest_config(entry, seen)
    project = (config.parent if config is not None else Path(entry).absolute().parent).resolve()
    return project, project / LOCK_FILE, config


def _lock_changes(old, new, old_compiler, new_compiler):
    """Structured changes in the same order as the human-readable report."""
    changes = []

    def add(kind, message, locked=None, current=None, root=None, path=None):
        changes.append(dict(kind=kind, root=root, path=path, locked=locked, current=current, message=message))

    if old_compiler != new_compiler:
        prior = "missing from lock" if old_compiler is None else f"lock has {old_compiler}"
        add("compiler", f"compiler: {prior}, current is {new_compiler}", old_compiler, new_compiler)
    for name in sorted({*old, *new}):
        if name not in new:
            add("root_removed", f"root {name}: in the lock, not a named root any more", old[name]["tree"], root=name)
        elif name not in old:
            add("root_added", f"root {name}: not in the lock", current=new[name]["tree"], root=name)
        else:
            before, after = ({**root["files"], **root["inputs"]} for root in (old[name], new[name]))
            a, b = old[name]["path"], new[name]["path"]
            if a != b:
                add("root_path", f"root {name}: path {a} is now {b}", a, b, name)
            old_tree, new_tree = old[name]["tree"], new[name]["tree"]
            if old_tree != new_tree:
                prior = "tree missing from lock" if old_tree is None else f"lock has tree {old_tree}"
                add("tree", f"root {name}: {prior}, disk has {new_tree}", old_tree, new_tree, name)
            for path in sorted({*before, *after}):
                if path not in after: detail = "in the lock, not on disk"
                elif path not in before: detail = "on disk, not in the lock"
                elif before[path] != after[path]: detail = f"lock has {before[path]}, disk has {after[path]}"
                else: continue
                kind = "c_input" if path in old[name]["inputs"] or path in new[name]["inputs"] else "source"
                add(kind, f"{name}:{path}: {detail}", before.get(path), after.get(path), name, path)
    if not changes:
        add("layout", "the header or the layout differs")
    return changes


def plain(text, *, in_json=False):
    """The text with every control character written as an escape of TOML, or of JSON: a library chooses the names of its files."""
    if text.isascii() and text.isprintable(): return text
    # Controls, and the invisible characters that change the direction or the order of what is shown.
    def shown(letter):
        if unicodedata.category(letter) not in {"Cc", "Cf", "Zl", "Zp"}: return letter
        return json.dumps(letter)[1:-1] if in_json or letter < "\U00010000" else f"\\U{ord(letter):08x}"
    return "".join(map(shown, text))


def input_lines(old, new, roots, package, config):
    """What crank lock says of each C input that is new or changed, and the line that accepts it."""
    from crank_lang.backends.c.c_input_objects import replaced_in
    from crank_lang.frontend.c_inputs import INPUTS_FILE, acceptance, read_inputs
    lines = []
    for name in sorted(new):
        before, after = (old.get(name) or {}).get("inputs", {}), new[name]["inputs"]
        if before == after: continue
        if not after:
            lines.append(f"{name} brings no C input any more")
            continue
        inputs = read_inputs(roots[name])
        replaced = replaced_in(roots[name], inputs)
        entries = before.get(INPUTS_FILE) != after[INPUTS_FILE]
        for item in inputs.systems:
            if entries: lines.append(f"C input of {name}: {item.text()}")
        for item in inputs.files:
            if entries or before.get(item.path) != after[item.path]:
                lines.append(f"C input of {name}: {item.text()}, {after[item.path]}")
                if replaced[item.path]:
                    shown = replaced[item.path][:_SHOWN_NAMES]
                    more = len(replaced[item.path]) - len(shown)
                    lines.append(f"{name}:{item.path} replaces these names of the C library for the whole program: {', '.join(shown)}"
                                 + (f" and {more:,} more" if more else ""))
        if package is None or name not in package.allow_c:
            lines.append(f"{name} links C code into the program. After reviewing it, " + acceptance(package, name, config or "crank.toml"))
    return lines


def _changed_snapshots(old, new):
    """The same pins that prevent a rewrite also need different repair advice."""
    return [name for name in sorted(old.keys() & new.keys())
            if (old[name]["origin"] or "").startswith(("git+", "registry+")) and old[name] != new[name]]


def missing_snapshot(project, name, directory, pins):
    """Recognize the same absent cache during lock inspection and exact replay."""
    pin = pins.get(name)
    if not pin: return None
    revision = snapshot_revision(name, pin)
    if not revision or directory != project / pin["path"]: return None
    try:
        directory.lstat()
    except FileNotFoundError:
        return revision
    except OSError:
        return None
    return None


def pending_caches(pending):
    """The same ordered restore list for lock checks and add previews."""
    return [dict(name=name, kind=kind, revision=value)
            for name, (kind, value) in sorted(pending.items())]


def restore_command(name, kind, revision):
    """The location is supplied by the user, the exact revision by the lock."""
    option = "--git REPOSITORY --rev" if kind == "git" else "--registry DIRECTORY --version"
    return f"crank add {name} {option} {revision}"


def snapshot_revision(name, pin):
    """Recognize the two origin and cache path pairs written by crank add."""
    from crank_lang.frontend.package_origins import HTTPS_REPOSITORY, registry_revision

    if not pin["tree"] or not pin["files"] or pin["inputs"]: return None
    origin = pin["origin"] or ""
    if pin["path"] == f".crank-git/{name}" and origin.startswith("git+"):
        repository, _, commit = origin.removeprefix("git+").partition("#")
        if (repository == "local" or HTTPS_REPOSITORY.fullmatch(repository)) and re.fullmatch("[0-9a-f]{40}", commit):
            return "git", commit
    elif pin["path"] == f".crank-registry/{name}":
        try:
            version, _ = registry_revision(origin)
        except ValueError:
            return None
        return "registry", version
    return None


def lock_command(path, *, check=False, out=print, as_json=False, flags=None):
    """Write crank.lock, or check it without writing. JSON is only for checks."""
    from crank_lang.frontend.modules import CollectionDirectoryError, named_collections
    lock = None

    def report(status, state, diagnostics=(), changes=(), *, caches=()):
        if as_json:
            out(json.dumps(dict(schema="crank.lock.check", schema_version=1, ok=status == 0,
                                status=state, lock=str(lock) if lock else None,
                                changes=changes, diagnostics=diagnostics, pending_caches=caches)))
        else:
            for change in changes: out(plain(change["message"]))
            for message in diagnostics: out(plain(message))
        return status

    pending = {}
    pins = None

    def pending_cache(name, directory):
        # Read and validate the lock once, only when a directory is absent.
        nonlocal pins
        if directory.parent.name not in (".crank-git", ".crank-registry"): return False
        if pins is None:
            if not lock.is_file(): return False
            try: pins = read_lock(lock)
            except LockError: return False  # Keep the original collection error.
        revision = missing_snapshot(project, name, directory, pins)
        if not revision: return False
        pending[name] = revision
        return True

    if as_json and not check:
        return report(2, "error", ["crank lock: --json requires --check"])
    path = Path(path)
    entry = path / "main.crk" if path.is_dir() else path
    try:
        from crank_lang.frontend.permissions import parse_permissions, read_config, transitive_resolution
        project, lock, config = lock_place(entry)
        loaded = read_config(config) if config is not None else None
        document = loaded[1] if loaded is not None else None
        roots = named_collections(entry, flags=flags, pending_cache=pending_cache if check else None,
                                  entry_document=document)
        if document is not None and transitive_resolution(document):
            parse_permissions(entry, config, roots=roots, loaded=loaded)
        if pending:
            first = next(iter(pending))
            messages = [f"crank lock: {CollectionDirectoryError(first, roots[first])}"]
            caches = pending_caches(pending)
            for item in caches:
                messages.append(f"Restore the pinned cache with {restore_command(**item)}")
            return report(2, "error", messages, caches=caches)
        package = read_package(config, roots, loaded=loaded) if config is not None else None
        old_text = lock.read_bytes().decode("utf-8") if lock.is_file() else None
        old_compiler = old = None
        if old_text is not None:
            try: old_compiler, old = _parse_lock(lock, old_text)
            except LockError:
                if check: raise
        new_text = lock_text(project, roots, {name: root["origin"] for name, root in (old or {}).items()})
        if old_text == new_text:
            return report(0, "current", [] if as_json else [f"{lock}: up to date"])
        if check and old_text is None:
            return report(1, "missing", [f"{lock}: missing; run crank lock"])
        new_compiler, new = _parse_lock(lock, new_text)
        pinned = _changed_snapshots(old or {}, new)
        if check:
            changes = _lock_changes(old, new, old_compiler, new_compiler)
            diagnostics = input_lines(old, new, roots, package, config)
            if pinned:
                diagnostics.append(f"{lock}: stale; restore pinned sources or use crank add for {', '.join(pinned)}")
            else:
                diagnostics.append(f"{lock}: stale; run crank lock")
            return report(1, "stale", diagnostics, changes)
    except Fault as error:
        if not as_json: raise
        return report(2, "error", [f"error[{d.code}]: {d.message}" for d in error.diagnostics])
    except (OSError, ValueError) as error:
        return report(2, "error", [f"crank lock: {error}"])
    if pinned:
        out(f"{lock}: refusing to refresh changed pinned sources for {', '.join(pinned)}, use crank add")
        return 2
    # Stage on the same volume, with a private name for each writer.
    from tempfile import TemporaryDirectory
    try:
        with TemporaryDirectory(dir=lock.parent, prefix=".crank-lock-") as folder:
            temporary = Path(folder) / lock.name
            temporary.write_bytes(new_text.encode("utf-8"))
            os.replace(temporary, lock)
    except OSError as error:
        out(f"crank lock: cannot write {lock}: {error}")
        return 2
    for line in input_lines(old or {}, new, roots, package, config): out(plain(line))
    out(f"{lock}: written, {len(pinned_roots(roots))} root(s)")
    return 0


def read_package(config, roots=None, loaded=None):
    """The [package] table of config, or None without one. E800 for an unknown key or a value of the wrong type.

    roots, when given, are the named roots that allow-unsafe may list; loaded is (lines, document) already read."""
    from crank_lang.frontend.modules import PROJECT_COLLECTION
    from crank_lang.frontend.permissions import _place, read_config
    lines, document = loaded or read_config(config)
    if PACKAGE not in document: return None
    table = document[PACKAGE]

    def bad(message, hint, at=PACKAGE):
        raise Fault("E800", f"{config}: {message}", _place(config, lines, at), hint)

    if not isinstance(table, dict): bad("[package] must be a table", 'Write name = "..." and allow-unsafe = [...] below [package].')
    for key in table:
        if key not in PACKAGE_KEYS: bad(f"unknown key {key} in [package]", "The keys are " + " and ".join(PACKAGE_KEYS) + ".", key)
    name = table.get("name")
    if name is not None and (type(name) is not str or not _NAME.fullmatch(name)):
        bad("name in [package] must be an identifier", 'Write name = "my_package".', "name")
    lists = {}
    for key in ("allow-unsafe", "allow-c"):
        allowed = lists[key] = table.get(key, [])
        if not isinstance(allowed, list) or not all(type(item) is str for item in allowed):
            bad(f"{key} must be a list of root names", f'Write {key} = ["shared"].', key)
        for index, item in enumerate(allowed):
            if item in allowed[:index]: bad(f"{key} lists {item} twice", "List each root once.", key)
            if item == PROJECT_COLLECTION:
                bad(f"{key} lists {PROJECT_COLLECTION}", f"The project itself needs no entry; {key} names pinned roots.", key)
            if roots is not None and item not in roots:
                bad(f"{key} names {item}, which is not a named root",
                    "Named roots: " + (", ".join(sorted(name for name in roots if name != PROJECT_COLLECTION)) or "none") + ".", key)
    return Package(str(config), name, *(tuple(sorted(allowed)) for allowed in lists.values()))


def _pin_identity(raw):
    """Hash the validated inventory independent of root locations."""
    roots = read_lock_text(raw.decode("utf-8"))
    pins = sorted((name, sorted({**root["files"], **root["inputs"]}.items())) for name, root in roots.items())
    return hashlib.sha256(repr(pins).encode("utf-8")).hexdigest()


# Keep only immutable bytes and their derived identity, at most 1 MiB of
# lock text. Never cache paths, file metadata or mutable parsed tables.
_small_pin_identity = lru_cache(maxsize=16)(_pin_identity)


def config_identity(entry, seen=None, *, roots=None):
    """What a cached result depends on besides [permissions]: [package], the bytes of crank.lock and --unlocked.

    "" for a program with neither, so its cached results stay as they were.
    seen is the caller's table of nearest_config. roots can supply the validated
    collection directories from this observation. Always reread their C inputs."""
    project, lock, config = lock_place(entry, seen)
    package = read_package(config) if config is not None else None
    locked = ""
    if lock.is_file():
        # Always read the current bytes, including the second observation
        # of a warm hit. Never let a timestamp stand in for the lock.
        raw = lock.read_bytes()
        try: locked = _small_pin_identity(raw) if len(raw) <= 65536 else _pin_identity(raw)
        except (LockError, UnicodeDecodeError): locked = hashlib.sha256(repr(raw).encode("utf-8")).hexdigest()
    # Only a project with named roots can have C inputs, and only a program below a crank.toml may use them.
    brought = ""
    if config is not None:
        from crank_lang.frontend.c_inputs import disk_identity
        from crank_lang.frontend.modules import named_collections
        try: brought = disk_identity(roots if roots is not None else named_collections(entry, seen))
        except ValueError: pass  # E296 at the first import that names a root
    if package is None and not locked and not _unlocked and not brought: return ""
    return repr((package, locked, _unlocked)) + brought


def _digest_again(path, source):
    try: return bytes_digest(path.read_bytes())
    except OSError: return bytes_digest(source.encode("utf-8"))


def unsafe_word(source):
    """The first unsafe or extern keyword of source, or None. Words in strings and comments do not count."""
    if not _UNSAFE_WORD.search(source): return None
    from crank_lang.frontend.frontend import lex
    tokens = lex(source)
    if isinstance(tokens, tuple): tokens = tokens[0]
    return next((token for token in tokens if token.kind == "id" and token.text in ("unsafe", "extern")), None)


def check_pinned(entry, imports, roots, sources, digests=None, *, interfaces=None, c_inputs=None):
    """E802 and E805 for the files this build read from named roots, and E823 for a bad c-inputs.toml.

    Return the SHA-256 of the lock used, or None if no pins were checked.

    imports lists (importer, module spelling, file, token) in the order of discovery; sources holds
    the text that was parsed and digests the digest of the bytes it was decoded from, so a file costs
    no second read. A file without a digest (an editor buffer, a check from the cache) is read again.
    interfaces maps each sibling read for E299 to (source, import token). These bytes
    are pinned too, but the other target's bodies are not part of this build.
    c_inputs, a list, gets the accepted C inputs of these roots (c_inputs.Library) in link order."""
    from crank_lang.frontend.modules import PROJECT_COLLECTION
    from crank_lang.frontend.target_files import asked
    pinned = pinned_roots(roots)
    if not pinned: return
    project_root = roots.get(PROJECT_COLLECTION)
    reached, seen = [], set()
    for _, _, path, token in imports:
        if path in seen: continue  # the first import of a file answers for it
        seen.add(path)
        path = Path(path)
        owner = pinned_owner(path, pinned, project_root)
        if owner is not None: reached.append((path, owner, token))
    if interfaces and not _unlocked:
        for path, (_, token) in interfaces.items():
            owner = pinned_owner(path, pinned, project_root)
            if owner is not None: reached.append((path, owner, token))
    if not reached: return
    project, lock_path, config = lock_place(entry)
    asked(lock_path)
    package = read_package(config, roots) if config is not None else None
    lock_sha256 = lock = None
    if not _unlocked and (config is not None or lock_path.is_file()):
        first = reached[0][2]
        hint = "Run crank lock and review the change, or pass --unlocked for this one command."
        if not lock_path.is_file(): raise Fault("E802", f"{lock_path} is missing, and this build reads named roots", first, hint)
        try: lock, raw = _lock_snapshot(lock_path)
        except LockError as error: raise Fault("E802", str(error), first, hint) from None
        for path, (name, relative), token in reached:
            source = sources.get(str(path))
            if source is None and interfaces and path in interfaces: source = interfaces[path][0]
            if source is None: continue
            if name not in lock: raise Fault("E802", f"root {name} is not in {lock_path}; {path} is read from it", token, hint)
            wanted, found = lock[name]["files"].get(relative), (digests or {}).get(str(path)) or _digest_again(path, source)
            if wanted is None: raise Fault("E802", f"{path} is not in {lock_path}: root {name} has no entry {relative}; it has {found}", token, hint)
            if wanted != found: raise Fault("E802", f"{name}:{relative} ({path}) differs from {lock_path}: the lock has {wanted}, the file has {found}", token, hint)
        lock_sha256 = hashlib.sha256(raw).hexdigest()
    found = _check_inputs(entry, imports, pinned, project_root, reached, lock, lock_path, package, config)
    if c_inputs is not None: c_inputs.extend(found)
    if config is None: return lock_sha256
    allowed = package.allow_unsafe if package is not None else ()
    # Only selected bodies are in sources. E299 reads sibling interfaces only.
    for path, (name, _), token in reached:
        if name in allowed: continue
        word = unsafe_word(sources.get(str(path)) or "")
        if word is not None:
            raise Fault("E805", f"{path}:{word.line} uses {word.text}, and {name} is not in allow-unsafe of {config}", token,
                        f'Add "{name}" to allow-unsafe in [package] after reviewing the root, or remove the import. '
                        f"[permissions] then decides what {name} may call.")
    return lock_sha256


def _check_inputs(entry, imports, pinned, project_root, reached, lock, lock_path, package, config):
    """The accepted C inputs of the reached roots, in link order. --unlocked skips nothing here."""
    from crank_lang.frontend.c_inputs import INPUTS_FILE, InputsError, Library, acceptance, chain, link_order, read_inputs
    found, tokens = {}, {}
    for _, (name, _), token in reached: tokens.setdefault(name, token)
    for name, token in tokens.items():
        try: inputs = read_inputs(pinned[name])
        except InputsError as error: raise Fault("E823", str(error), token, f"The rules are in SPEC.md, C inputs of a library. Report it to the author of {name}.") from None
        if inputs is not None: found[name] = inputs
        elif lock is not None and lock.get(name, {}).get("inputs"):
            raise Fault("E802", f"{name}:{INPUTS_FILE} is in {lock_path}, not on disk", token, "Run crank lock and review the change.")
    if not found: return []

    owners = {}
    def owner(path):
        path = str(path)
        if path not in owners:
            held = pinned_owner(Path(path), pinned, project_root)
            owners[path] = held and held[0]
        return owners[path]

    for name, inputs in found.items():
        if package is None or name not in package.allow_c:
            where = config or lock_path.with_name("crank.toml")
            raise Fault("E805", f"{name} links C code into the program, and allow-c of {where} does not list it. Reached by "
                        f"{chain(entry, imports, owner, name)}. It brings: {'; '.join(inputs.texts())}", tokens[name],
                        f"After reviewing it, {acceptance(package, name, where)}")
        hint = "Run crank lock and review the change. --unlocked does not cover C inputs."
        if lock is None:
            if not lock_path.is_file(): raise Fault("E802", f"{lock_path} is missing, and {name} brings C inputs", tokens[name], hint)
            try: lock = _lock_snapshot(lock_path)[0]
            except LockError as error: raise Fault("E802", str(error), tokens[name], hint) from None
        wanted, disk = lock.get(name, {}).get("inputs", {}), dict(inputs.digests)
        for path in sorted({*wanted, *disk}):
            if wanted.get(path) != disk.get(path):
                raise Fault("E802", f"C input {name}:{path} differs from {lock_path}: the lock has {wanted.get(path, 'no entry')}, "
                            f"the folder has {disk.get(path, 'none')}", tokens[name], hint)
    return [Library(name, str(pinned[name]), found[name], tokens[name]) for name in link_order(found, imports, owner)]
