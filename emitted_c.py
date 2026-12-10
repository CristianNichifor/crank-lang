"""Producer-owned reuse of emitted scalar C function bodies.

Use ``CEmissionSession`` to emit a C bundle, optionally with inspectable IR.
Cached C fragments are keyed by trusted function generation identities and the
complete function-name/mode environment used by emission.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from incremental_functions import FunctionReuseSession, _EmissionIdentity, _SnapshotMode, _scalar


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
        if disabled or type(generation) is not _EmissionIdentity:
            return False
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
class CEmission:
    source: str
    manifest: dict
    native_header: str
    native_modules: dict
    native_entry: str
    body_hits: int
    eligible_bodies_emitted: int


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
    def __init__(self, *, verify_executable_hash=False):
        self._functions = FunctionReuseSession(verify_executable_hash=verify_executable_hash)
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

    def _emit(self, entry, *, profile, snapshot_mode, _allow_parser_replay=False):
        from backend import CBackend
        with self._guard_runtime():
            functions = self._functions
            if type(functions) is not FunctionReuseSession:
                raise TypeError("Session emission requires the compiler function reuse producer")
            stage = FunctionReuseSession._stage(
                functions, entry, snapshot_mode=snapshot_mode,
                _allow_parser_replay=_allow_parser_replay,
                _defer_compiler_validation=_allow_parser_replay)
            generations = {entry.emission_identity.name: entry.emission_identity
                           for entry in stage.entries.values()}
            transaction = _EmissionTransaction(self._bodies, generations, self._environment)
            try:
                # The Lowerer verified this request's exact IR, including any
                # replayed bodies. Staging reads it without publishing it, so
                # this factory can initialize the emitter before it escapes.
                backend = object.__new__(CBackend)
                backend._initialize(stage.ir, profile=profile,
                                    _function_emission_reuse=transaction, _producer_owned=True)
                source, manifest = backend.generate()
            except BaseException:
                self._functions._validate()
                raise
        return stage, backend, source, manifest, transaction

    def _commit_emission(self, transaction, replacement):
        # Publish only after every function, prelude, module and manifest has
        # been generated successfully. Build callers delay this commit until
        # native linking and source/runtime freshness checks also succeed.
        self._functions._entries = replacement
        self._bodies = transaction.staged
        self._environment = transaction.environment

    def _emit_bundle(self, entry, *, profile, snapshot_mode, _allow_parser_replay=False):
        stage, backend, source, manifest, transaction = self._emit(
            entry, profile=profile, snapshot_mode=snapshot_mode,
            _allow_parser_replay=_allow_parser_replay)
        outputs = (source, manifest, backend.native_header, dict(backend.native_modules),
                   backend.native_entry, transaction.body_hits, transaction.eligible_bodies_emitted)
        result = (CEmission(*outputs) if stage.compilation is None else
                  CEmissionCompilation(stage.compilation, *outputs))
        if _allow_parser_replay:
            # Artifact-only staging shares entry checks across source manifests;
            # refresh compiler identity after emission before publishing caches.
            with self._guard_runtime():
                self._functions._validate()
        self._commit_emission(transaction, stage.entries)
        return result

    def compile(self, entry, *, profile="hosted"):
        return self._emit_bundle(entry, profile=profile, snapshot_mode=_SnapshotMode.DEFERRED)

    def emit(self, entry, *, profile="hosted"):
        """Return the complete C bundle without exposing IR or capturing new final snapshots."""
        return self._emit_bundle(entry, profile=profile, snapshot_mode=_SnapshotMode.OMIT,
                                 _allow_parser_replay=True)

    def build(self, entry, output, *, native_artifact, optimize=False,
              native_lto="none"):
        """Build hosted native artifacts while keeping the emitter private.

        This entry is intended for repeated builds in one strict-bootstrap
        client. The supported transaction is native-only and requires an
        explicit executable/shared selection.
        """
        if native_artifact not in {"exe", "shared", "both"}:
            raise ValueError("native_artifact must be exe, shared, or both")
        stage, backend, source, manifest, transaction = self._emit(
            entry, profile="hosted", snapshot_mode=_SnapshotMode.OMIT)
        from backend import _build_emitted_native
        with self._guard_runtime():
            artifacts, native_objects_reused = _build_emitted_native(
                backend, source, manifest, output,
                native_artifact=native_artifact, optimize=optimize,
                native_lto=native_lto,
                source_inputs=getattr(stage.ir, "source_inputs", None),
                validate_runtime=self._functions._validate)
        self._commit_emission(transaction, stage.entries)
        return CEmissionBuild(tuple(artifacts), manifest,
                              transaction.body_hits, transaction.eligible_bodies_emitted,
                              native_objects_reused)
