"""Producer-owned reuse of emitted scalar C function bodies.

Use ``CEmissionSession`` to compile and emit atomically before exposing its
mutable IR. Cached C fragments are keyed by trusted immutable function
snapshots and the complete function-name/mode environment used by emission.
"""
from dataclasses import dataclass
from immutable_ir import FunctionSnapshot


@dataclass(frozen=True, slots=True)
class _Body:
    text: str
    helpers: frozenset


class _EmissionTransaction:
    def __init__(self, previous, snapshots, previous_environment):
        self.previous = previous
        self.snapshots = snapshots
        self.previous_environment = previous_environment
        self.environment = None
        self.staged = {}
        self.body_hits = 0
        self.eligible_bodies_emitted = 0

    @staticmethod
    def _eligible(function, snapshot, disabled):
        if disabled or type(snapshot) is not FunctionSnapshot:
            return False
        from incremental_functions import _scalar
        if function.attrs.get("using") is not None:
            return False
        if not _scalar(function.attrs.get("return")):
            return False
        return all(_scalar(param.attrs.get("type"))
                   and not param.attrs.get("mutable")
                   and not param.attrs.get("readonly")
                   for param in function.attrs.get("params", ()))

    def set_environment(self, environment):
        self.environment = environment
        if self.previous_environment != environment:
            self.previous = {}

    def _key(self, function, signature, disabled):
        snapshot = self.snapshots.get(function.value)
        if not self._eligible(function, snapshot, disabled):
            return None
        return snapshot, signature

    def lookup(self, function, signature, *, disabled=False):
        key = self._key(function, signature, disabled)
        if key is None:
            return None
        entry = self.previous.get(key)
        if entry is None:
            return None
        self.staged[key] = entry
        self.body_hits += 1
        return entry

    def capture(self, function, signature, body, helpers, *, disabled=False):
        key = self._key(function, signature, disabled)
        if key is None:
            return
        self.staged[key] = _Body(body, frozenset(helpers))
        self.eligible_bodies_emitted += 1


@dataclass(frozen=True, slots=True)
class CEmissionCompilation:
    compilation: object
    source: str
    manifest: dict
    native_header: str
    native_modules: dict
    native_entry: str
    body_hits: int
    eligible_bodies_emitted: int

    @property
    def ir(self):
        return self.compilation.ir


class CEmissionSession:
    """Compile and emit through trusted snapshots before returning mutable IR."""
    def __init__(self):
        from incremental_functions import FunctionReuseSession
        self._functions = FunctionReuseSession()
        self._bodies = {}
        self._environment = None

    def clear(self):
        self._bodies.clear()
        self._environment = None
        self._functions.clear()

    def close(self):
        self.clear()
        self._functions.close()

    def compile(self, entry, *, profile="hosted"):
        from backend import CBackend
        compilation = self._functions.compile(entry)
        snapshots = {snapshot.name: snapshot for snapshot in compilation.snapshots}
        transaction = _EmissionTransaction(self._bodies, snapshots, self._environment)
        backend = CBackend(compilation.ir, profile=profile,
                           _function_emission_reuse=transaction)
        source, manifest = backend.generate()
        # Publish only after every function, prelude, module and manifest has
        # been generated successfully. Replaced entries bound memory to one
        # successful compilation.
        self._bodies = transaction.staged
        self._environment = transaction.environment
        return CEmissionCompilation(
            compilation, source, manifest, backend.native_header,
            dict(backend.native_modules), backend.native_entry,
            transaction.body_hits, transaction.eligible_bodies_emitted)
