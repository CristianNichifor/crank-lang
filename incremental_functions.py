"""Opt-in, producer-owned reuse of lowered scalar leaf functions.

This slice skips lowering of eligible bodies, not source checking or whole-program
analyses. Immutable final snapshots are shared only after those analyses succeed.
No disk cache or installation of caller-supplied snapshots is supported.
"""
from dataclasses import dataclass
from pathlib import Path

from frontend import Node, Ty, NUMBERS, native_only_feature_token
from immutable_ir import (FunctionSnapshot, _Builder, freeze_functions,
                          thaw_function)


_SCALARS = frozenset(NUMBERS | {'bool', 'void'})
_LEAF_KINDS = frozenset({'fn', 'param', 'parameter', 'bind', 'name', 'literal',
                         'binary', 'prefix', 'cast', 'return', 'if', 'while',
                         'assign', 'break', 'continue', 'expr'})


def _scalar(ty):
    return (type(ty) is Ty and ty.name in _SCALARS and ty.elem is None
            and ty.size is None and not ty.args)


def _key(function):
    attrs = function.attrs
    identity = attrs.get('function_instance_id')
    revisions = tuple(attrs.get(name) for name in (
        'source_signature_sha256', 'source_body_sha256', 'source_location_sha256'))
    if (type(identity) is not tuple or len(identity) != 2 or identity[1]
            or any(type(value) is not str or len(value) != 64 for value in revisions)
            or attrs.get('using') is not None or attrs.get('constraints')
            or attrs.get('foreign') or not _scalar(attrs.get('return'))):
        return None
    for parameter in attrs.get('params', ()):
        if (parameter.attrs.get('comptime') or parameter.attrs.get('mutable')
                or parameter.attrs.get('readonly')
                or not _scalar(parameter.attrs.get('type'))):
            return None
    # Mangled spelling/privacy module identity still depend on loader order.
    # Their changes conservatively miss even when the structural ID is stable.
    return (identity, function.value, attrs.get('module_id'), *revisions)


def _pure_leaf(function):
    """Classify once when capturing; an unchanged source key reuses the result."""
    pending = [function]
    while pending:
        node = pending.pop()
        if (type(node) is not Node or node.kind not in _LEAF_KINDS
                or node.attrs.get('borrow_alias') or node.attrs.get('alias_mutable')):
            return False
        for field in ('resolved', 'type'):
            if node.attrs.get(field) is not None and not _scalar(node.attrs[field]):
                return False
        pending.extend(node.children)
        for field in ('body', 'else', 'params'):
            pending.extend(node.attrs.get(field, ()))
        if node.attrs.get('fields'):
            return False
    return True


def _capture_lowered_body(function):
    # This is explicitly BEFORE concrete checking and lifetime analyses. It is
    # private cache data, never presented as a checked FunctionSnapshot result.
    builder = _Builder()
    root = builder.encode(function)
    bindings = builder.encode({})
    context = builder.encode({})
    return FunctionSnapshot(function.value, root, bindings, context, tuple(builder.graph))


@dataclass(frozen=True, slots=True)
class _Entry:
    key: tuple
    body: FunctionSnapshot
    final: FunctionSnapshot
    dependencies: object


class _Transaction:
    def __init__(self, previous, disabled=False):
        self.previous = previous
        self.disabled = disabled
        self.bodies = {}
        self.reused = set()

    def lookup(self, function):
        key = None if self.disabled else _key(function)
        if key is None:
            return None
        previous = self.previous.get(key[0])
        if previous is None or previous.key != key:
            return None
        self.bodies[key[0]] = (key, previous.body)
        self.reused.add(key[0])
        return thaw_function(previous.body)

    def capture(self, function):
        key = None if self.disabled else _key(function)
        if key is not None and _pure_leaf(function):
            self.bodies[key[0]] = (key, _capture_lowered_body(function))


@dataclass(frozen=True, slots=True)
class FunctionCompilation:
    # The compatibility IR belongs to this caller; cached snapshots never retain
    # it. Backends may use it normally without mutating shared cache state.
    ir: object
    snapshots: tuple
    lowered_body_hits: int
    snapshot_hits: int

    def snapshot(self, name):
        return next(snapshot for snapshot in self.snapshots if snapshot.name == name)


class FunctionReuseSession:
    """Experimental strict-bootstrap client, retaining one successful program.

    All source checking, concrete checking and cross-function lifetime/effect
    analyses run on every request. Only eligible leaf-body lowering and final
    snapshot construction can be skipped. No speedup is implied.
    """
    def __init__(self):
        from semantic_session import SemanticSession
        self._guard = SemanticSession(max_entries=1)
        self._entries = {}

    def clear(self):
        self._entries.clear()
        self._guard.clear()

    def close(self):
        self.clear()
        self._guard.close()

    def _validate(self):
        from semantic_session import CompilerDrift
        try:
            self._guard._validate()
        except CompilerDrift:
            self.close()
            raise

    def compile(self, entry):
        from semantic_session import CompilerDrift
        from ir import lower
        from checked_dependencies import checked_function_dependencies
        self._validate()
        dep = self._guard._runtime.dependencies
        invocation = str(Path(entry).absolute())
        resolved = str(Path(invocation).resolve())
        loader = dep._RecordingLoader(stable_identities=True)
        try:
            program = loader.discover(invocation)
            before = dep._manifest_for_loader(loader, invocation, resolved,
                                              self._guard._runtime.identity)
            checker, diagnostics = loader.check(program)
            if diagnostics:
                d = diagnostics[0]
                raise dep.Fault(d.code, d.message, d.token, d.hint)
            transaction = _Transaction(self._entries,
                                       native_only_feature_token(program) is not None)
            ir = lower(checker, stable_bindings=True, _function_reuse=transaction)
            dependencies = checked_function_dependencies(ir)
            reusable = {}
            for name, function in ir.functions.items():
                key = _key(function)
                previous = self._entries.get(key[0]) if key is not None else None
                if (previous is not None and key[0] in transaction.reused
                        and previous.key == key and previous.dependencies == dependencies[name]
                        and not dependencies[name].whole_program_fallback):
                    reusable[name] = previous.final
            missing = tuple(name for name in ir.functions if name not in reusable)
            fresh = {snapshot.name: snapshot for snapshot in freeze_functions(ir, missing)}
            snapshots = tuple(reusable.get(name) or fresh[name] for name in ir.functions)
            replacement = {}
            for snapshot in snapshots:
                key = _key(ir.functions[snapshot.name])
                if (key is not None and key[0] in transaction.bodies
                        and not dependencies[snapshot.name].whole_program_fallback):
                    body_key, body = transaction.bodies[key[0]]
                    replacement[key[0]] = _Entry(body_key, body, snapshot,
                                                  dependencies[snapshot.name])
            after = dep._manifest_for_loader(loader, invocation, resolved,
                                             self._guard._runtime.identity)
            if after != before:
                raise dep.DependencyChanged('Dependencies changed during function reuse')
            self._validate()
            result = FunctionCompilation(ir, snapshots, len(transaction.reused), len(reusable))
            self._entries = replacement
            return result
        except CompilerDrift:
            self.close()
            raise
        except BaseException:
            self._validate()
            raise
