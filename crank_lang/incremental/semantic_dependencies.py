"""Immutable whole-program dependency identities, without semantic result reuse.

This opt-in prerequisite always resolves, checks, specializes and analyzes the
entire program. It neither caches nor returns mutable AST/checker/IR objects.
"""
import codecs
from dataclasses import asdict, dataclass
from hashlib import file_digest, sha256
from io import BytesIO, TextIOWrapper
import json
import os
from pathlib import Path
import platform
import sys
from time import time_ns

from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import _lower_owned_fresh, lower
from crank_lang.frontend.modules import ModuleLoader, PROJECT_COLLECTION, load_permissions, named_collections, resolve_import

FORMAT = "unified.semantic-dependencies.v2"
ROOT = Path(__file__).resolve().parents[2]


def _digest(value):
    return sha256(value).hexdigest()


@dataclass(frozen=True, slots=True)
class SourceIdentity:
    path: str
    bytes_sha256: str
    text_sha256: str


@dataclass(frozen=True, slots=True)
class ImportIdentity:
    importer: str
    requested_path: str
    resolved_path: str
    start: int
    end: int
    line: int
    column: int


@dataclass(frozen=True, slots=True)
class ResolutionProbe:
    path: str
    is_file: bool


@dataclass(frozen=True, slots=True)
class CompilerIdentity:
    root: str
    sources: tuple[tuple[str, str], ...]
    executable: str
    executable_sha256: str
    python_version: str
    implementation: str
    cache_tag: str
    machine: str
    byteorder: str
    python_flags: tuple[int, ...]
    recursion_limit: int
    text_encoding: str
    filesystem_encoding: str


# Set to 1 to hash the Python executable in full on every identity check,
# for certification, release verification and compiler drift tests.
STRICT_REHASH_ENV = "UNI_STRICT_REHASH"
# ((resolved path, st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns), digest)
# for the executable this interpreter last hashed in full, or None.
_EXECUTABLE_DIGEST = None
# Timestamps can be coarser than the time between two writes. A digest is only
# reused for a file whose mtime and ctime are older than this when it was hashed,
# so a later same-size rewrite cannot keep both timestamps (Git's racy check).
_SETTLED_NS = 2_000_000_000


def _file_key(path, status):
    return (path, status.st_dev, status.st_ino, status.st_size,
            status.st_mtime_ns, status.st_ctime_ns)


def _handle_key(path, stream):
    try:
        return _file_key(path, os.fstat(stream.fileno()))
    except OSError:
        return None


def _strict_rehash(verify_executable_hash):
    return bool(verify_executable_hash) or os.environ.get(STRICT_REHASH_ENV) == "1"


def _executable_sha256(executable, *, strict=False):
    """Hash the interpreter, reusing the last digest while its metadata is unchanged.

    Strict mode always hashes the whole file and neither reads nor stores the
    reusable digest.

    Rewriting, replacing, truncating, retouching or chmod-ing the file changes at
    least one key field; ctime cannot be set through utime. Any key difference,
    a stat failure, or metadata changing while the file is read forces a full
    rehash, and a key that was not observed stably is never reused.

    Every observation is an fstat of the one open handle: on Windows os.stat by
    path and os.fstat fill st_ctime differently (creation time against change
    time), so mixing the two never yields an equal key there.
    """
    global _EXECUTABLE_DIGEST
    if strict:
        with executable.open('rb') as stream:
            return file_digest(stream, 'sha256').hexdigest()
    path = str(executable)
    started = time_ns()
    with executable.open('rb') as stream:
        key = _handle_key(path, stream)
        cached = _EXECUTABLE_DIGEST
        if key is not None and cached is not None and cached[0] == key:
            return cached[1]
        _EXECUTABLE_DIGEST = None
        digest = file_digest(stream, 'sha256').hexdigest()
        after = _handle_key(path, stream)
    if (key is not None and key == after
            and max(key[4], key[5]) + _SETTLED_NS <= started):
        _EXECUTABLE_DIGEST = (key, digest)
    return digest


def _compiler_sources(source_pins=None):
    """(path below ROOT, SHA-256) of every compiler source, as they are now.

    Every validation lists and reads all sources. A bootstrapped session can
    reuse a digest only after exact comparison with its pinned bytes. The names
    and their order are those of sorted(Path.rglob("*.py")), without a Path per
    file, which cost more than reading and hashing them.
    """
    root, normcase = str(ROOT), os.path.normcase
    found, pending = [], [("crank_lang",)]
    while pending:
        folder = pending.pop()
        with os.scandir(os.path.join(root, *folder)) as entries:
            for entry in entries:
                if normcase(entry.name).endswith(".py"):
                    found.append((*folder, entry.name))
                if entry.is_dir(follow_symlinks=False):
                    pending.append((*folder, entry.name))
    found.sort(key=lambda parts: tuple(map(normcase, parts)))
    sources = []
    for parts in found:
        with open(os.path.join(root, *parts), "rb", buffering=0) as stream:
            raw = stream.read()
        name = "/".join(parts)
        pin = source_pins.get(name) if source_pins is not None else None
        sources.append((name, pin[1] if pin is not None and raw == pin[0] else _digest(raw)))
    return tuple(sources)


def _compiler_identity(*, verify_executable_hash=False, source_pins=None):
    # Deliberately over-invalidates: adding/changing any compiler Python source is a
    # change, including the loader, generic/lifetime passes and this manifest code.
    executable = Path(sys.executable).resolve(strict=True)
    executable_sha256 = _executable_sha256(
        executable, strict=_strict_rehash(verify_executable_hash))
    with TextIOWrapper(BytesIO()) as stream:
        text_encoding = stream.encoding
    return CompilerIdentity(str(ROOT), _compiler_sources(source_pins), str(executable), executable_sha256, sys.version,
                            sys.implementation.name, sys.implementation.cache_tag,
                            platform.machine(), sys.byteorder, tuple(sys.flags),
                            sys.getrecursionlimit(), text_encoding, sys.getfilesystemencoding())


@dataclass(frozen=True, slots=True)
class DependencyManifest:
    entry_path: str
    resolved_entry: str
    sources: tuple[SourceIdentity, ...]
    imports: tuple[ImportIdentity, ...]
    resolution_probes: tuple[ResolutionProbe, ...]
    compiler: CompilerIdentity
    format: str = FORMAT
    # Named collection roots the program consulted, as (name, resolved
    # directory) in name order. Transitive entries consult even unused roots.
    collections: tuple[tuple[str, str], ...] = ()
    # Entry permissions, resolution mode and lock settings. Empty with defaults.
    permissions: str = ""

    def to_dict(self):
        """Return a detached serialization, never a shared mutable snapshot."""
        return asdict(self)

    @property
    def key(self):
        """Digest of the manifest, with modules under a named root keyed by
        (collection, path within it) so that relocating the root keeps the key.

        The implicit project root stays absolute: the entry path already is.
        A manifest that consulted no collection table hashes as it always did.
        """
        data = self.to_dict()
        if not self.permissions: del data["permissions"]
        roots = _named_roots(self.collections)
        if roots:
            # Shared providers can appear in many import edges and probes.
            # Locate each distinct spelling once for this collection table.
            placed = {}
            def place(path):
                if path not in placed:
                    located = _locate(path, roots)
                    placed[path] = path if located is None else f"{located[0]}:{located[1]}"
                return placed[path]
            for source in data["sources"]:
                source["path"] = place(source["path"])
            for edge in data["imports"]:
                for field in ("importer", "requested_path", "resolved_path"):
                    edge[field] = place(edge[field])
            for probe in data["resolution_probes"]:
                probe["path"] = place(probe["path"])
            data["collections"] = [[name, root if name == PROJECT_COLLECTION else ""]
                                   for name, root in self.collections]
        return _digest(json.dumps(data, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8"))

    def located_sources(self):
        """(path, collection, path within the collection) of each source under a named root."""
        roots = _named_roots(self.collections)
        found = []
        for source in self.sources:
            located = _locate(source.path, roots) if roots else None
            if located is not None:
                found.append((source.path, *located))
        return tuple(found)

    def revalidate(self, *, parse_cache=None, verify_executable_hash=False):
        """Resolve and run all checks again, including failed/new imports."""
        current = capture_manifest(self.entry_path, parse_cache=parse_cache,
                                   verify_executable_hash=verify_executable_hash)
        if current != self:
            raise DependencyChanged("Program or compiler dependencies changed")
        return current


def _named_roots(collections):
    """(root, name) of the named collections, longest root first; project: is not relocatable."""
    return tuple(sorted(((root, name) for name, root in collections if name != PROJECT_COLLECTION),
                        key=lambda item: (-len(item[0]), item[1])))


def _locate(path, roots):
    for root, name in roots:
        if path.startswith(root) and path[len(root):len(root) + 1] == os.sep:
            return name, path[len(root) + 1:]
    return None


class DependencyChanged(ValueError):
    pass


class _RecordingLoader(ModuleLoader):
    def __init__(self, parse_cache=None, *, stable_identities=False,
                 _certify_source_node=None, _certify_source_call=None):
        super().__init__(parse_cache=parse_cache, stable_identities=stable_identities,
                         _certify_source_node=_certify_source_node,
                         _certify_source_call=_certify_source_call)
        self.import_edges = []
        self.resolution_probes = []
        self._owned_discovery_started = False
        self._owned_program = None
        self._owned_checked = False
        self._owned_attempted = False
        self._unexposed_generic_data = False
        # path: (raw bytes, text, SourceIdentity) of one manifest, until the next takes it.
        self._source_observations = {}

    def discover(self, path):
        if self._owned_discovery_started or self._owned_attempted:
            raise RuntimeError("Recording loader discovery is one-shot")
        self._owned_discovery_started = True
        try:
            program = super().discover(path)
        except BaseException:
            self._owned_attempted = True
            raise
        self._owned_program = program
        return program

    def check(self, program):
        if self._owned_attempted:
            raise RuntimeError("Recording loader owned lowering is one-shot")
        if program is self._owned_program:
            self._owned_checked = True
        checker, diagnostics = super().check(program)
        return checker, diagnostics

    def _check_and_lower_owned_fresh(self, *, stable_bindings=False,
                                     _function_reuse=None):
        """Check and consume only this loader's single discovered program."""
        if self._owned_attempted:
            raise RuntimeError("Recording loader owned lowering is one-shot")
        self._owned_attempted = True
        program = self._owned_program
        try:
            if program is None:
                raise RuntimeError("Recording loader has no discovered program")
            if self._owned_checked:
                raise RuntimeError("Recording loader program was already checked")
            self._owned_checked = True
            reuse_source = (_function_reuse is not None
                            and _function_reuse.admit_source_program(
                                program, self._closed_source_bodies, self._scalar_call_bodies,
                                self.sources.values()))
            checker, diagnostics = super().check(
                program, _source_body_reuse=_function_reuse if reuse_source else None,
                _owned_generic_data=self._unexposed_generic_data)
            if diagnostics:
                diagnostic = diagnostics[0]
                raise Fault(diagnostic.code, diagnostic.message,
                            diagnostic.token, diagnostic.hint, notes=diagnostic.notes)
            return _lower_owned_fresh(checker, stable_bindings=stable_bindings,
                                      _function_reuse=_function_reuse)
        finally:
            self._owned_program = None

    def resolve_import(self, importer, module_name, token=None):
        def observe(path, is_file):
            self.resolution_probes.append(ResolutionProbe(str(path.absolute()), is_file))
        return resolve_import(importer, module_name, observe=observe, named=self.named_collections,
                              target=self.target, token=token)

    def visit(self, path, entry=False, import_token=None):
        if import_token is not None:
            self.import_edges.append(ImportIdentity(
                import_token.file, str(Path(path).absolute()), str(self.real(path)),
                import_token.start, import_token.end, import_token.line, import_token.col))
        return super().visit(path, entry=entry, import_token=import_token)


def _plain_utf8_reader():
    """Whether default text reading (Path.read_text, TextIOWrapper) is strict UTF-8 now."""
    with TextIOWrapper(BytesIO()) as stream:
        encoding, errors = stream.encoding, stream.errors
    try:
        return errors == "strict" and codecs.lookup(encoding).name == "utf-8"
    except LookupError:
        return False


def _source_identity(path, raw, source, plain):
    """SourceIdentity of raw whose default text reading is source, else None.

    Strict UTF-8 decoding is the inverse of encoding, and universal newlines
    change nothing without a carriage return. So when plain (see
    _plain_utf8_reader) holds and raw has no CR, the text read from raw equals
    source exactly when source encodes to raw, and then the text digest is the
    digest of raw: one hash and no decode. Every other case decodes as before.
    """
    if plain and b"\r" not in raw:
        try:
            same = source.encode("utf-8") == raw
        except UnicodeEncodeError:
            same = False
        if same:
            digest = _digest(raw)
            return SourceIdentity(path, digest, digest)
    # Match Path.read_text's default encoding and universal-newline handling.
    with TextIOWrapper(BytesIO(raw)) as stream:
        if stream.read() != source:
            return None
    return SourceIdentity(path, _digest(raw), _digest(source.encode("utf-8")))


def _import_paths(edges):
    # Keep every distinct expectation, even conflicting resolutions for one
    # spelling. Only identical observations within this check can share work.
    return dict.fromkeys((edge.requested_path, edge.resolved_path) for edge in edges)


def _probed_sources(probes):
    """Reuse Path construction for positive probes within one observation.

    Resolution and byte reads still happen separately. Never substitute a
    probe for another spelling or carry it over to the next verification.
    """
    sources = {}
    for probe in dict.fromkeys(probes):
        candidate = Path(probe.path)
        if candidate.is_file() != probe.is_file:
            raise DependencyChanged(f"Import search changed during checking: {probe.path}")
        if probe.is_file:
            sources[probe.path] = candidate
    return sources


def manifest_still_holds(manifest, resolved_entry):
    """True when fresh discovery would observe exactly this manifest.

    Recheck the recorded import probes, including negative file tests, and
    resolve the current entry policy and collection graph afresh. Every
    source is re-read and re-hashed. No timestamp is trusted.
    """
    try:
        if (manifest.resolved_entry != resolved_entry
                or str(Path(manifest.entry_path).resolve()) != resolved_entry):
            return False
        probes = _probed_sources(manifest.resolution_probes)
        if _permissions_identity(resolved_entry, invocation=manifest.entry_path,
                                 collections=manifest.collections) != manifest.permissions:
            return False
        for requested, resolved in _import_paths(manifest.imports):
            if str((probes.get(requested) or Path(requested)).resolve()) != resolved:
                return False
        plain = _plain_utf8_reader()
        for source in manifest.sources:
            raw = (probes.get(source.path) or Path(source.path)).read_bytes()
            if _digest(raw) != source.bytes_sha256:
                return False
            if plain and b"\r" not in raw:
                # The text now read from raw encodes back to raw (or raw is not
                # UTF-8 and no text digest equals its digest): see _source_identity.
                if source.text_sha256 != source.bytes_sha256:
                    return False
                continue
            with TextIOWrapper(BytesIO(raw)) as stream:
                if _digest(stream.read().encode("utf-8")) != source.text_sha256:
                    return False
    except (OSError, ValueError, Fault):
        return False
    return True


def _permissions_identity(entry, loader=None, *, invocation=None, collections=()):
    """Check roots, permissions, package and pins against one observation of the graph."""
    from crank_lang.frontend.lockfile import config_identity
    from crank_lang.support.compiler_profile import phase
    from crank_lang.frontend.modules import ConfigError
    folders = {}
    roots = None
    if loader is None:
        # The callback runs even without a permissions table or named imports.
        # Share its validated union only within this observation. A warm hit
        # walks the graph independently before and after the snapshot copy.
        def resolve(document):
            nonlocal roots
            with phase("semantic session collection graph"):
                roots = named_collections(entry, folders, entry_document=document)
            return roots

        table = load_permissions(entry, seen=folders, resolve_transitive=resolve)
        if collections:
            def check(observed):
                if tuple((name, str(root)) for name, root in observed.items()) != collections:
                    raise DependencyChanged("Collection roots changed during checking")

            if roots is not None: check(roots)
            # An invocation through a link may have a different nearest config.
            if roots is None or invocation != entry: check(named_collections(invocation))
    else:
        table = loader.permissions
        if loader.transitive: roots = loader.named_collections()
    try:
        with phase("semantic session policy pins"):
            extra = config_identity(entry, folders, roots=roots)
    except ConfigError as error: raise ValueError(str(error)) from None
    return ("transitive:" if roots is not None else "") + ("" if table is None else table.identity) + extra


def capture_manifest(entry, *, parse_cache=None, verify_executable_hash=False):
    """Capture a fully checked closure. Failure publishes no semantic result.

    Source hashes include raw bytes and the exact decoded text checked by the
    loader. Paths/order/spans are identities, so moving a tree is a change.
    There are currently no frontend option overrides in compile_path; target,
    profile and emission choices belong to a future separate artifact key.
    """
    entry_path = str(Path(entry).absolute())
    resolved_entry = str(Path(entry_path).resolve())
    compiler = _compiler_identity(verify_executable_hash=verify_executable_hash)
    loader = _RecordingLoader(parse_cache=parse_cache)
    _, checker, diagnostics, _ = loader.load(entry_path)
    if diagnostics:
        diagnostic = diagnostics[0]
        raise Fault(diagnostic.code, diagnostic.message, diagnostic.token, diagnostic.hint, notes=diagnostic.notes)
    lower(checker)  # Includes concrete generic recheck and every lifetime pass.
    return _manifest_for_loader(loader, entry_path, resolved_entry, compiler,
                                _verify_executable_hash=verify_executable_hash)


def _manifest_for_loader(loader, entry_path, resolved_entry, compiler, *,
                         _check_compiler=True, _verify_executable_hash=False):
    """Validate loader observations; an outer transaction may own compiler checks."""
    # A session keeps lowered programs, and its native build links nothing but them.
    if loader.c_inputs: raise ValueError(f"{loader.c_inputs[0].name} brings C inputs, which a compiler session does not link: use crank build")
    probes = _probed_sources(loader.resolution_probes)
    identities = []
    plain = _plain_utf8_reader()
    # The files for other targets are read too: the interface of one must equal the others' (E299).
    others = {str(path): text for files in loader.target_files.values() for path, text in files.items()}
    for path, source in {**loader.sources, **others}.items():
        raw = (probes.get(path) or Path(path)).read_bytes()
        # A session takes a manifest before and after checking. The file is read
        # each time; equal bytes and text have the identity already computed.
        held = loader._source_observations.pop(path, None)
        if held is not None and held[0] == raw and held[1] == source:
            identities.append(held[2])
            continue
        identity = _source_identity(path, raw, source, plain)
        if identity is None:
            raise DependencyChanged(f"Source changed during checking: {path}")
        loader._source_observations[path] = (raw, source, identity)
        identities.append(identity)
    if str(Path(entry_path).resolve()) != resolved_entry:
        raise DependencyChanged("Entry path changed during checking")
    # A module that many others import is one path to resolve.
    for requested, resolved in _import_paths(loader.import_edges):
        if str((probes.get(requested) or Path(requested)).resolve()) != resolved:
            raise DependencyChanged(f"Import path changed during checking: {requested}")
    if (_check_compiler and
            _compiler_identity(verify_executable_hash=_verify_executable_hash) != compiler):
        raise DependencyChanged("Compiler implementation changed during checking")
    collections = loader.collection_table()
    permissions = _permissions_identity(resolved_entry, loader)
    if _permissions_identity(resolved_entry, invocation=entry_path, collections=collections) != permissions:
        raise DependencyChanged("The permissions table changed during checking")
    return DependencyManifest(entry_path, resolved_entry, tuple(identities),
                              tuple(loader.import_edges), tuple(loader.resolution_probes), compiler,
                              collections=collections, permissions=permissions)
