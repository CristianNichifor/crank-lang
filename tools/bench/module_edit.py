"""Transactional module arm for the hosted edit benchmarks.

Use the same lowered-module and C caches as incremental watch. The benchmark
compares complete entries (including tests) with the stable fresh compiler.
Only successful module requests advance the published store.
"""
from copy import copy
from pathlib import Path

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmission
from crank_lang.incremental import module_c, program_join
from crank_lang.incremental.module_store import ModuleStore, WholeProgram
from tools.bench.benchmark_semantic_session import compile_fresh_stable


def _stage(previous, entry):
    if previous is None or previous.entry != entry or previous.crowded():
        return module_c.keep(ModuleStore(entry))
    # check_modules resets request-local state. Copy the persistent containers
    # it writes, sharing checked modules and the last read-only C fragments.
    store = copy(previous)
    for name in ("numbers", "files", "modules", "tasks", "held"):
        setattr(store, name, getattr(previous, name).copy())
    store.keep_lowered = copy(previous.keep_lowered)
    store.keep_lowered.under = previous.keep_lowered.under.copy()
    # The emitter lazily fills a digest slot when a function changes.
    held = store.keep_lowered.c = copy(previous.keep_lowered.c)
    held.digests = {key: copy(row) for key, row in held.digests.items()}
    return store


class ModuleEditSession:
    def __init__(self):
        self._store = None
        self.stats = {}

    def published(self):
        store = self._store
        if store is None:
            return (None, None, None)
        return store, store.modules, store.keep_lowered.c

    def close(self):
        self._store = None

    def emit(self, entry, *, profile="hosted"):
        self.stats = {"fallback": None, "checked": 0, "reused": 0}
        entry = Path(entry).resolve()
        store = _stage(self._store, entry)
        try:
            program_join.check_program(store)
            result = module_c.emit(store, profile=profile)
        except (WholeProgram, OSError, UnicodeError) as error:
            reason = str(error) or type(error).__name__
        else:
            if result is not None:
                store.keep_reached()
                checked = len(store.rechecked)
                self.stats.update(checked=checked, reused=len(store.modules) - checked)
                self._store = store
                return result
            reason = "unsupported program join"

        # The whole compiler owns diagnostics, including notes and ordering.
        # A fallback is never counted as a module hit, even on valid input.
        self.stats["fallback"] = reason
        backend = CBackend(compile_fresh_stable(entry), profile=profile)
        source, manifest = backend.generate()
        return CEmission(source, manifest, backend.native_header, dict(backend.native_modules),
                         backend.native_entry, 0, 0)
