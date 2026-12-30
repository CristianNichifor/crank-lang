"""Transactional module arm for the hosted edit benchmarks.

Use the same lowered-module and C caches as incremental watch. The benchmark
compares complete entries (including tests) with the stable fresh compiler.
Only successful module requests advance the published store.
"""
from copy import copy, deepcopy
from dataclasses import dataclass, replace
from pathlib import Path

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emission_fragments import CEmission
from crank_lang.incremental import module_c, program_join
from crank_lang.incremental.module_store import ModuleStore, WholeProgram
from crank_lang.ir.ir import ProgramIR
from tools.bench.edit_support import compile_fresh_stable


class _ScalarExportStore(ModuleStore):
    scalar_exports = True


class _EntryExportStore(ModuleStore):
    entry_exports = True


class _ScalarImportStore(ModuleStore):
    scalar_imports = True


def _stage(previous, entry, *, scalar_exports=False, entry_exports=False, scalar_imports=False):
    if scalar_imports: store_type = _ScalarImportStore
    elif entry_exports: store_type = _EntryExportStore
    elif scalar_exports: store_type = _ScalarExportStore
    else: store_type = ModuleStore
    if type(previous) is not store_type or previous.entry != entry or previous.crowded():
        return module_c.keep(store_type(entry))
    # check_modules resets request-local state. Copy the persistent containers
    # it writes, sharing checked modules and the last read-only C fragments.
    store = copy(previous)
    for name in ("numbers", "files", "modules", "tasks", "held", "_linked_tokens"):
        setattr(store, name, getattr(previous, name).copy())
    store.keep_lowered = copy(previous.keep_lowered)
    store.keep_lowered.under = previous.keep_lowered.under.copy()
    # Emission replaces the C cache and shares immutable digest rows.
    return store


def _prune_digests(store, ir):
    # Lowering alone skips C emission, which normally drops digest rows
    # holding replaced or removed functions. Use the joined identities
    # before an owned copy gives each function a new identity.
    held = store.keep_lowered.c
    if not held.digests:
        return
    live = {id(fn) for fn in ir.functions.values()}
    if not held.digests.keys() <= live:
        # The previous generation still owns held until publication.
        store.keep_lowered.c = copy(held)
        store.keep_lowered.c.digests = {key: row for key, row in held.digests.items() if key in live}


@dataclass(frozen=True, slots=True, kw_only=True)
class ModuleEditCompilation(CEmission):
    """C bundle and the joined module IR used to generate it."""

    ir: ProgramIR


def _compilation(ir, emission):
    return ModuleEditCompilation(
        emission.source, emission.manifest, emission.native_header,
        emission.native_modules, emission.native_entry, emission.body_hits,
        emission.eligible_bodies_emitted, ir=ir,
    )


class ModuleEditSession:
    """Optionally join entry-only C declarations for lowering and hosted C.

    scalar_exports keeps the original scalar-only comparison. entry_exports
    also supports slices, value records and void or fallible results.
    scalar_imports admits ordinary scalar C function declarations without
    linking. Programs with C declarations always regenerate their C bodies.
    """
    def __init__(self, *, scalar_exports=False, entry_exports=False, scalar_imports=False):
        if sum((scalar_exports, entry_exports, scalar_imports)) > 1:
            raise ValueError("Choose one of scalar_exports, entry_exports or scalar_imports")
        self._scalar_imports = scalar_imports
        self._scalar_exports = scalar_exports
        self._entry_exports = entry_exports
        self._store = None
        self._generation = 0
        self._module_succeeded = False
        self.stats = {}

    def published(self):
        store = self._store
        if store is None:
            return (None, None, None)
        return store, store.modules, store.keep_lowered.c

    def close(self):
        self._generation += 1
        self._store = None
        self._module_succeeded = False
        self.stats = {}

    def emit(self, entry, *, profile="hosted"):
        """Return the complete C bundle."""
        return self._request(entry, profile=profile, result_kind="emit")

    def compile(self, entry, *, profile="hosted", owned_ir=False):
        """Return the complete C bundle and its IR. Request owned_ir before mutating it."""
        return self._request(entry, profile=profile, result_kind="compile", owned_ir=owned_ir)

    def lower(self, entry, *, owned_ir=False):
        """Skip C emission. The IR is read-only unless owned_ir is set."""
        return self._request(entry, profile=None, result_kind="lower", owned_ir=owned_ir)

    def verify_ir(self, ir):
        """Check the supplied joined IR against the module compiler's clean-build oracle."""
        if not self._module_succeeded or ir is None:
            raise RuntimeError("Module IR verification requires a successful module request")
        return program_join.verify(self._store, ir)

    def _request(self, entry, *, profile, result_kind, owned_ir=False):
        # Close and successful nested requests supersede a staged request,
        # even when both started with an empty store.
        generation, previous = self._generation, self._store
        self._module_succeeded = False
        stats = self.stats = {"fallback": None, "checked": 0, "reused": 0}
        entry = Path(entry).resolve()
        supported = result_kind == "lower" or profile == "hosted"
        store = _stage(previous, entry, scalar_exports=supported and self._scalar_exports,
                       entry_exports=supported and self._entry_exports,
                       scalar_imports=supported and self._scalar_imports)
        try:
            program_join.check_program(store)
            result = self._from_modules(store, profile, result_kind)
        except (WholeProgram, OSError, UnicodeError) as error:
            reason = str(error) or type(error).__name__
        else:
            if result is not None:
                if result_kind == "lower":
                    _prune_digests(store, result)
                # Joined trees share nodes with retained modules. Detach before
                # publishing so a failed copy cannot advance the session.
                if owned_ir:
                    if result_kind == "compile":
                        result = replace(result, ir=deepcopy(result.ir))
                    else:
                        result = deepcopy(result)
                store.keep_reached()
                if self._generation == generation:
                    checked = len(store.rechecked)
                    stats.update(checked=checked, reused=len(store.modules) - checked)
                    self._store = store
                    self._module_succeeded = True
                    self.stats = stats
                    self._generation += 1
                return result
            reason = "unsupported program join"

        # The whole compiler owns diagnostics, including notes and ordering.
        # A fallback is never counted as a module hit, even on valid input.
        stats["fallback"] = reason
        try:
            result = self._fresh(entry, profile, result_kind)
        finally:
            if self._generation == generation:
                self.stats = stats
        if self._generation == generation:
            self._generation += 1
        return result

    @staticmethod
    def _fresh(entry, profile, result_kind):
        ir = compile_fresh_stable(entry)
        if result_kind == "lower":
            return ir
        backend = CBackend(ir, profile=profile)
        source, manifest = backend.generate()
        result = CEmission(source, manifest, backend.native_header, dict(backend.native_modules),
                           backend.native_entry, 0, 0)
        return _compilation(ir, result) if result_kind == "compile" else result

    @staticmethod
    def _from_modules(store, profile, result_kind):
        if result_kind == "emit":
            return module_c.emit(store, profile=profile)
        ir = program_join.lowered_program(store)
        if ir is None or result_kind == "lower":
            return ir
        emission = module_c.Emission(store, ir)
        backend = object.__new__(CBackend)
        backend._initialize(ir, profile=profile, _function_emission_reuse=emission.transaction)
        return _compilation(ir, emission.generate(backend))
