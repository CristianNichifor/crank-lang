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
import hashlib
import json
import os
from pathlib import Path
import re

from crank_lang.frontend.frontend import Fault

LOCK_FILE = "crank.lock"
LOCK_FORMAT = 1
PACKAGE = "package"
PACKAGE_KEYS = ("name", "allow-unsafe")
HEADER = '# crank.lock: written by "crank lock"; do not edit'
_NAME = re.compile(r"[A-Za-z_][\w-]*")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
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
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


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


def lock_text(project, roots, origins=None):
    """The bytes of crank.lock for these named roots: sorted by name then path, so it is byte-stable."""
    origins = origins or {}
    lines = [HEADER, f"lock = {LOCK_FORMAT}", f"compiler = {_quote(compiler_identity())}"]
    for name, root in sorted(pinned_roots(roots).items()):
        files = root_files(root, project)
        lines += ["", "[[root]]", f"name = {_quote(name)}"]
        relative = relative_root(root, project)
        if relative is not None: lines.append(f"path = {_quote(relative)}")
        if origins.get(name): lines.append(f"origin = {_quote(origins[name])}")
        lines.append(f"tree = {_quote(tree_digest(files))}")
        lines.append("files = [")
        lines += [f"  [{_quote(path)}, {_quote(digest)}]," for path, digest in sorted(files.items())]
        lines.append("]")
    return "\n".join(lines) + "\n"


def read_lock(path):
    """{root name: {"path", "tree", "origin", "files": {path: digest}}} of a crank.lock, or LockError."""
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
        expected = tree_digest(root["files"])
        if root["tree"] != expected:
            raise LockError(f"{path}: root {name} tree differs from its file list: "
                            f"lock has {root['tree']}, file list has {expected}")
    return roots


def _parse_lock(path, text):
    """Compiler identity and named roots validated from the same lock snapshot."""
    import tomllib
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
        digests = {}
        for relative, digest in files:
            if relative in digests:
                raise LockError(f"{path}: root {entry['name']} lists {relative} twice")
            digests[relative] = digest
        for relative, digest in digests.items():
            _check_file_path(relative, f"{path}: root {entry['name']}")
            if not _DIGEST.fullmatch(digest):
                raise LockError(f"{path}: {entry['name']}:{relative} needs a lowercase SHA-256 digest, got {digest!r}")
        roots[entry["name"]] = {"path": entry.get("path"), "tree": entry.get("tree"), "origin": entry.get("origin"),
                                "files": digests}
    return document.get("compiler"), roots


def lock_place(entry, seen=None):
    """(project directory, path of crank.lock, crank.toml or None) for the build that compiles entry.

    seen is the caller's table of nearest_config."""
    from crank_lang.frontend.modules import nearest_config
    config = nearest_config(entry, seen)
    project = (config.parent if config is not None else Path(entry).absolute().parent).resolve()
    return project, project / LOCK_FILE, config


def lock_differences(old, new, old_compiler=None, new_compiler=None):
    """One line per difference between two parsed locks."""
    lines = []
    if old_compiler != new_compiler:
        prior = "missing from lock" if old_compiler is None else f"lock has {old_compiler}"
        lines.append(f"compiler: {prior}, current is {new_compiler}")
    for name in sorted({*old, *new}):
        if name not in new: lines.append(f"root {name}: in the lock, not a named root any more")
        elif name not in old: lines.append(f"root {name}: not in the lock")
        else:
            before, after = old[name]["files"], new[name]["files"]
            if old[name]["path"] != new[name]["path"]: lines.append(f"root {name}: path {old[name]['path']} is now {new[name]['path']}")
            old_tree, new_tree = old[name]["tree"], new[name]["tree"]
            if old_tree != new_tree:
                prior = "tree missing from lock" if old_tree is None else f"lock has tree {old_tree}"
                lines.append(f"root {name}: {prior}, disk has {new_tree}")
            for path in sorted({*before, *after}):
                if path not in after: lines.append(f"{name}:{path}: in the lock, not on disk")
                elif path not in before: lines.append(f"{name}:{path}: on disk, not in the lock")
                elif before[path] != after[path]: lines.append(f"{name}:{path}: lock has {before[path]}, disk has {after[path]}")
    return lines


def lock_command(path, *, check=False, out=print):
    """crank lock [--check]: write crank.lock, or exit 1 when writing would change it. Returns the exit status."""
    from crank_lang.frontend.modules import ConfigError, named_collections
    path = Path(path)
    entry = path / "main.crk" if path.is_dir() else path
    try:
        project, lock, config = lock_place(entry)
        roots = named_collections(entry)
        if config is not None: read_package(config, roots)
        old_text = lock.read_bytes().decode("utf-8") if lock.is_file() else None
        old_compiler = old = None
        if old_text is not None:
            try: old_compiler, old = _parse_lock(lock, old_text)
            except LockError:
                if check: raise
        new_text = lock_text(project, roots, {name: root["origin"] for name, root in (old or {}).items()})
    except Fault: raise
    except (ConfigError, LockError, OSError, UnicodeDecodeError, ValueError) as error:
        out(f"crank lock: {error}")
        return 2
    if old_text == new_text:
        out(f"{lock}: up to date")
        return 0
    if check:
        if old_text is None: out(f"{lock}: missing; run crank lock")
        else:
            new_compiler, new = _parse_lock(lock, new_text)
            differences = lock_differences(old, new, old_compiler, new_compiler) or ["the header or the layout differs"]
            for line in differences: out(line)
            out(f"{lock}: stale; run crank lock")
        return 1
    for name, pin in (old or {}).items():
        if (pin["origin"] or "").startswith(("git+", "registry+")) and name in roots and read_lock_text(new_text).get(name) != pin:
            out(f"{lock}: refusing to refresh changed pinned sources for {name}, use crank add")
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
    allowed = table.get("allow-unsafe", [])
    if not isinstance(allowed, list) or not all(type(item) is str for item in allowed):
        bad("allow-unsafe must be a list of root names", 'Write allow-unsafe = ["shared"].', "allow-unsafe")
    for index, item in enumerate(allowed):
        if item in allowed[:index]: bad(f"allow-unsafe lists {item} twice", "List each root once.", "allow-unsafe")
        if item == PROJECT_COLLECTION:
            bad(f"allow-unsafe lists {PROJECT_COLLECTION}", "The project itself needs no entry; allow-unsafe names pinned roots.", "allow-unsafe")
        if roots is not None and item not in roots:
            bad(f"allow-unsafe names {item}, which is not a named root",
                "Named roots: " + (", ".join(sorted(name for name in roots if name != PROJECT_COLLECTION)) or "none") + ".", "allow-unsafe")
    return Package(str(config), name, tuple(sorted(allowed)))


def config_identity(entry, seen=None):
    """What a cached result depends on besides [permissions]: [package], the bytes of crank.lock and --unlocked.

    "" for a program with neither, so its cached results stay as they were.
    seen is the caller's table of nearest_config."""
    project, lock, config = lock_place(entry, seen)
    package = read_package(config) if config is not None else None
    locked = ""
    if lock.is_file():
        # The root names and file digests, not the paths: a root moved with the same content is the same program.
        try: locked = repr(sorted((name, sorted(root["files"].items())) for name, root in read_lock(lock).items()))
        except LockError: locked = repr(lock.read_bytes())
        locked = hashlib.sha256(locked.encode("utf-8")).hexdigest()
    if package is None and not locked and not _unlocked: return ""
    return repr((package, locked, _unlocked))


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


def check_pinned(entry, imports, roots, sources, digests=None, *, interfaces=None):
    """E802 and E805 for the files this build read from named roots.

    Return the SHA-256 of the lock used, or None if no pins were checked.

    imports lists (importer, module spelling, file, token) in the order of discovery; sources holds
    the text that was parsed and digests the digest of the bytes it was decoded from, so a file costs
    no second read. A file without a digest (an editor buffer, a check from the cache) is read again.
    interfaces maps each sibling read for E299 to (source, import token). These bytes
    are pinned too, but the other target's bodies are not part of this build."""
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
    lock_sha256 = None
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
