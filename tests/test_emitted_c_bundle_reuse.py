"""Whole-bundle reuse for unchanged CEmissionSession.emit requests."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FIXTURE = ROOT / "tests" / "fixtures" / "session_aggregates"


MOVED_ROOT = '''
from pathlib import Path
from crank_lang.backends.c.emitted_c import CEmissionSession

root = Path(__file__).parent
for name, value in (('one', 1), ('two', 2)):
    (root / name).mkdir()
    (root / name / 'lib.crk').write_text(f'pub fn value() -> i32 {{ return {value} }}')
config, entry = root / 'crank.toml', root / 'main.crk'
entry.write_text('import "lib:lib"\\nfn main() { print(lib.value()) }')
session = CEmissionSession()
seen = []
for name in ('one', 'two', 'two'):
    config.write_text(f'[collections]\\nlib = "{name}"\\n')
    emission = session.emit(entry)
    seen.append((emission.bundle_reused, emission.source))
assert [reused for reused, _ in seen] == [False, False, True], seen
assert seen[0][1] != seen[1][1]
'''


def bootstrap(script, timeout=300):
    return subprocess.run(
        [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/semantic_session.py"), str(script)],
        capture_output=True, text=True, timeout=timeout)


PRELUDE = '''
from pathlib import Path
import shutil
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.frontend import modules

root = Path(__file__).parent
project = root / 'project'
shutil.copytree(fixture, project)
entry = project / 'main.crk'


def bundle(result):
    return (result.source, result.manifest, result.native_header,
            tuple(result.native_modules.items()), result.native_entry)


def fresh(path=entry, profile='hosted'):
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    if diagnostics:
        first = diagnostics[0]
        raise Fault(first.code, first.message, first.token, first.hint)
    backend = CBackend(lower(checker, stable_bindings=True), profile=profile)
    source, manifest = backend.generate()
    return (source, manifest, backend.native_header,
            tuple(backend.native_modules.items()), backend.native_entry)


def diagnostic(operation):
    try:
        operation()
    except Fault as error:
        found = error.diagnostic
        return (found.code, found.message, found.token.file, found.token.start)
    raise AssertionError('invalid program was accepted')


def replace(name, old, new):
    path = project / name
    text = path.read_text()
    assert text.count(old) == 1, (name, old)
    path.write_text(text.replace(old, new))
'''


class BundleReuseTests(unittest.TestCase):
    def run_client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "client.py"
            script.write_text(f"fixture = {str(FIXTURE)!r}\n" + PRELUDE + textwrap.dedent(body))
            result = bootstrap(script)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_unchanged_inputs_return_the_bundle_and_every_edit_invalidates_it(self):
        self.run_client('''
            replace('main.crk', 'import worker.{make, score}',
                    'import worker.{make, score}\\nimport core.shapes.{array_sum}')
            replace('main.crk', 'scalar_adjust(record.id)',
                    'scalar_adjust(record.id) + array_sum(2, [2]i32 {1, 2})')
            session = CEmissionSession()
            previous = None

            def miss(different=True):
                global previous
                result = session.emit(entry)
                assert not result.bundle_reused
                assert bundle(result) == fresh()
                if different:
                    assert bundle(result) != previous
                previous = bundle(result)
                return result

            def hit():
                def no_parse(*arguments, **options):
                    raise AssertionError('an unchanged request parsed a module')
                with patch.object(modules, '_parse_module', no_parse):
                    result = session.emit(entry)
                assert result.bundle_reused
                assert result.eligible_bodies_emitted == 0
                assert bundle(result) == previous == fresh()
                return result

            cold = miss()
            assert cold.eligible_bodies_emitted > 0
            warm = hit()
            assert warm.body_hits == cold.eligible_bodies_emitted
            # A caller may edit its own result without reaching the session.
            warm.manifest.clear()
            warm.native_modules.clear()
            hit()

            # The emission profile and the entry path are part of the request.
            other = session.emit(entry, profile='freestanding')
            assert not other.bundle_reused and bundle(other) == fresh(profile='freestanding')
            again = session.emit(entry, profile='freestanding')
            assert again.bundle_reused and bundle(again) == bundle(other)
            miss(different=False)
            copy = project / 'copy.crk'
            copy.write_text(entry.read_text())
            moved = session.emit(copy)
            assert not moved.bundle_reused and bundle(moved) == fresh(copy)
            miss(different=False)
            hit()

            edits = {
                'aggregate leaf body': [('model.crk', 'State.Idle { return record.id }',
                                         'State.Idle { return record.id + 1 }')],
                'interface': [('worker.crk', 'export fn score(record: Record) -> i32 {',
                               'export fn score(record: Record, bias: i32) -> i32 {'),
                              ('worker.crk', 'inspect(record) + record.weight',
                               'inspect(record) + record.weight + bias'),
                              ('main.crk', 'score(record)', 'score(record, 3)')],
                'layout': [('model.crk', '    id: i32,\\n    weight: i32,\\n    state: State',
                            '    weight: i32,\\n    state: State,\\n    id: i32')],
                'generic body': [('scalar.crk', '    let copy = value\\n    return copy',
                                  '    return value')],
                'inferred effect': [('model.crk', 'State.Ready(value) { return record.id + value }',
                                     'State.Ready(value) { print(value); return record.id + value }')],
            }
            for name, replacements in edits.items():
                for replacement in replacements:
                    replace(*replacement)
                miss()
                hit()

            # A comment moves no declaration, yet it is a different input.
            replace('scalar.crk', 'export fn identity', '// provenance\\nexport fn identity')
            miss(different=False)
            hit()

            # A new local file ahead of the builtin changes a negative probe.
            shadow = project / 'core' / 'shapes.crk'
            shadow.parent.mkdir()
            shadow.write_text((Path(modules.__file__).parents[2] / 'core' / 'shapes.crk')
                              .read_text().replace('result += value', 'result += value + 1'))
            miss()
            hit()
            shadow.unlink()
            miss()
            hit()

            # A failed request publishes nothing and keeps the last success.
            good = (project / 'worker.crk').read_text()
            replace('worker.crk', 'identity(i32, seed + 2)', 'identity(i32, "invalid")')
            assert diagnostic(lambda: session.emit(entry)) == diagnostic(fresh)
            (project / 'worker.crk').write_text(good)
            hit()
            (project / 'scalar.crk').rename(project / 'scalar.away')
            assert diagnostic(lambda: session.emit(entry)) == diagnostic(fresh)
            (project / 'scalar.away').rename(project / 'scalar.crk')
            hit()

            # Runtime headers the backend reads are inputs, too.
            from crank_lang.backends.c import emitted_c
            recorded = emitted_c._backend_data()
            with patch.object(emitted_c, '_backend_data',
                              return_value=recorded + (('new.h', ''),)):
                miss(different=False)
            miss(different=False)
            hit()

            # Requests that publish other function entries drop the bundle.
            session.compile(entry)
            miss(different=False)
            hit()

            # A changed compiler closes the session instead of answering.
            from crank_lang.incremental.semantic_session import CompilerDrift
            dependencies = session._functions._guard._runtime.dependencies
            with patch.object(dependencies, '_compiler_identity', return_value=object()):
                try:
                    session.emit(entry)
                except CompilerDrift:
                    pass
                else:
                    raise AssertionError('a drifted compiler returned a retained bundle')
            assert session._bundle is None
            try:
                session.emit(entry)
            except CompilerDrift:
                pass
            else:
                raise AssertionError('an invalidated session accepted a request')
        ''')

    def test_opt_out_session_keeps_per_function_requests(self):
        self.run_client('''
            for value in (1, None, 'yes'):
                try:
                    CEmissionSession(reuse_unchanged_bundle=value)
                except TypeError:
                    pass
                else:
                    raise AssertionError('a non-boolean option was accepted')
            session = CEmissionSession(reuse_unchanged_bundle=False)
            cold = session.emit(entry)
            parsed = []
            parse = modules._parse_module

            def observe(*arguments, **options):
                parsed.append(arguments[0])
                return parse(*arguments, **options)
            with patch.object(modules, '_parse_module', observe):
                warm = session.emit(entry)
            assert not cold.bundle_reused and not warm.bundle_reused
            assert session._bundle is None
            # A full per-function request whose four sources all hit the
            # session parse cache instead of being re-parsed.
            assert parsed == [], parsed
            assert session._functions._parse_cache.hits == 4
            assert bundle(warm) == bundle(cold) == fresh()
            session.close()
        ''')

    def test_compile_and_build_never_answer_from_the_bundle(self):
        self.run_client('''
            session = CEmissionSession()
            session.emit(entry)
            assert session._bundle is not None
            compiled = session.compile(entry)
            assert not hasattr(compiled, 'bundle_reused') and session._bundle is None
            assert bundle(compiled) == fresh()
            session.close()
        ''')

    def test_strict_and_stat_guarded_identity_still_run_on_a_hit(self):
        self.run_client('''
            import os
            from crank_lang.incremental import semantic_dependencies
            os.environ.pop(semantic_dependencies.STRICT_REHASH_ENV, None)

            def digests(session):
                with patch.object(semantic_dependencies, 'file_digest',
                                  wraps=semantic_dependencies.file_digest) as digest, \\
                     patch.object(semantic_dependencies, '_compiler_identity',
                                  wraps=semantic_dependencies._compiler_identity) as identity:
                    result = session.emit(entry)
                assert result.bundle_reused
                assert bundle(result) == fresh()
                return identity.call_count, digest.call_count

            strict = CEmissionSession(verify_executable_hash=True)
            strict.emit(entry)
            # Strict sessions hash the whole interpreter on every hit.
            assert digests(strict) == (1, 1)
            strict.close()
        ''')

    def test_environment_strict_rehash_and_metadata_changes_rehash_on_a_hit(self):
        self.run_client('''
            import os
            from crank_lang.incremental import semantic_dependencies
            os.environ.pop(semantic_dependencies.STRICT_REHASH_ENV, None)
            session = CEmissionSession()
            session.emit(entry)

            def digests(stat=os.stat, fstat=os.fstat):
                with patch.object(semantic_dependencies, 'file_digest',
                                  wraps=semantic_dependencies.file_digest) as digest, \\
                     patch.object(semantic_dependencies.os, 'stat', stat), \\
                     patch.object(semantic_dependencies.os, 'fstat', fstat):
                    result = session.emit(entry)
                assert result.bundle_reused and bundle(result) == fresh()
                return digest.call_count

            # Unchanged executable metadata reuses the stat-guarded digest.
            assert digests() == 0
            os.environ[semantic_dependencies.STRICT_REHASH_ENV] = '1'
            assert digests() == 1
            del os.environ[semantic_dependencies.STRICT_REHASH_ENV]

            class retouched:
                def __init__(self, status):
                    self.status = status
                    self.st_ctime_ns = status.st_ctime_ns + 1
                def __getattr__(self, name):
                    return getattr(self.status, name)
            real_stat, real_fstat = os.stat, os.fstat
            assert digests(lambda *a, **k: retouched(real_stat(*a, **k)),
                           lambda *a: retouched(real_fstat(*a))) == 1
            session.close()
        ''')

    def test_a_moved_collection_root_is_a_miss(self):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / 'client.py'
            script.write_text(MOVED_ROOT)
            done = bootstrap(script)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_backend_data_covers_every_header_the_backend_reads(self):
        import re
        from crank_lang.backends.c import emitted_c
        names = set(re.findall(r'"runtime/c/([\w.]+\.h)"\)\.read_text',
                               (ROOT / "crank_lang/backends/c/backend.py").read_text()))
        names.discard('module.imports.h')  # generated beside the output, not backend data
        self.assertTrue(names)
        self.assertLessEqual(names, {name for name, _ in emitted_c._backend_data()})


if __name__ == "__main__":
    unittest.main()
