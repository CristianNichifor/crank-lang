"""Opt-in fresh source discovery, never semantic result reuse or attestation.

Records describe resolver inputs observed at explicit validation points. They do
not certify a program, attest loaded compiler code, or form a semantic cache key.
"""
from dataclasses import asdict, dataclass
from hashlib import sha256
from io import BytesIO, TextIOWrapper
from pathlib import Path
import re

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import (_parse_module, import_cycle_message, named_collections,
                                         parse_import, resolve_import)
from crank_lang.frontend.target_files import file_target

FORMAT = "unified.resolver-observations.v1"
POLICY = "local-selective-core-fallback.v1"


def _digest(raw):
    return sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class FrontendContext:
    """No semantic overrides are currently supported by compile_path."""
    version: str = "unified.frontend-context.v1"
    options: tuple = ()


def _context(context):
    if type(context) is not FrontendContext or context != FrontendContext():
        raise ValueError("Unsupported frontend context")
    return context


@dataclass(frozen=True, slots=True)
class SourceObservation:
    ordinal: int
    path: str
    bytes_sha256: str
    text_sha256: str


@dataclass(frozen=True, slots=True)
class SearchProbe:
    path: str
    is_file: bool


@dataclass(frozen=True, slots=True)
class ImportObservation:
    importer_ordinal: int
    importer: str
    module: str
    symbols: tuple[str, ...]
    token_file: str
    start: int
    end: int
    line: int
    column: int
    probes: tuple[SearchProbe, ...]
    selected_path: str
    resolved_path: str
    selected_ordinal: int


@dataclass(frozen=True, slots=True)
class ResolutionRecord:
    entry_path: str
    resolved_entry: str
    sources: tuple[SourceObservation, ...]
    imports: tuple[ImportObservation, ...]
    context: FrontendContext
    format: str = FORMAT
    policy: str = POLICY

    def to_dict(self):
        return asdict(self)

    def revalidate(self, *, context=None):
        """Rediscover the entire graph, including previously absent candidates.

        Parse/resolution failures propagate normally; neither failures nor a
        matching record constitute a semantic verdict or a cached diagnostic.
        Discovery omits privacy/semantic checks and therefore does not promise
        the compiler's first diagnostic order for every invalid program.
        """
        if self.format != FORMAT or self.policy != POLICY:
            raise ResolutionChanged("Unsupported resolution record policy")
        current = capture_resolution(self.entry_path,
                                     context=self.context if context is None else context)
        if current != self:
            raise ResolutionChanged("Source closure or import resolution changed")
        return current


class ResolutionChanged(ValueError):
    pass


def _read_source(path):
    raw = path.read_bytes()
    # Match Path.read_text(): default encoding and universal newline decoding.
    with TextIOWrapper(BytesIO(raw)) as stream:
        text = stream.read()
    return raw, text


def _discover(entry_path, context):
    """Parse fresh private ASTs; the ordinary compiler never consumes these."""
    sources, imports, ordinals, active = [], [], {}, []
    roots = []
    def named():
        # Read once, on the first import that names a root outside base: and core:.
        if not roots:
            roots.append(named_collections(entry_path))
        return roots[0]

    def visit(requested, import_token=None):
        path = Path(requested).resolve()
        if len(active) > 128:
            raise Fault("E201", "Import nesting exceeds 128 modules", import_token)
        if path in active:
            raise Fault("E201", import_cycle_message(active, path), import_token)
        if path in ordinals:
            return ordinals[path], path
        if not path.is_file():
            raise Fault("E202", f"Module file not found: {path}", import_token)
        raw, text = _read_source(path)
        program = _parse_module(path, text)
        ordinal = len(sources)
        ordinals[path] = ordinal
        sources.append(SourceObservation(ordinal, str(path), _digest(raw),
                                         _digest(text.encode("utf-8"))))
        active.append(path)
        for node in program.children:
            if node.kind != "import":
                continue
            module_name, names, _ = parse_import(node, named)
            probes = []
            def observe(candidate, is_file):
                probes.append(SearchProbe(str(candidate.absolute()), is_file))
            target = resolve_import(path, module_name, observe=observe, named=named,
                                    target=target_name, token=node.token)
            resolved = target.resolve()
            index = len(imports)
            imports.append(None)  # Keep the occurrence before its DFS children.
            selected_ordinal, selected = visit(target, node.token)
            if selected != resolved:
                raise ResolutionChanged(f"Import path changed during discovery: {target}")
            token = node.token
            imports[index] = ImportObservation(ordinal, str(path), module_name,
names, token.file, token.start, token.end,
                token.line, token.col, tuple(probes), str(target.absolute()),
                str(resolved), selected_ordinal)
        active.pop()
        return ordinal, path

    resolved_entry = Path(entry_path).resolve()
    target_name = file_target(resolved_entry) or "native"  # as compile_path selects
    _, selected_entry = visit(entry_path)
    if selected_entry != resolved_entry:
        raise ResolutionChanged("Entry path changed during discovery")
    return ResolutionRecord(entry_path, str(resolved_entry), tuple(sources),
                            tuple(imports), context)


def capture_resolution(entry, *, context=FrontendContext()):
    """Publish only after a second complete fresh discovery matches the first.

    Every source is read as raw bytes once per discovery, decoded privately and
    parsed. Revalidation repeats all import choices, including negative probes.
    Cooperative edits at these validation points are detected; sequential reads
    are not an atomic filesystem snapshot and do not close every TOCTOU window.
    No checking/lowering result is produced, reused or skipped by this API.
    """
    context = _context(context)
    entry_path = str(Path(entry).absolute())
    before = _discover(entry_path, context)
    after = _discover(entry_path, context)
    if before != after:
        raise ResolutionChanged("Source closure or import resolution changed during discovery")
    return before
