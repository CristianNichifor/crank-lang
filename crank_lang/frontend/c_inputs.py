"""c-inputs.toml: the C objects and system libraries that a named root brings (SPEC.md, "C inputs of a library").

This module reads the file and says who must accept what. lockfile.check_pinned asks it for every root that
the program reaches; native_build finds the system libraries and links.
"""
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import stat

INPUTS_FILE = "c-inputs.toml"
TARGETS = ("x86_64-linux", "aarch64-linux")
_LIMIT = 65536
_FILES_LIMIT = 256 << 20  # bytes of all files of one library: a check hashes them, a build holds each in memory
_NAME = r"[A-Za-z0-9_][A-Za-z0-9_+.-]{0,127}"
# What a hostile file could print on a terminal, or put before the linker, is a letter of these.
_LICENSE = r"\(*[A-Za-z0-9][A-Za-z0-9.+-]*\)*"
_WORDS = {"name": _NAME, "soname": _NAME, "path": r"[A-Za-z0-9_+-][A-Za-z0-9_+.-]*(/[A-Za-z0-9_+-][A-Za-z0-9_+.-]*)*",
          "version": r"[A-Za-z0-9][A-Za-z0-9_.+~:-]{0,63}", "license": rf"(?=.{{1,128}}$){_LICENSE}( (AND|OR|WITH) {_LICENSE})*"}


class InputsError(ValueError):
    """A c-inputs.toml that breaks a rule, or a file it names: E823."""


@dataclass(frozen=True)
class System:
    name: str
    soname: tuple[str, ...]
    version: str
    license: str

    def text(self):
        return f"system library {self.name}" + (f" ({', '.join(self.soname)})" if self.soname else "") + f", version {self.version}, license {self.license}"


@dataclass(frozen=True)
class File:
    path: str
    target: str
    version: str
    license: str

    def text(self): return f"{self.path} for {self.target}, version {self.version}, license {self.license}"


@dataclass(frozen=True)
class Inputs:
    """What one root brings. digests holds every file that the lock pins, c-inputs.toml among them."""
    systems: tuple[System, ...]
    files: tuple[File, ...]
    digests: tuple[tuple[str, str], ...]

    def texts(self): return [item.text() for item in (*self.systems, *self.files)]


@dataclass(frozen=True)
class Library:
    """The inputs of a root that a program reaches and accepts; token is the import that reaches it."""
    name: str
    root: str
    inputs: Inputs
    token: object


def _pieces(root, relative, limit, what):
    """The bytes of a regular file that lies in the folder, also after following links, in pieces. InputsError with
    what for more than limit bytes, for a sparse file before it is read. A pipe is refused, not waited for."""
    path = root / relative

    def size(status):
        if not stat.S_ISREG(status.st_mode): raise InputsError(f"{path} is not a regular file")
        if status.st_size > limit: raise InputsError(f"{path}: {what}")

    try:
        place = path.resolve(strict=True)
        if not place.is_relative_to(root.resolve()): raise InputsError(f"{path} leads out of {root}")
        size(place.stat())
        with open(place, "rb", opener=lambda name, flags: os.open(name, flags | getattr(os, "O_NONBLOCK", 0))) as stream:
            size(os.fstat(stream.fileno()))
            while piece := stream.read(1 << 20):
                limit -= len(piece)
                if limit < 0: raise InputsError(f"{path}: {what}")  # it grew
                yield piece
    except OSError as error: raise InputsError(f"{path} cannot be read: {error.strerror}") from None


def pinned_bytes(root, inputs, relative):
    """The bytes of a file of these inputs, which must still be the ones that were hashed."""
    from crank_lang.frontend.lockfile import bytes_digest
    data = b"".join(_pieces(Path(root), relative, _FILES_LIMIT, "too large"))
    if bytes_digest(data) != dict(inputs.digests)[relative]: raise InputsError(f"C input changed while it was used: {Path(root) / relative}")
    return data


def _entries(path, document, kind, keys, optional=()):
    rows = document.get(kind, [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise InputsError(f"{path}: write each entry below [[{kind}]]")
    for row in rows:
        for key in row:
            if key not in keys: raise InputsError(f"{path}: unknown key {ascii(key)} in [[{kind}]]; the keys are {', '.join(keys)}")
        for key in keys:
            if key not in row:
                if key in optional and row.get("name") == "c": continue
                raise InputsError(f"{path}: [[{kind}]] needs {key}")
        for key, value in row.items():
            if key == "target": good = type(value) is str and value in TARGETS
            elif key == "soname":
                good = (isinstance(value, list) and bool(value) and row.get("name") != "c"
                        and all(type(item) is str and re.fullmatch(_NAME, item) for item in value))
            else: good = type(value) is str and re.fullmatch(_WORDS[key], value) is not None
            if not good:
                raise InputsError(f"{path}: bad {key} in [[{kind}]]: {ascii(value)[:120]}"
                                  + (f"; the targets are {', '.join(TARGETS)}" if key == "target" else ""))
    return rows


def read_inputs(root):
    """The Inputs of a root, or None without c-inputs.toml. InputsError for one that breaks a rule."""
    import tomllib
    from crank_lang.frontend.lockfile import bytes_digest
    from crank_lang.frontend.target_files import asked
    root = Path(root)
    path = root / INPUTS_FILE
    asked(path)
    try: path.lstat()
    except FileNotFoundError: return None
    except OSError as error: raise InputsError(f"{path} cannot be read: {error.strerror}") from None
    raw = b"".join(_pieces(root, INPUTS_FILE, _LIMIT, f"larger than {_LIMIT} bytes"))
    try: document = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as error: raise InputsError(f"{path}: {ascii(str(error))[1:-1]}") from None
    for key in document:
        if key not in ("system", "file"): raise InputsError(f"{path}: unknown table {ascii(key)}; the tables are [[system]] and [[file]]")
    systems = tuple(System(row["name"], tuple(row.get("soname", ())), row["version"], row["license"])
                    for row in _entries(path, document, "system", ("name", "soname", "version", "license"), ("soname",)))
    files = tuple(File(row["path"], row["target"], row["version"], row["license"])
                  for row in _entries(path, document, "file", ("path", "target", "version", "license")))
    if not systems and not files: raise InputsError(f"{path} names no C input; remove the file")
    if len({item.name for item in systems}) != len(systems): raise InputsError(f"{path} names a system library twice")
    if len({item.path for item in files}) != len(files): raise InputsError(f"{path} names a file twice")
    digests, left = {INPUTS_FILE: bytes_digest(raw)}, _FILES_LIMIT
    for item in files:
        if not item.path.endswith((".o", ".a")): raise InputsError(f"{path}: {item.path} is not a .o or .a file")
        asked(root / item.path)
        whole = sha256()
        for piece in _pieces(root, item.path, left, f"the files of a library may have {_FILES_LIMIT >> 20} MiB together"):
            whole.update(piece)
            left -= len(piece)
        digests[item.path] = "sha256:" + whole.hexdigest()
    return Inputs(systems, files, tuple(sorted(digests.items())))


def allow_line(package, name):
    """The line that accepts name, beside what [package] accepts already."""
    listed = sorted({*(package.allow_c if package is not None else ()), name})
    return "allow-c = [" + ", ".join(f'"{item}"' for item in listed) + "]"


def acceptance(package, name, config):
    """What to write where, in words."""
    return f"write this line in [package] of {config}: {allow_line(package, name)}"


def chain(entry, imports, owner, library):
    """How the program reaches a library: project -> web -> tls. owner gives the library of a file, or None."""
    entry = str(entry)
    came, pending = {entry: None}, [entry]
    targets = {}
    for importer, _, target, _ in imports: targets.setdefault(str(importer), []).append(str(target))
    while pending:
        file = pending.pop(0)
        if owner(file) == library:
            names = []
            while file is not None:
                name = owner(file) or "project"
                if not names or names[-1] != name: names.append(name)
                file = came[file]
            return " -> ".join(reversed(names))
        for target in targets.get(file, ()):
            if target not in came:
                came[target] = file
                pending.append(target)
    return library


def link_order(names, imports, owner):
    """names with each library before those that it imports, also through others, and by name where that says nothing."""
    direct = {}
    for importer, _, target, _ in imports: direct.setdefault(owner(importer), set()).add(owner(target))

    def reach(name):
        found, pending = set(), [name]
        while pending:
            for item in direct.get(pending.pop(), ()):
                if item not in found:
                    found.add(item)
                    pending.append(item)
        return found
    reached = {name: reach(name) for name in names}
    left, order = sorted(names), []
    while left:
        following = next((name for name in left if not any(name in reached[other] and other not in reached[name]
                                                           for other in left if other != name)), left[0])
        left.remove(following)
        order.append(following)
    return order


def disk_identity(roots):
    """What a cached result depends on besides the lock: the C inputs as they are on disk. "" without any."""
    from crank_lang.frontend.lockfile import pinned_roots
    held = []
    for name, root in sorted(pinned_roots(roots).items()):
        try: found = read_inputs(root)
        except InputsError as error: held.append((name, str(error)))
        else:
            if found is not None: held.append((name, found.digests))
    return repr(held) if held else ""
