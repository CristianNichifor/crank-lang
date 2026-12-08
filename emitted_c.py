"""Producer-owned reuse of emitted scalar C function bodies.

Use ``CEmissionSession`` to compile and emit atomically before exposing its
mutable IR. Cached C fragments are keyed by trusted immutable function
generations and the complete function-name/mode environment used by emission.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from immutable_ir import _CheckedGeneration


@dataclass(frozen=True, slots=True)
class _Body:
    text: str
    helpers: frozenset


class _EmissionTransaction:
    def __init__(self, previous, generations, previous_environment):
        self.previous = previous
        self.generations = generations
        self.previous_environment = previous_environment
        self.environment = None
        self.staged = {}
        self.body_hits = 0
        self.eligible_bodies_emitted = 0

    @staticmethod
    def _eligible(function, generation, disabled):
        if disabled or type(generation) is not _CheckedGeneration:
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
        generation = self.generations.get(function.value)
        if not self._eligible(function, generation, disabled):
            return None
        return generation, signature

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


@dataclass(frozen=True, slots=True)
class CEmissionBuild:
    artifacts: tuple
    manifest: dict
    body_hits: int
    eligible_bodies_emitted: int
    native_objects_reused: int


class CEmissionSession:
    """Compile and emit through checked generations before returning mutable IR."""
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

    @contextmanager
    def _guard_runtime(self):
        from semantic_session import CompilerDrift
        try:
            yield
        except CompilerDrift:
            self.close()
            raise

    def _emit(self, entry, *, profile):
        from backend import CBackend
        with self._guard_runtime():
            compilation, replacement = self._functions._stage(entry, for_emission=True)
        generations = {entry.final.name: entry.final for entry in replacement.values()}
        transaction = _EmissionTransaction(self._bodies, generations, self._environment)
        backend = CBackend(compilation.ir, profile=profile,
                           _function_emission_reuse=transaction)
        source, manifest = backend.generate()
        result = CEmissionCompilation(
            compilation, source, manifest, backend.native_header,
            dict(backend.native_modules), backend.native_entry,
            transaction.body_hits, transaction.eligible_bodies_emitted)
        return result, backend, transaction, replacement

    def _commit_emission(self, transaction, replacement):
        # Publish only after every function, prelude, module and manifest has
        # been generated successfully. Build callers delay this commit until
        # native linking and source/runtime freshness checks also succeed.
        self._functions._entries = replacement
        self._bodies = transaction.staged
        self._environment = transaction.environment

    def compile(self, entry, *, profile="hosted"):
        result, _, transaction, replacement = self._emit(entry, profile=profile)
        self._commit_emission(transaction, replacement)
        return result

    def build(self, entry, output, *, native_artifact, optimize=False,
              native_lto="none"):
        """Build hosted native artifacts while keeping the emitter private.

        This entry is intended for repeated builds in one strict-bootstrap
        client. The supported transaction is native-only and requires an
        explicit executable/shared selection.
        """
        if native_artifact not in {"exe", "shared", "both"}:
            raise ValueError("native_artifact must be exe, shared, or both")
        result, backend, transaction, replacement = self._emit(entry, profile="hosted")
        from backend import _build_emitted_native
        with self._guard_runtime():
            artifacts, native_objects_reused = _build_emitted_native(
                backend, result.source, result.manifest, output,
                native_artifact=native_artifact, optimize=optimize,
                native_lto=native_lto,
                source_inputs=getattr(result.ir, "source_inputs", None),
                validate_runtime=self._functions._validate)
        self._commit_emission(transaction, replacement)
        return CEmissionBuild(tuple(artifacts), result.manifest,
                              result.body_hits, result.eligible_bodies_emitted,
                              native_objects_reused)
