"""Run a client with the compiler pinned to source in an isolated interpreter.

Run: python -I -S crank_lang/incremental/compiler_bootstrap.py client.py [arguments ...]
"""
import hashlib
import importlib.abc
import importlib.util
from pathlib import Path
import runpy
import sys
import threading
from types import MappingProxyType

_ROOT = Path(__file__).resolve().parents[2]
_NAME = 'crank_lang.incremental.compiler_bootstrap'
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
        self.session_created = False
        self.bootstrap = sys.modules[_NAME]
        existing = set(self.sources).intersection(sys.modules) - {_NAME}
        if existing:
            raise CompilerDrift('Compiler modules already imported: ' + ', '.join(sorted(existing)))
        sys.meta_path.insert(0, self)
        try:
            from crank_lang.incremental import semantic_dependencies
            self.dependencies = semantic_dependencies
            self.identity = semantic_dependencies._compiler_identity()
            # Reuse the loader's immutable bytes, without a second source copy.
            self._source_pins = MappingProxyType({
                path.relative_to(_ROOT).as_posix(): (source, hashlib.sha256(source).hexdigest())
                for path, source in self.sources.values()
            })
            expected = tuple((name, digest) for name, (_, digest) in self._source_pins.items())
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
        from crank_lang.support.compiler_profile import phase
        with phase('semantic session runtime identity'):
            try:
                valid = (sys.meta_path[0] is self
                         and sys.modules.get(_NAME) is self.bootstrap
                         and (not _check_compiler or
                              self.dependencies._compiler_identity(
                                  verify_executable_hash=verify_executable_hash,
                                  source_pins=self._source_pins) == self.identity)
                         and all(sys.modules.get(name) is module and
                                 isinstance(module.__loader__, _PinnedLoader) and
                                 module.__loader__.runtime is self
                                 for name, module in self.modules.items()))
            except Exception as error:
                raise CompilerDrift('Compiler runtime identity cannot be verified') from error
            if not valid:
                raise CompilerDrift('Compiler runtime identity changed')


def require_runtime(message='Use the strict source bootstrap before compiler imports'):
    """Return the runtime established by the strict launcher."""
    if _RUNTIME is None:
        raise CompilerDrift(message)
    return _RUNTIME


class _SessionGuard:
    """One cache owner per pinned interpreter, even after invalidation.

    Function replay needs the same ownership and identity checks as semantic
    replay without allocating a whole-program snapshot cache. SemanticSession
    keeps its closed flag and close operation in its publication transaction.
    """
    _closed = False

    def __init__(self, *, verify_executable_hash):
        self._runtime = require_runtime()
        if self._runtime.session_created:
            raise RuntimeError('Only one semantic session is supported per interpreter')
        self._verify_executable_hash = bool(verify_executable_hash)
        self._runtime.validate(verify_executable_hash=self._verify_executable_hash)
        self._runtime.session_created = True
        self._thread = threading.get_ident()

    def close(self):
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


def _main():
    global _RUNTIME
    if not sys.flags.isolated or not sys.flags.no_site or len(sys.argv) < 2:
        raise SystemExit('Usage: python -I -S compiler_bootstrap.py client.py [arguments ...]')
    if _NAME in sys.modules:
        raise CompilerDrift(f'Compiler modules already imported: {_NAME}')
    sys.modules[_NAME] = sys.modules[__name__]
    # Clients may use programs under tools/; crank_lang itself is always pinned.
    sys.path.append(str(_ROOT))
    _RUNTIME = _PinnedRuntime()
    client = str(Path(sys.argv[1]).resolve())
    sys.argv = [client, *sys.argv[2:]]
    runpy.run_path(client, run_name='__main__')


if __name__ == '__main__':
    _main()
