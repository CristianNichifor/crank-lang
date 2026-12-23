"""Strict source bootstrap for opt-in, process-local whole-program IR reuse.

Run: python -I -S crank_lang/incremental/semantic_session.py client.py [arguments ...]
The client imports SemanticSession from crank_lang.incremental.semantic_session in this same interpreter.
Ordinary imported construction is deliberately unsupported.
"""
import collections
import copy
from dataclasses import dataclass, field, replace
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
from types import MappingProxyType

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

    def __setattr__(self, name, value):
        raise AttributeError('A published snapshot is immutable')

    def __delattr__(self, name):
        raise AttributeError('A published snapshot is immutable')

    def _seal(self, **fields):
        """Construction only: nothing may write to a snapshot once it is staged."""
        for name, value in fields.items():
            object.__setattr__(self, name, value)

    def __init__(self, result, shared_types):
        self._freeze(result, shared_types, {})

    def _freeze(self, result, shared_types, paths):
        """paths maps a source path string to its negative persistent id (see _RelocatableSnapshot)."""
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
            self._seal(data=stream.getvalue(), shared=tuple(shared), tree=None)
            self.thaw()  # Publish bytes only when they are known to load.
        except (RecursionError, pickle.PickleError, TypeError, AttributeError,
                ValueError, ImportError):
            self._seal(data=None, shared=None, tree=copy.deepcopy(result))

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
        self._seal(located=tuple((name, inner) for _, name, inner in located), roots=roots)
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


@dataclass(frozen=True, slots=True, eq=False)
class _Published:
    """One immutable version of everything a session has published.

    generation names the served content: the snapshots, the invocation each
    belongs to and the manifests. Every change of content, and every clear or
    close, takes a new number and no number is used twice, so equal generations
    of one session mean equal content. LRU order and the counters are
    bookkeeping: they get a new state object but keep the generation. The
    mappings are read-only views of dicts that no one else holds; a successor
    is always built from copies.
    """
    generation: int = 0
    # key -> snapshot, least recently used first
    entries: MappingProxyType = field(
        default_factory=lambda: MappingProxyType(collections.OrderedDict()))
    # key -> invocation path of each successful snapshot, so that a later
    # successful revision of that same invocation supersedes it. The
    # invocation path (rather than the resolved target) keeps symlink
    # retargeting within one family while distinct entry paths stay apart.
    invocations: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))
    # invocation path -> manifest of its snapshot
    manifests: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))
    hits: int = 0
    misses: int = 0
    closed: bool = False

    def emptied(self, *, closed=False):
        return _Published(self.generation + 1, hits=self.hits, misses=self.misses,
                          closed=self.closed or closed)


@dataclass(frozen=True, slots=True, eq=False)
class _Staged:
    """What one successful request wants to publish; private to that request.

    snapshot is None for a hit. manifest is None when the published one stands.
    """
    key: str
    invocation: str
    snapshot: _Snapshot | None = None
    manifest: object = None

    def counted(self, state):
        """The request was served, without a change of content."""
        if self.snapshot is None:
            return replace(state, hits=state.hits + 1)
        return replace(state, misses=state.misses + 1)

    def onto(self, state, max_entries):
        """The successor of state. state is only read, so a failure here changes nothing."""
        return self._hit(state) if self.snapshot is None else self._miss(state, max_entries)

    def _hit(self, state):
        entries, manifests, generation = state.entries, state.manifests, state.generation
        if next(reversed(entries)) != self.key:
            entries = entries.copy()
            entries.move_to_end(self.key)
            entries = MappingProxyType(entries)
        if self.manifest is not None and manifests.get(self.invocation) != self.manifest:
            # A named root moved: verified reuse checks the current table.
            manifests = MappingProxyType({**manifests, self.invocation: self.manifest})
            generation += 1
        return replace(state, generation=generation, entries=entries, manifests=manifests,
                       hits=state.hits + 1)

    def _miss(self, state, max_entries):
        entries, invocations = state.entries.copy(), state.invocations.copy()
        # Supersede the older successful revision of this invocation.
        for key, invocation in state.invocations.items():
            if invocation == self.invocation:
                entries.pop(key, None)
                invocations.pop(key, None)
        entries[self.key] = self.snapshot
        invocations[self.key] = self.invocation
        while len(entries) > max_entries:
            evicted, _ = entries.popitem(last=False)
            invocations.pop(evicted, None)
        manifests = {**state.manifests, self.invocation: self.manifest}
        live = set(invocations.values())
        manifests = {name: manifest for name, manifest in manifests.items() if name in live}
        return replace(state, generation=state.generation + 1, entries=MappingProxyType(entries),
                       invocations=MappingProxyType(invocations),
                       manifests=MappingProxyType(manifests), misses=state.misses + 1)


@dataclass(frozen=True, slots=True, eq=False)
class SessionRead:
    """One answered request. The caller owns result, a mutable ProgramIR.

    generation is the published generation that holds this answer under key,
    or None when it was not published because the session's content changed
    while the request ran. It equals SemanticSession.generation until any
    later change of content, also of another entry.
    """
    generation: int | None
    key: str
    result: object


class SemanticSession:
    """One single-threaded, bounded session per strict bootstrap interpreter.

    This API returns fully checked target-independent IR. Backend validation is
    still mandatory. Callers must not monkeypatch compiler modules or globals.

    All published state is one immutable _Published value. A request reads the
    version it started with, stages its change privately and publishes it by
    rebinding self._published once. That isolates failed and nested requests;
    it is not a lock, and requests from several threads stay rejected.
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
        # Strict sessions hash the Python executable in full on every check.
        self._verify_executable_hash = bool(verify_executable_hash)
        self._runtime.validate(verify_executable_hash=self._verify_executable_hash)
        _CREATED = True
        self.max_entries = max_entries
        self._published = _Published()
        self._thread = threading.get_ident()

    @property
    def generation(self):
        """Identity of the published content: a miss, clear or close moves it, an ordinary hit does not."""
        return self._published.generation

    @property
    def size(self):
        return len(self._published.entries)

    @property
    def hits(self):
        return self._published.hits

    @property
    def misses(self):
        return self._published.misses

    @property
    def _closed(self):
        return self._published.closed

    @property
    def _entries(self):
        return self._published.entries

    @_entries.setter
    def _entries(self, entries):
        # Fault injection for the publication tests: the compiler never assigns this.
        state = self._published
        self._published = replace(state, generation=state.generation + 1,
                                  entries=MappingProxyType(entries))

    @property
    def _entry_invocations(self):
        return self._published.invocations

    @property
    def _manifests(self):
        return self._published.manifests

    def clear(self):
        self._published = self._published.emptied()

    def close(self):
        self._published = self._published.emptied(closed=True)

    def _publish(self, base, staged):
        """Publish what a request that read base staged; return the generation holding it.

        A change of content since base (a clear, or a request nested in this
        one) is never overwritten or undone. The answer is still correct, as it
        was validated against the sources, so it is only counted.
        """
        state = self._published
        if state.closed:
            raise CompilerDrift('Semantic session is closed or invalidated')
        if state.generation != base.generation:
            self._published = staged.counted(state)
            return base.generation if staged.snapshot is None else None
        # Built completely before the one assignment that makes it visible.
        following = staged.onto(state, self.max_entries)
        self._published = following
        return following.generation

    def _validate(self, *, _check_compiler=True):
        if self._published.closed:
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
        return self.read(entry).result

    def read(self, entry):
        """compile(), together with the identity of the generation that holds the answer."""
        self._validate()
        base = self._published  # Every lookup of this request reads this one version.
        from crank_lang.tooling.compiler_profile import phase
        dep = self._runtime.dependencies
        invocation = str(Path(entry).absolute())
        resolved = str(Path(invocation).resolve())
        if self._reuse_verified_discovery:
            answer = self._verified_reuse(base, invocation, resolved)
            if answer is not None:
                return answer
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
            published = base.entries.get(key)
            if published is not None and published.serves(before.collections):
                with phase('semantic session hit return copy'):
                    result = published.thaw_at(before.collections)
                self._validate()
                with phase('semantic session dependency manifest'):
                    after = dep._manifest_for_loader(loader, invocation, resolved, self._runtime.identity,
                                                     _check_compiler=False)
                if after != before:
                    raise dep.DependencyChanged('Dependencies changed during snapshot copying')
                self._validate()
                with phase('semantic session publication'):
                    generation = self._publish(base, _Staged(
                        key, invocation, manifest=after if before.collections else None))
                return SessionRead(generation, key, result)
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
                # Only now that the new snapshot and the post-lowering
                # dependency check both succeeded may it replace a revision.
                generation = self._publish(base, _Staged(key, invocation, snapshot, after))
            return SessionRead(generation, key, result)
        except CompilerDrift:
            self.close()
            raise
        except BaseException:
            # Even a failed compilation cannot hide implementation drift.
            self._validate()
            raise

    def _verified_reuse(self, base, invocation, resolved):
        """Return base's stored IR when its recorded manifest still holds, else None."""
        from crank_lang.tooling.compiler_profile import phase
        manifest = base.manifests.get(invocation)
        if manifest is None:
            return None
        key = manifest.key
        published = base.entries.get(key)
        if published is None:
            return None
        dep = self._runtime.dependencies
        with phase('semantic session manifest verification'):
            if not dep.manifest_still_holds(manifest, resolved):
                return None
        with phase('semantic session hit return copy'):
            result = published.thaw_at(manifest.collections)
        self._validate()
        with phase('semantic session manifest verification'):
            if not dep.manifest_still_holds(manifest, resolved):
                return None  # Changed while copying: fall back to discovery.
        with phase('semantic session publication'):
            generation = self._publish(base, _Staged(key, invocation))
        return SessionRead(generation, key, result)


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
