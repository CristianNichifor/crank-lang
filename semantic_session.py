"""Strict source bootstrap for opt-in, process-local whole-program IR reuse.

Run: python -I -S semantic_session.py client.py [arguments ...]
The client imports SemanticSession from semantic_session in this same interpreter.
Ordinary imported construction is deliberately unsupported.
"""
import collections
import copy
import hashlib
import importlib.abc
import importlib.util
import io
from pathlib import Path
import pickle
import runpy
import sys
import threading

_ROOT = Path(__file__).resolve().parent
_BOOTSTRAPPED = False
_CREATED = False
_RUNTIME = None


class CompilerDrift(RuntimeError):
    """The pinned compiler runtime can no longer authorize reuse."""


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
        self.sources = {p.stem: (p, p.read_bytes()) for p in sorted(_ROOT.glob('*.py'))}
        self.modules = {}
        self.bootstrap = sys.modules['semantic_session']
        existing = set(self.sources).intersection(sys.modules) - {'semantic_session'}
        if existing:
            raise CompilerDrift('Compiler modules already imported: ' + ', '.join(sorted(existing)))
        sys.meta_path.insert(0, self)
        try:
            import semantic_dependencies
            self.dependencies = semantic_dependencies
            self.identity = semantic_dependencies._compiler_identity()
            expected = tuple((path.name, hashlib.sha256(source).hexdigest())
                             for path, source in self.sources.values())
            if self.identity.sources != expected:
                raise CompilerDrift('Compiler changed during bootstrap')
            self.validate()
        except BaseException:
            sys.meta_path.remove(self)
            raise

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.sources and fullname != 'semantic_session':
            loader = _PinnedLoader(self, fullname)
            return importlib.util.spec_from_file_location(fullname, self.sources[fullname][0], loader=loader)
        return None

    def validate(self, *, _check_compiler=True, verify_executable_hash=False):
        from compiler_profile import phase
        with phase('semantic session runtime identity'):
            try:
                valid = (sys.meta_path[0] is self
                         and sys.modules.get('semantic_session') is self.bootstrap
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
        self.data = self.shared = self.tree = None
        shared, index = [], {}

        def persistent_id(value):
            if type(value) not in shared_types:
                return None
            position = index.get(id(value))
            if position is None:
                position = index[id(value)] = len(shared)
                shared.append(value)
            return position
        try:
            stream = io.BytesIO()
            pickler = pickle.Pickler(stream, protocol=pickle.HIGHEST_PROTOCOL)
            pickler.persistent_id = persistent_id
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
        from compiler_profile import phase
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
            if key in self._entries:
                with phase('semantic session hit return copy'):
                    result = self._entries[key].thaw()
                self._validate()
                with phase('semantic session dependency manifest'):
                    after = dep._manifest_for_loader(loader, invocation, resolved, self._runtime.identity,
                                                     _check_compiler=False)
                if after != before:
                    raise dep.DependencyChanged('Dependencies changed during snapshot copying')
                self._validate()
                with phase('semantic session publication'):
                    self._entries.move_to_end(key)
                    self.hits += 1
                return result
            with phase('semantic session miss checking/lowering'):
                result = loader._check_and_lower_owned_fresh()
            # Keep one private snapshot; the original fresh IR belongs to this
            # caller. Only immutable Ty/Affine compiler records share identity.
            with phase('semantic session snapshot copy'):
                from affine import Affine
                from frontend import Ty
                snapshot = _Snapshot(result, (Ty, Affine))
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
        from compiler_profile import phase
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
            result = self._entries[key].thaw()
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
    sys.modules['semantic_session'] = sys.modules[__name__]
    _RUNTIME = _PinnedRuntime()
    client = str(Path(sys.argv[1]).resolve())
    sys.argv = [client, *sys.argv[2:]]
    runpy.run_path(client, run_name='__main__')


if __name__ == '__main__':
    _main()
