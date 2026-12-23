"""Immutable syntax identities, never resolved semantic summaries or reuse keys.

Build from a private parsed module before loader rewriting. Token spellings are
hashed without trivia/locations; exact source and diagnostic revisions are kept
separately. No AST/checker/IR object is retained in the frozen records.
"""
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path

from crank_lang.frontend.frontend import Ty, lex
from crank_lang.integer_types import LANGUAGE_INTEGERS

FORMAT = 'unified.syntax-identities.v1'
_DECLARATIONS = frozenset({'fn', 'foreign_allocator', 'type', 'context', 'enum', 'test'})
# Types the compiler defines; any other name needs the identity of its declaration.
_BUILTIN_TYPES = LANGUAGE_INTEGERS | {
    'array', 'error', 'ref', 'buffer', 'slice', 'f32', 'f64', 'bool', 'str', 'void', 'Type', 'ByteBuilder',
    'Arena', 'NativeAllocator', 'Allocator', 'SystemAllocator', 'IO'}


# json.dumps builds an equal encoder on every call when separators are given.
# The encoder holds only this fixed configuration, never an encoded value.
_encode = json.JSONEncoder(separators=(',', ':'), ensure_ascii=True).encode


def _hash(value):
    return sha256(_encode(value).encode('utf-8')).hexdigest()


def _strings(record, *fields):
    if any(type(getattr(record, field)) is not str for field in fields):
        raise ValueError('Identity string fields require plain immutable strings')


def _digest(value):
    # str.strip leaves '' exactly when every character is a hexadecimal digit.
    if type(value) is not str or len(value) != 64 or value.strip('0123456789abcdefABCDEF'):
        raise ValueError('Identity digests require a 64-character hexadecimal string')


@dataclass(frozen=True, slots=True)
class DeclarationId:
    module_path: str
    namespace: str
    kind: str
    name: str

    def __post_init__(self):
        if (type(self.module_path) is not str or type(self.namespace) is not str
                or type(self.kind) is not str or type(self.name) is not str):
            raise ValueError('Identity string fields require plain immutable strings')


@dataclass(frozen=True, slots=True)
class DeclarationIdentity:
    declaration_id: DeclarationId
    occurrence: int
    ambiguous: bool
    signature_sha256: str
    body_sha256: str
    diagnostic_revision_sha256: str
    spelling_sha256: str
    start: int
    end: int
    line: int
    column: int

    def __post_init__(self):
        if type(self.declaration_id) is not DeclarationId or type(self.ambiguous) is not bool:
            raise ValueError('Declaration identity requires a frozen ID and boolean ambiguity')
        if (type(self.occurrence) is not int or type(self.start) is not int
                or type(self.end) is not int or type(self.line) is not int
                or type(self.column) is not int
                or self.occurrence < 0 or self.start < 0 or self.end < self.start
                or self.line < 1 or self.column < 1):
            raise ValueError('Declaration identity requires valid integer positions/occurrence')
        _digest(self.signature_sha256)
        _digest(self.body_sha256)
        _digest(self.diagnostic_revision_sha256)
        _digest(self.spelling_sha256)

    @property
    def source_location_sha256(self):
        """Revision of this declaration's spelling and diagnostic coordinates."""
        return _hash((self.declaration_id.module_path, self.start, self.end,
                      self.line, self.column, self.spelling_sha256))


@dataclass(frozen=True, slots=True)
class ModuleIdentity:
    module_path: str
    source_sha256: str
    declarations: tuple[DeclarationIdentity, ...]
    signature_sha256: str
    body_sha256: str
    format: str = FORMAT

    def __post_init__(self):
        _strings(self, 'module_path', 'format')
        if type(self.declarations) is not tuple or any(
                type(item) is not DeclarationIdentity for item in self.declarations):
            raise ValueError('Module identity requires a tuple of frozen declarations')
        for value in (self.source_sha256, self.signature_sha256, self.body_sha256):
            _digest(value)


def _body_start(tokens):
    parentheses = brackets = 0
    for index, token in enumerate(tokens):
        if token.text == '(':
            parentheses += 1
        elif token.text == ')':
            parentheses -= 1
        elif token.text == '[':
            brackets += 1
        elif token.text == ']':
            brackets -= 1
        elif token.text == '{' and parentheses == brackets == 0:
            return index
    return len(tokens)


def canonical_substitution(value, data=None, *, _depth=0):
    """Encode a supported compile-time substitution as immutable primitives."""
    if _depth > 128:
        return None
    if type(value) is int:
        return ('int', value)
    if type(value) is Ty:
        if value.name.startswith('@data_'):
            if data is None or value.name not in data.applications:
                return None
            name, arguments = data.applications[value.name]
            declaration = data.declarations.get(name)
            source_id = (declaration.attrs.get('source_declaration_id')
                         if declaration is not None else None)
            if source_id is None:
                return None
            canonical_arguments = tuple(canonical_substitution(arg, data, _depth=_depth + 1)
                                        for arg in arguments)
            if any(argument is None for argument in canonical_arguments):
                return None
            return ('data-instance', source_id, canonical_arguments)
        size = value.size
        if size is not None:
            if type(size) is int:
                size = ('int', size)
            else:
                from crank_lang.semantics.affine import Affine
                if type(size) is not Affine:
                    return None
                size = ('affine', size.constant, tuple(size.terms))
        element = canonical_substitution(value.elem, data, _depth=_depth + 1) if value.elem is not None else None
        if value.elem is not None and element is None:
            return None
        arguments = tuple(canonical_substitution(argument, data, _depth=_depth + 1)
                          for argument in value.args)
        if any(argument is None for argument in arguments):
            return None
        if value.args or value.name not in _BUILTIN_TYPES:
            declaration = data.declarations.get(value.name) if data is not None else None
            source_id = (declaration.attrs.get('source_declaration_id')
                         if declaration is not None else None)
            if source_id is None:
                return None
            return ('nominal-type', source_id, arguments)
        return ('type', value.name, element, size, arguments)
    from crank_lang.semantics.affine import Affine
    if type(value) is Affine:
        return ('affine', value.constant, tuple(value.terms))
    return None


def function_instance_id(source_declaration_id, parameters, mapping, *, data=None):
    """Build a stable structural instance ID without using specialization order."""
    if type(source_declaration_id) is not tuple or len(source_declaration_id) != 4:
        return None
    for part in source_declaration_id:
        if type(part) is not str:
            return None
    substitutions = []
    for name, comptime in parameters:
        if type(name) is not str or type(comptime) is not bool:
            return None
        if not comptime:
            continue
        if name not in mapping:
            return None
        value = canonical_substitution(mapping[name], data)
        if value is None:
            return None
        substitutions.append((name, value))
    return (source_declaration_id, tuple(substitutions))


def build_module_identity(path, source, program, *, source_sha256=None, _tokens=None):
    """Describe parsed syntax only, retaining duplicates rather than overwriting.

    This is opt-in metadata work on changed text. It deliberately does not walk
    normalized Ty values: e.g. array-length spellings must remain distinguishable.
    The loader supplies its existing lossless tokens internally. Standalone
    callers lex once here. Neither supplied tokens nor hashes attest semantics;
    existing parser/loader/checker diagnostics decide validity independently.
    """
    if source_sha256 is not None:
        _digest(source_sha256)
    if any(type(n.kind) is not str or type(n.value) is not str for n in program.children):
        raise ValueError('Syntax identity requires parsed string declaration kinds/names')
    module_path = str(Path(path).resolve())
    source_digest = source_sha256 if source_sha256 is not None else sha256(source.encode('utf-8')).hexdigest()
    if _tokens is None:
        lossless, diagnostics = lex(source)
        if diagnostics:
            raise ValueError('Syntax identity requires successfully parsed source')
    else:
        lossless = _tokens
    tokens = [t for t in lossless if t.kind not in {'space', 'comment', 'nl', 'eof'}]
    positions = [t.start for t in tokens]
    starts = []
    for node in program.children:
        index = bisect_left(positions, node.token.start)
        # Export wrappers do not replace the declaration's original AST token.
        while index:
            if tokens[index - 1].text in ('export', 'pub'):
                index -= 1
            elif [t.text for t in tokens[max(index - 4, 0):index]] == ['pub', '(', 'package', ')']:
                index -= 4  # The visibility scope belongs to this declaration's signature
            else:
                break
        starts.append(index)
    # A trait method fn can follow later declarations in the AST while its tokens
    # sit inside the trait body, so a span ends at the next start in source order.
    boundaries = sorted({*starts, len(tokens)})
    names = Counter(('test' if n.kind == 'test' else 'declaration', n.value)
                    for n in program.children if n.kind in _DECLARATIONS)
    occurrences, declarations = Counter(), []
    for index, node in enumerate(program.children):
        if node.kind not in _DECLARATIONS:
            continue
        selected = tokens[starts[index]:boundaries[bisect_right(boundaries, starts[index])]]
        if not selected:
            raise ValueError('Declaration has no source token span')
        namespace = 'test' if node.kind == 'test' else 'declaration'
        identity = DeclarationId(module_path, namespace, node.kind, node.value)
        occurrence = occurrences[identity]
        occurrences[identity] += 1
        split = _body_start(selected) if node.kind in {'fn', 'test'} else len(selected)
        # JSON writes a list exactly as it writes a tuple.
        signature = [(t.kind, t.text) for t in selected[:split]]
        body = [(t.kind, t.text) for t in selected[split:]]
        first, last = selected[0], selected[-1]
        declarations.append(DeclarationIdentity(
            identity, occurrence, names[namespace, node.value] > 1,
            _hash((FORMAT, node.kind, 'signature', signature)),
            _hash((FORMAT, node.kind, 'body', body)),
            _hash((str(path), source_digest, first.start, last.end, first.line, first.col)),
            sha256(source[first.start:last.end].encode('utf-8')).hexdigest(),
            first.start, last.end, first.line, first.col))
    declarations = tuple(declarations)
    def aggregate(part):
        return _hash((FORMAT, part, tuple((d.declaration_id.namespace, d.declaration_id.kind,
                      d.declaration_id.name, d.occurrence, getattr(d, part + '_sha256'))
                     for d in declarations)))
    return ModuleIdentity(module_path, source_digest, declarations,
                          aggregate('signature'), aggregate('body'))
