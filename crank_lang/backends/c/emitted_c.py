"""Producer-owned reuse of emitted C function bodies.

Use ``CEmissionSession`` to emit a C bundle, optionally with inspectable IR.
Cached C fragments are keyed by trusted function generation identities and the
complete function-name/mode environment used by emission.

Every other body is cached by content. Its key is a digest of its lowered IR
and its signature; its entry records which functions of the program the emitter
read while it wrote the text, with a digest of each. A private body edit
therefore emits the edited function and the functions whose text could depend
on that body again, and leaves the rest. Such an entry also replays the type
declarations and runtime selections its emission added to the bundle.

``emit`` also retains the last artifact-only bundle with the dependency
manifest that produced it. A later ``emit`` whose every recorded input is
unchanged returns that bundle without parsing or checking. Any difference falls
back to the ordinary request.

``compile`` and ``emit`` suspend cyclic collection while they build a request.
The checked tree they drop is cyclic, so the session collects it before it
builds the next one, or when it is closed, instead of holding both at once.
"""
from contextlib import contextmanager
import copy
import gc
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO, TextIOWrapper
from pathlib import Path
from crank_lang.support.compiler_profile import collector_paused, phase
from crank_lang.incremental.incremental_functions import FunctionReuseSession, _EmissionIdentity, _SnapshotMode, _scalar


# Re-export the fragment helpers for existing clients of this module.
from crank_lang.backends.c.emission_fragments import (
    CEmission,
    _Body,
    _ContentDigest,
    _EmissionTransaction as _FragmentTransaction,
    _Fragment,
    _FragmentRecorder,
    _FunctionContents,
    _ObservedFunctions,
    _ObservedSpellings,
    _SELECTIONS,
    _content,
    _declaration_content,
    _node_content,
    _token_content,
    _type_content,
)


class _EmissionTransaction(_FragmentTransaction):
    """Add function-generation reuse to the shared fragment transaction."""
    def __init__(self, previous, generations, previous_environment, previous_references=None,
                 previous_facts=None):
        super().__init__(previous_references, previous_facts)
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
        super().set_environment(environment)

    def _key(self, function, signature, disabled):
        generation = self.generations.get(function.value)
        if not self._eligible(function, generation, disabled):
            return None
        return generation, signature

    def lookup(self, function, signature, *, disabled=False):
        key = self._key(function, signature, disabled)
        if key is None:
            return super().lookup(function, signature, disabled=disabled)
        entry = self.previous.get(key)
        if entry is None:
            return None
        self.staged[key] = entry
        self.body_hits += 1
        return entry

    def capture(self, function, signature, body, helpers, *, disabled=False, uses_process=False, uses_network=False):
        key = self._key(function, signature, disabled)
        if key is None:
            super().capture(function, signature, body, helpers, disabled=disabled,
                            uses_process=uses_process, uses_network=uses_network)
            return
        self.staged[key] = _Body(body, frozenset(helpers), uses_process, uses_network)
        self.eligible_bodies_emitted += 1


# The C backend reads its runtime headers from runtime/c on every
# emission. They are not Python sources, so the compiler identity does not
# cover them; a retained bundle records every header there instead.
_BACKEND_DATA = Path(__file__).resolve().parents[3] / "runtime" / "c"


def _backend_data():
    return tuple((path.name, sha256(path.read_bytes()).hexdigest())
                 for path in sorted(_BACKEND_DATA.glob("*.h")))


def _inputs_unchanged(manifest, backend_data):
    """Observe every recorded request input again, without parsing.

    Discovery is a function of the entry path, each selected file's bytes and
    each search predicate it evaluated. When all of them repeat, a fresh
    discovery would record this same manifest, which is the identity
    ``SemanticSession`` already accepts for a whole-program hit. The checks
    mirror ``semantic_dependencies._manifest_for_loader``; an unreadable or
    undecodable input is a miss, so the ordinary request reports it. The
    caller checks the compiler identity afterwards.
    """
    from crank_lang.frontend.frontend import Fault
    from crank_lang.incremental.semantic_dependencies import _collection_table, _permissions_identity
    try:
        for probe in manifest.resolution_probes:
            if Path(probe.path).is_file() != probe.is_file:
                return False
        for source in manifest.sources:
            raw = Path(source.path).read_bytes()
            if sha256(raw).hexdigest() != source.bytes_sha256:
                return False
            with TextIOWrapper(BytesIO(raw)) as stream:
                text = stream.read()
            if sha256(text.encode("utf-8")).hexdigest() != source.text_sha256:
                return False
        if str(Path(manifest.entry_path).resolve()) != manifest.resolved_entry:
            return False
        for edge in manifest.imports:
            if str(Path(edge.requested_path).resolve()) != edge.resolved_path:
                return False
        if manifest.collections and _collection_table(manifest.entry_path) != manifest.collections:
            return False
        if _permissions_identity(manifest.resolved_entry) != manifest.permissions:
            return False
        if _backend_data() != backend_data:
            return False
    except (OSError, ValueError, Fault):
        return False
    return True


@dataclass(frozen=True, slots=True)
class _Bundle:
    # The dependency manifest, backend data and profile are the complete input
    # identity of the request that produced this private copy; the session's
    # pinned runtime owns the compiler identity.
    manifest: object
    backend_data: tuple
    profile: str
    emission: CEmission
    bodies: int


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
    def __init__(self, *, verify_executable_hash=False, reuse_unchanged_bundle=True):
        if type(reuse_unchanged_bundle) is not bool:
            raise TypeError("reuse_unchanged_bundle must be a boolean")
        self._functions = FunctionReuseSession(verify_executable_hash=verify_executable_hash)
        self._bodies = {}
        self._environment = None
        self._fragments = {}
        self._fragment_environment = None
        self._references = None
        self._facts = None
        self._reuse_unchanged_bundle = reuse_unchanged_bundle
        self._bundle = None
        self._unreclaimed_request = False

    def _reclaim_previous_request(self):
        # A paused request leaves its parsed and checked tree as unreachable
        # cycles, successful or not. Automatic collection may not run before
        # the next request pauses it again, which would keep two requests'
        # trees allocated together. Collect here, where only the session's
        # caches and whatever the caller still holds are live. A caller that
        # disabled collection keeps that choice; the debt stays recorded.
        if self._unreclaimed_request and gc.isenabled():
            self._unreclaimed_request = False
            with phase("session request reclamation"):
                gc.collect()

    @contextmanager
    def _paused_request(self):
        self._reclaim_previous_request()
        try:
            with collector_paused():
                yield
        finally:
            self._unreclaimed_request = True

    def clear(self):
        self._bodies.clear()
        self._environment = None
        self._fragments = {}
        self._fragment_environment = None
        self._references = None
        self._facts = None
        self._bundle = None
        self._functions.clear()

    def close(self):
        self.clear()
        self._functions.close()
        self._reclaim_previous_request()

    @contextmanager
    def _guard_runtime(self):
        from crank_lang.incremental.compiler_bootstrap import CompilerDrift
        try:
            yield
        except CompilerDrift:
            self.close()
            raise

    def _emit(self, entry, *, profile, snapshot_mode, _allow_parser_replay=False):
        from crank_lang.backends.c.backend import CBackend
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
            transaction = _EmissionTransaction(self._bodies, generations, self._environment,
                                               self._references, self._facts)
            try:
                # The Lowerer verified this request's exact IR, including any
                # replayed bodies. Staging reads it without publishing it, so
                # this factory can initialize the emitter before it escapes.
                backend = object.__new__(CBackend)
                with phase("C backend setup"):
                    backend._initialize(stage.ir, profile=profile,
                                        _function_emission_reuse=transaction,
                                        _producer_owned=True)
                    transaction.fragments = _FragmentRecorder(
                        backend, self._fragments, self._fragment_environment, transaction.contents)
                with phase("C emission"):
                    source, manifest = backend.generate()
                from crank_lang.support.compiler_profile import active
                profiler = active()
                if profiler is not None:
                    profiler.add_counter("session_fragment_hits", transaction.fragments.hits)
                    profiler.add_counter("session_fragment_misses", transaction.fragments.emitted)
            except BaseException:
                self._functions._validate()
                raise
        return stage, backend, source, manifest, transaction

    def _commit_emission(self, transaction, replacement, bundle=None):
        # Publish only after every function, prelude, module and manifest has
        # been generated successfully. Build callers delay this commit until
        # native linking and source/runtime freshness checks also succeed.
        # Every commit replaces the retained bundle, so it always describes
        # the program whose function entries are published beside it.
        self._functions._entries = replacement
        self._bodies = transaction.staged
        self._environment = transaction.environment
        self._fragments = transaction.fragments.staged
        self._fragment_environment = transaction.fragments.environment
        self._references = transaction.staged_references
        self._facts = transaction.contents.staged
        self._bundle = bundle
        # The recorder and the emitter refer to each other, and so do the emitter
        # and its callback. The request is over: without these two references its
        # whole program is freed as the request returns, where a cycle would hold
        # it until the collection before the next request.
        backend = transaction.fragments.backend
        transaction.fragments = None
        vars(backend).pop("declare_shared_for", None)

    def _reuse_bundle(self, entry, profile):
        from crank_lang.support.compiler_profile import active, phase
        bundle = self._bundle
        if (bundle is None or type(profile) is not str or bundle.profile != profile
                or str(Path(entry).absolute()) != bundle.manifest.entry_path):
            return None
        with phase("session bundle revalidation"):
            if not _inputs_unchanged(bundle.manifest, bundle.backend_data):
                return None
            # The inputs were observed first: a changed compiler invalidates
            # the session here, exactly as it would at an ordinary request,
            # with the session's strict or stat-guarded executable digest.
            with self._guard_runtime():
                self._functions._validate()
            emission = bundle.emission
            result = CEmission(emission.source, copy.deepcopy(emission.manifest),
                               emission.native_header, dict(emission.native_modules),
                               emission.native_entry, bundle.bodies, 0, True)
        profiler = active()
        if profiler is not None:
            profiler.add_counter("session_bundle_hits")
        return result

    def _emit_bundle(self, entry, *, profile, snapshot_mode, _allow_parser_replay=False):
        retain = self._reuse_unchanged_bundle and snapshot_mode is _SnapshotMode.OMIT
        backend_data = None
        if retain:
            try:
                backend_data = _backend_data()
            except OSError:
                retain = False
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
        bundle = None
        if retain and type(result) is CEmission and stage.manifest is not None:
            # Stage the private copy before the commit so a failed copy
            # publishes nothing. The caller keeps its own mutable dicts. A
            # header that changed while the backend read it retains nothing.
            try:
                retain = _backend_data() == backend_data
            except OSError:
                retain = False
            if retain:
                bundle = _Bundle(stage.manifest, backend_data, profile, CEmission(
                    source, copy.deepcopy(manifest), backend.native_header,
                    dict(backend.native_modules), backend.native_entry, 0, 0),
                    len(transaction.staged))
        self._commit_emission(transaction, stage.entries, bundle)
        return result

    def compile(self, entry, *, profile="hosted"):
        with self._paused_request():
            return self._emit_bundle(entry, profile=profile,
                                     snapshot_mode=_SnapshotMode.DEFERRED)

    def emit(self, entry, *, profile="hosted"):
        """Return the complete C bundle without exposing IR or capturing new final snapshots.

        An unchanged request returns the retained bundle with ``bundle_reused``.
        """
        reused = self._reuse_bundle(entry, profile)
        if reused is not None:
            return reused
        with self._paused_request():
            return self._emit_bundle(entry, profile=profile, snapshot_mode=_SnapshotMode.OMIT,
                                     _allow_parser_replay=True)

    def build(self, entry, output, *, native_artifact, optimize=False,
              native_lto="none", target_cpu=None, build_facts=None):
        """Build hosted native artifacts while keeping the emitter private.

        This entry is intended for repeated builds in one strict-bootstrap
        client. The supported transaction is native-only and requires an
        explicit executable/shared selection.
        """
        if native_artifact not in {"exe", "shared", "both"}:
            raise ValueError("native_artifact must be exe, shared, or both")
        stage, backend, source, manifest, transaction = self._emit(
            entry, profile="hosted", snapshot_mode=_SnapshotMode.OMIT)
        from crank_lang.backends.c.backend import _build_emitted_native
        with self._guard_runtime():
            artifacts, native_objects_reused = _build_emitted_native(
                backend, source, manifest, output,
                native_artifact=native_artifact, optimize=optimize,
                native_lto=native_lto, target_cpu=target_cpu,
                build_facts=optimize if build_facts is None else build_facts,
                source_inputs=getattr(stage.ir, "source_inputs", None),
                input_roots=(getattr(stage.ir, "source_folder", None), getattr(stage.ir, "source_collections", ())),
                validate_runtime=self._functions._validate)
        self._commit_emission(transaction, stage.entries)
        return CEmissionBuild(tuple(artifacts), manifest,
                              transaction.body_hits, transaction.eligible_bodies_emitted,
                              native_objects_reused)
