"""Strict source bootstrap for opt-in, process-local whole-program IR reuse.

Run: python -I -S crank_lang/incremental/semantic_session.py client.py [arguments ...]
The client imports SemanticSession from crank_lang.incremental.semantic_session in this same interpreter.
Ordinary imported construction is deliberately unsupported.
"""
import collections
import copy
import hashlib
import importlib.abc
import importlib.util
import io
import os
from pathlib import Path
import pickle
import runpy
import sys
import threading

_ROOT = Path(__file__).resolve().parents[2]
_NAME = 'crank_lang.incremental.semantic_session'
_BOOTSTRAPPED = False
_CREATED = False
_RUNTIME = None


class CompilerDrift(RuntimeError):
    """The pinned compiler runtime can no longer authorize reuse."""


def _module_name(path):
    parts = path.relative_to(_ROOT).with_suffix('').parts
    return '.'.join(parts[:-1] if parts[-1] == '__init__' else parts)


class _PinnedLoader(importlib.abc.Loader):
    def __init__(self, runtime, name):
        self.runtime, self.name = runtime, name

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        path, source = self.runtime.sources[self.name]
        if path.read_bytes() != source:
            raise CompilerDrift(f"Compiler source changed: {path}")
        self.runtime.modules[self.name] = module
        # Compile pinned source directly: timestamp-valid stale pyc is irrelevant.
        exec(compile(source, str(path), 'exec', dont_inherit=True), module.__dict__)


class _PinnedRuntime(importlib.abc.MetaPathFinder):
    def __init__(self):
        self.sources = {_module_name(p): (p, p.read_bytes()) for p in sorted((_ROOT / 'crank_lang').rglob('*.py'))}
        self.modules = {}
        self.bootstrap = sys.modules[_NAME]
        existing = set(self.sources).intersection(sys.modules) - {_NAME}
        if existing:
            raise CompilerDrift('Compiler modules already imported: ' + ', '.join(sorted(existing)))
        sys.meta_path.insert(0, self)
        try:
            from crank_lang.incremental import semantic_dependencies
            self.dependencies = semantic_dependencies
            self.identity = semantic_dependencies._compiler_identity()
            expected = tuple((path.relative_to(_ROOT).as_posix(), hashlib.sha256(source).hexdigest())
                             for path, source in self.sources.values())
            if self.identity.sources != expected:
                raise CompilerDrift('Compiler changed during bootstrap')
            self.validate()
        except BaseException:
            sys.meta_path.remove(self)
            raise

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.sources and fullname != _NAME:
            loader = _PinnedLoader(self, fullname)
            source = self.sources[fullname][0]
            return importlib.util.spec_from_file_location(
                fullname, source, loader=loader,
                submodule_search_locations=[str(source.parent)] if source.name == '__init__.py' else None)
        return None

    def validate(self, *, _check_compiler=True, verify_executable_hash=False):
        from crank_lang.tooling.compiler_profile import phase
        with phase('semantic session runtime identity'):
            try:
                valid = (sys.meta_path[0] is self
                         and sys.modules.get(_NAME) is self.bootstrap
                         and (not _check_compiler or
                              self.dependencies._compiler_identity(
                                  verify_executable_hash=verify_executable_hash) == self.identity)
                         and all(sys.modules.get(name) is module and
                                 isinstance(module.__loader__, _PinnedLoader) and
                                 module.__loader__.runtime is self
                                 for name, module in self.modules.items()))
            except Exception as error:
                raise CompilerDrift('Compiler runtime identity cannot be verified') from error
            if not valid:
                raise CompilerDrift('Compiler runtime identity changed')


class _Snapshot:
    """Private cached IR: immutable bytes, or a private tree as a fallback.

    Pickling keeps the graph's sharing and cycles like deepcopy does. Ty and
    Affine records stay shared by identity, exactly as their deepcopy hooks do.
    """
    __slots__ = ('data', 'shared', 'tree')

    def __init__(self, result, shared_types):
        self._freeze(result, shared_types, {})

    def _freeze(self, result, shared_types, paths):
        """paths maps a source path string to its negative persistent id (see _RelocatableSnapshot)."""
        self.data = self.shared = self.tree = None
        shared, index = [], {}

        def shared_id(value):
            if type(value) not in shared_types:
                return None
            position = index.get(id(value))
            if position is None:
                position = index[id(value)] = len(shared)
                shared.append(value)
            return position

        def shared_or_path_id(value):
            if type(value) is str:
                return paths.get(value)
            return shared_id(value)
        try:
            stream = io.BytesIO()
            pickler = pickle.Pickler(stream, protocol=pickle.HIGHEST_PROTOCOL)
            pickler.persistent_id = shared_or_path_id if paths else shared_id
            pickler.dump(result)
            self.data, self.shared = stream.getvalue(), tuple(shared)
            self.thaw()  # Publish bytes only when they are known to load.
        except (RecursionError, pickle.PickleError, TypeError, AttributeError,
                ValueError, ImportError):
            self.data = self.shared = None
            self.tree = copy.deepcopy(result)

    def thaw(self):
        if self.data is None:
            return copy.deepcopy(self.tree)
        unpickler = pickle.Unpickler(io.BytesIO(self.data))
        unpickler.persistent_load = self.shared.__getitem__
        return unpickler.load()

    def serves(self, roots):
        """Whether this snapshot can be spelled for a build with this collection table."""
        return True

    def thaw_at(self, roots):
        return self.thaw()


def _source_mentions_path(sources, located):
    """The snapshot must never relocate an ordinary string along with source locations."""
    from crank_lang.frontend.frontend import Fault, _string_value, lex
    paths = {path for path, _, _ in located}
    for text in sources:
        if any(path in text for path in paths):
            return True
        # A Windows separator is escaped in a string. Other escapes can hide
        # a path on any host. Compare decoded literals just as the parser does.
        if '\\' not in text:
            continue
        tokens, _ = lex(text)
        for token in tokens:
            if token.kind != 'string' or '\\' not in token.text:
                continue
            try:
                if _string_value(token) in paths:
                    return True
            except (Fault, ValueError):
                # Some tokens (such as test labels) are used verbatim.
                # If decoding is ambiguous, keep the original roots.
                return True
    return False


class _RelocatableSnapshot(_Snapshot):
    """A snapshot of a program that has sources under named collection roots.

    located is (path, collection, path within it) for each such source and
    roots the collection table that placed them. Every occurrence of such a
    path in the IR is stored as its (collection, path) pair and spelled again
    from the table of the build that thaws it, so the snapshot serves a build
    whose named root moved. With no located source the snapshot is pinned to
    roots: it serves only that table.
    """
    __slots__ = ('located', 'roots')

    def __init__(self, result, shared_types, located, roots):
        self.located = tuple((name, inner) for _, name, inner in located)
        self.roots = roots
        self._freeze(result, shared_types,
                     {path: -1 - number for number, (path, _, _) in enumerate(located)})

    def thaw(self):
        return self.thaw_at(self.roots)

    def serves(self, roots):
        return roots == self.roots or (self.data is not None and bool(self.located))

    def thaw_at(self, roots):
        if self.data is None:
            return copy.deepcopy(self.tree)
        shared, table = self.shared, dict(roots)
        paths = [table[name] + os.sep + inner for name, inner in self.located]
        unpickler = pickle.Unpickler(io.BytesIO(self.data))
        unpickler.persistent_load = lambda item: shared[item] if item >= 0 else paths[-1 - item]
        return unpickler.load()


class SemanticSession:
    """One single-threaded, bounded session per strict bootstrap interpreter.

    This API returns fully checked target-independent IR. Backend validation is
    still mandatory. Callers must not monkeypatch compiler modules or globals.
    """
    def __init__(self, max_entries=8, *, verify_executable_hash=False,
                 reuse_verified_discovery=True):
        global _CREATED
        if not _BOOTSTRAPPED:
            raise CompilerDrift('Use the strict source bootstrap before compiler imports')
        if _CREATED:
            raise RuntimeError('Only one semantic session is supported per interpreter')
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError('max_entries must be a positive integer')
        if type(reuse_verified_discovery) is not bool:
            raise TypeError('reuse_verified_discovery must be a boolean')
        self._runtime = _RUNTIME
        # When set, a hit re-hashes every recorded source and re-runs every
        # recorded resolution probe instead of rediscovering, so each request
        # still gets exactly the result a fresh discovery would produce.
        self._reuse_verified_discovery = reuse_verified_discovery
        # invocation path -> manifest of its newest published snapshot.
        self._manifests = {}
        # Strict sessions hash the Python executable in full on every check.
        self._verify_executable_hash = bool(verify_executable_hash)
        self._runtime.validate(verify_executable_hash=self._verify_executable_hash)
        _CREATED = True
        self.max_entries = max_entries
        self._entries = collections.OrderedDict()
        # Track the invocation path for each successful snapshot so a later
        # successful revision of that same invocation supersedes it. The
        # invocation path (rather than the resolved target) keeps symlink
        # retargeting within one family while distinct entry paths stay apart.
        self._entry_invocations = {}
        self._thread = threading.get_ident()
        self._closed = False
        self.hits = self.misses = 0

    @property
    def size(self):
        return len(self._entries)

    def clear(self):
        self._entries.clear()
        self._entry_invocations.clear()
        self._manifests.clear()

    def close(self):
        self.clear()
        self._closed = True

    def _validate(self, *, _check_compiler=True):
        if self._closed:
            raise CompilerDrift('Semantic session is closed or invalidated')
        if threading.get_ident() != self._thread:
            raise RuntimeError('Semantic session must remain on its creating thread')
        try:
            self._runtime.validate(_check_compiler=_check_compiler,
                                   verify_executable_hash=self._verify_executable_hash)
        except CompilerDrift:
            self.close()
            raise

    def compile(self, entry):
        """Successful complete IR only, exactly as fresh discovery would produce it."""
        self._validate()
        from crank_lang.tooling.compiler_profile import phase
        dep = self._runtime.dependencies
        invocation = str(Path(entry).absolute())
        resolved = str(Path(invocation).resolve())
        if self._reuse_verified_discovery:
            result = self._verified_reuse(invocation, resolved)
            if result is not None:
                return result
        loader = dep._RecordingLoader()
        try:
            with phase('semantic session discovery'):
                program = loader.discover(invocation)
            with phase('semantic session dependency manifest'):
                # Each manifest is followed directly by a full runtime validation,
                # which owns the compiler identity check.
                before = dep._manifest_for_loader(loader, invocation, resolved, self._runtime.identity,
                                                  _check_compiler=False)
            self._validate()
            with phase('semantic session dependency key'):
                key = before.key
            if key in self._entries and self._entries[key].serves(before.collections):
                with phase('semantic session hit return copy'):
                    result = self._entries[key].thaw_at(before.collections)
                self._validate()
                with phase('semantic session dependency manifest'):
                    after = dep._manifest_for_loader(loader, invocation, resolved, self._runtime.identity,
                                                     _check_compiler=False)
                if after != before:
                    raise dep.DependencyChanged('Dependencies changed during snapshot copying')
                self._validate()
                with phase('semantic session publication'):
                    self._entries.move_to_end(key)
                    if before.collections and invocation in self._manifests:
                        # A named root may have moved: verified reuse checks the current table.
                        self._manifests[invocation] = after
                    self.hits += 1
                return result
            with phase('semantic session miss checking/lowering'):
                result = loader._check_and_lower_owned_fresh()
            # Keep one private snapshot; the original fresh IR belongs to this
            # caller. Only immutable Ty/Affine compiler records share identity.
            with phase('semantic session snapshot copy'):
                from crank_lang.semantics.affine import Affine
                from crank_lang.frontend.frontend import Ty
                located = before.located_sources() if before.collections else ()
                if not located:
                    snapshot = _Snapshot(result, (Ty, Affine))
                else:
                    if _source_mentions_path(loader.sources.values(), located):
                        located = ()  # A source spells one of these paths: pin them.
                    snapshot = _RelocatableSnapshot(result, (Ty, Affine), located, before.collections)
            self._validate()
            with phase('semantic session dependency manifest'):
                after = dep._manifest_for_loader(loader, invocation, resolved, self._runtime.identity,
                                                     _check_compiler=False)
            if after != before:
                raise dep.DependencyChanged('Dependencies changed during semantic checking')
            self._validate()
            with phase('semantic session publication'):
                # Supersede an older successful revision only after the new
                # snapshot and post-lowering dependency check both succeeded.
                # Stage both bounded indexes before swapping either one so an
                # allocation failure during publication keeps the old snapshot.
                entries = self._entries.copy()
                entry_invocations = self._entry_invocations.copy()
                for previous_key, previous_invocation in tuple(entry_invocations.items()):
                    if previous_invocation == invocation:
                        entries.pop(previous_key, None)
                        entry_invocations.pop(previous_key, None)
                entries[key] = snapshot
                entry_invocations[key] = invocation
                manifests = {k: v for k, v in self._manifests.items()
                             if v.key in entries and k != invocation}
                manifests[invocation] = after
                while len(entries) > self.max_entries:
                    evicted, _ = entries.popitem(last=False)
                    entry_invocations.pop(evicted, None)
                self._entries = entries
                self._entry_invocations = entry_invocations
                self._manifests = {k: v for k, v in manifests.items() if v.key in entries}
                self.misses += 1
            return result
        except CompilerDrift:
            self.close()
            raise
        except BaseException:
            # Even a failed compilation cannot hide implementation drift.
            self._validate()
            raise

    def _verified_reuse(self, invocation, resolved):
        """Return the stored IR when the recorded manifest still holds, else None."""
        from crank_lang.tooling.compiler_profile import phase
        manifest = self._manifests.get(invocation)
        if manifest is None:
            return None
        key = manifest.key
        if key not in self._entries:
            return None
        dep = self._runtime.dependencies
        with phase('semantic session manifest verification'):
            if not dep.manifest_still_holds(manifest, resolved):
                return None
        with phase('semantic session hit return copy'):
            result = self._entries[key].thaw_at(manifest.collections)
        self._validate()
        with phase('semantic session manifest verification'):
            if not dep.manifest_still_holds(manifest, resolved):
                return None  # Changed while copying: fall back to discovery.
        with phase('semantic session publication'):
            self._entries.move_to_end(key)
            self.hits += 1
        return result


def _main():
    global _BOOTSTRAPPED, _RUNTIME
    if not sys.flags.isolated or not sys.flags.no_site or len(sys.argv) < 2:
        raise SystemExit('Usage: python -I -S semantic_session.py client.py [arguments ...]')
    _BOOTSTRAPPED = True
    sys.modules[_NAME] = sys.modules[__name__]
    # Clients may use programs under tools/; crank_lang itself is always pinned.
    sys.path.append(str(_ROOT))
    _RUNTIME = _PinnedRuntime()
    client = str(Path(sys.argv[1]).resolve())
    sys.argv = [client, *sys.argv[2:]]
    runpy.run_path(client, run_name='__main__')


if __name__ == '__main__':
    _main()
