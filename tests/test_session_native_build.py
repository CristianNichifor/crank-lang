"""Session-owned native builds: reuse must preserve the ordinary build contract."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SessionNativeBuildTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "client.py"
            script.write_text("from pathlib import Path\n"
                              "from crank_lang.backends.c.native_build import COFF, host_target\n"
                              "program = host_target().program_name\n"
                              "root = Path(__file__).resolve().parent\n" + textwrap.dedent(body))
            result = subprocess.run(
                [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"), str(script)],
                capture_output=True, text=True, timeout=180)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_consecutive_native_builds_match_fresh_and_reuse_bodies_and_objects(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.ir.ir import lower
            from crank_lang.backends.c.backend import build as fresh_build
            import subprocess

            source = root / 'main.crk'
            cached_out = root / 'cached'
            fresh_out = root / 'fresh'
            original = ('fn leaf(x:i32)->i32 { return x+1 }\\n'
                        'fn other(x:i32)->i32 { return x+2 }\\n'
                        'fn main()->i32 { return leaf(40) }')
            source.write_text(original)

            def fresh():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(source)
                assert not diagnostics
                # Session bodies outlive line shifts, so they carry no trap sites.
                fresh_build(lower(checker, stable_bindings=True), fresh_out,
                            target='native', native_artifact='exe', trap_reports=False)
                return {name: (fresh_out / name).read_bytes() for name in (
                    'module.c', 'module.h', 'module.json', 'module.ir.json',
                    'module.layouts.json')}

            def compare(result):
                actual = {name: (cached_out / name).read_bytes() for name in (
                    'module.c', 'module.h', 'module.json', 'module.ir.json',
                    'module.layouts.json')}
                assert actual == fresh()
                assert b"crank_set_test_hits" not in actual["module.c"]
                assert result.manifest == __import__('json').loads(
                    (cached_out / 'module.json').read_text())

            session = CEmissionSession()
            cold = session.build(source, cached_out, native_artifact='exe')
            assert cold.body_hits == 0
            assert cold.eligible_bodies_emitted > 0
            assert cold.native_objects_reused == 0
            compare(cold)
            assert subprocess.run([cached_out / program]).returncode == 41

            # The returned manifest is caller-owned; changing it cannot alter a
            # subsequent artifact, emission cache entry, or build result.
            cold.manifest.clear()
            unchanged = session.build(source, cached_out, native_artifact='exe')
            assert unchanged.body_hits > 0
            assert unchanged.native_objects_reused > 0
            compare(unchanged)
            assert subprocess.run([cached_out / program]).returncode == 41

            source.write_text(original.replace('return x+1', 'return x+2'))
            edited = session.build(source, cached_out, native_artifact='exe')
            assert edited.body_hits > 0
            assert edited.eligible_bodies_emitted > 0
            assert edited.native_objects_reused > 0
            compare(edited)
            assert subprocess.run([cached_out / program]).returncode == 42
            session.close()
        ''')

    def test_each_build_writes_the_facts_of_its_sources_runtime_and_files(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.backends.c.native_build import digest_file
            import json

            source = root / 'main.crk'
            output = root / 'out'
            source.write_text('fn main()->i32 { return 7 }')
            session = CEmissionSession()

            def facts(result):
                assert output / 'build.json' in result.artifacts
                found = json.loads((output / 'build.json').read_text())
                assert found['inputs']['main.crk'] == digest_file(source), found['inputs']
                assert 'runtime:c_runtime.h' in found['inputs'], found['inputs']
                for name in (program, 'module.c', 'module.ir.json'):
                    assert found['outputs'][name] == digest_file(output / name), name
                if host_target() == COFF:
                    assert found["outputs"]["program.pdb"] == digest_file(output / "program.pdb")
                assert str(root) not in (output / 'build.json').read_text()
                assert str(root) not in (output / 'module.ir.json').read_text()
                return found

            first = facts(session.build(source, output, native_artifact='exe', build_facts=True))
            source.write_text('fn main()->i32 { return 8 }')
            second = facts(session.build(source, output, native_artifact='exe', build_facts=True))
            session.build(source, output, native_artifact='exe')
            assert not (output / 'build.json').exists()  # a debug build asks for none
            assert first['inputs']['main.crk'] != second['inputs']['main.crk']
            assert first['outputs'][program] != second['outputs'][program]
            assert first['compile'] == second['compile']
        ''')

    def test_builds_match_fresh_when_an_edit_switches_the_arena_runtime(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.ir.ir import lower
            from crank_lang.backends.c.backend import CBackend, build as fresh_build
            import shutil, subprocess

            source = root / 'main.crk'
            cached_out = root / 'cached'
            fresh_out = root / 'fresh'
            scalar = ('fn leaf(x:i32)->i32 { return x+STEP }\\n'
                      'fn other(x:i32)->i32 { return x*2 }\\n')
            space = ('import "base:mem"\\n'
                     'fn kept(owner: mut Allocator, count:usize)->usize {\\n'
                     '    let data = buffer.reserve(u8, mut owner, count) catch return 0\\n'
                     '    return buffer.capacity(data)\\n'
                     '}\\n'
                     'fn tried(count:usize)->mem.ArenaError!usize {\\n'
                     '    mut heap = system_allocator()\\n'
                     '    mut owner = try arena(mut heap, 64)\\n'
                     '    return kept(mut owner, count)\\n'
                     '}\\n'
                     'fn reserved(count:usize)->usize { return tried(count) catch 0 }\\n')
            plain = scalar + 'fn main() { print(leaf(40), other(4)) }\\n'
            unreached = space + scalar + 'fn main() { print(leaf(40), other(4)) }\\n'
            reached = space + scalar + 'fn main() { print(leaf(40), other(4), reserved(8)) }\\n'

            def checked():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(source)
                assert not diagnostics, diagnostics
                return lower(checker, stable_bindings=True)

            def units(output):
                # The unit names cover the output folder, so compare what they hold.
                return {path.read_bytes() for path in (output / '.native-cache').iterdir()
                        if path.suffix in ('.c', '.h')}

            session = CEmissionSession()

            def build(text, step):
                source.write_text(text.replace('STEP', str(step)))
                result = session.build(source, cached_out, native_artifact='exe')
                shutil.rmtree(fresh_out, ignore_errors=True)
                # Session bodies outlive line shifts, so they carry no trap sites.
                fresh_build(checked(), fresh_out, target='native', native_artifact='exe',
                            trap_reports=False)
                for name in ('module.c', 'module.h', 'module.json', 'module.ir.json',
                             'module.layouts.json'):
                    assert ((cached_out / name).read_bytes()
                            == (fresh_out / name).read_bytes()), (text, step, name)
                assert units(fresh_out) and units(fresh_out) <= units(cached_out), (text, step)
                ran = [subprocess.run([output / program], capture_output=True, check=True).stdout
                       for output in (cached_out, fresh_out)]
                assert ran[0] == ran[1] and ran[0].split()[0] == str(40 + step).encode(), ran
                backend = CBackend(checked())
                backend.generate()
                return backend.arena_enabled, result.body_hits, result.eligible_bodies_emitted

            # A runtime switch emits every body again; an edit under one plain
            # runtime emits only the edited body. The arena runtime reuses none.
            assert build(plain, 1) == (False, 0, 2)
            assert build(plain, 2) == (False, 1, 1)
            assert build(reached, 2) == (True, 0, 0)
            assert build(reached, 3) == (True, 0, 0)
            assert build(unreached, 3) == (False, 0, 2)
            assert build(unreached, 4) == (False, 1, 1)
            assert build(reached, 4) == (True, 0, 0)
            assert build(plain, 4) == (False, 0, 2)
            assert build(plain, 5) == (False, 1, 1)
            session.close()
        ''')

    def test_native_executable_and_shared_variants_and_rejections(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from pathlib import Path
            import json

            source = root / 'main.crk'
            source.write_text('export fn answer()->i32 { return 42 }\\n'
                              'fn main()->i32 { return answer() }')
            session = CEmissionSession()
            exe = session.build(source, root / 'exe', native_artifact='exe')
            assert (root / 'exe' / program).is_file()
            assert not (root / 'exe' / 'module.so').exists()
            shared = session.build(source, root / 'shared', native_artifact='shared')
            assert (root / 'shared' / 'module.so').is_file()
            assert not (root / 'shared' / program).exists()
            both = session.build(source, root / 'both', native_artifact='both')
            assert (root / 'both' / program).is_file()
            assert (root / 'both' / 'module.so').is_file()
            for result, output in ((exe, root / 'exe'), (shared, root / 'shared'),
                                   (both, root / 'both')):
                assert result.manifest == json.loads((output / 'module.json').read_text())
                if host_target() == COFF:
                    for image in (output / program, output / 'module.so'):
                        pdb = image.with_suffix('.pdb')
                        assert (pdb in result.artifacts) == image.exists()
                        assert pdb.is_file() == image.exists()

            for options in ({}, {'native_artifact': None},
                            {'native_artifact': 'invalid'},
                            {'native_artifact': 'exe', 'target': 'wasm'},
                            {'native_artifact': 'exe', 'profile': 'freestanding'},
                            {'native_artifact': 'exe', 'native_lto': 'invalid'},
                            {'native_artifact': 'exe', 'target_cpu': 'native'},
                            {'native_artifact': 'exe', 'optimize': True, 'target_cpu': '-O0'}):
                try:
                    session.build(source, root / 'rejected', **options)
                except (TypeError, ValueError):
                    pass
                else:
                    raise AssertionError(f'unsupported native build options accepted: {options}')
            import platform
            cpu = 'x86-64' if platform.machine() in {'x86_64', 'AMD64'} else 'generic'
            portable = session.build(source, root / 'portable', native_artifact='exe', optimize=True)
            tuned = session.build(source, root / 'tuned', native_artifact='exe', optimize=True,
                                  target_cpu=cpu)
            objects = [{p.name for p in (root / name / '.native-cache').glob('*.o')}
                       for name in ('portable', 'tuned')]
            assert all(objects) and not set.intersection(*objects), objects
            assert (root / 'tuned' / program).is_file()
            session.close()
        ''')

    def test_build_omits_checked_images_without_breaking_compile_snapshot_identity(self):
        self.client('''
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.ir.immutable_ir import _ImageBuilder, freeze_function
            from unittest.mock import patch

            source = root / 'main.crk'
            source.write_text('fn main()->i32 { return 1 }')
            output = root / 'output'
            session = CEmissionSession()

            def shape(snapshot):
                return snapshot.root, snapshot.binding_info, snapshot.summary_context, snapshot.graph

            with patch.object(_ImageBuilder, 'capture', wraps=_ImageBuilder.capture) as captures:
                cold = session.build(source, output, native_artifact='exe')
                assert cold.body_hits == 0 and cold.eligible_bodies_emitted == 1
                # The lowered replay image still exists, but no final image.
                assert [len(call.args) for call in captures.call_args_list] == [1]
                captures.reset_mock()
                warm = session.build(source, output, native_artifact='exe')
                assert warm.body_hits == 1 and warm.eligible_bodies_emitted == 0
                emitted = session.emit(source)
                assert emitted.body_hits == 1 and emitted.eligible_bodies_emitted == 0
                assert emitted.source == (output / 'module.c').read_text()
                captures.assert_not_called()

            previous_entries = session._functions._entries
            previous_bodies = session._bodies
            with patch.object(CBackend, 'generate', side_effect=RuntimeError('emission failed')):
                try:
                    session.compile(source)
                except RuntimeError as error:
                    assert str(error) == 'emission failed'
                else:
                    raise AssertionError('staged snapshot upgrade did not fail')
            assert session._functions._entries is previous_entries
            assert session._bodies is previous_bodies

            first = session.compile(source)
            # emit upgraded the replay image to an immutable scalar shape.
            # Inspecting recompiles it fresh, then reuses the validated C body.
            assert first.body_hits == 1
            assert first.compilation.lowered_body_hits == 0
            assert first.compilation.source_body_skips == 0
            # Its concrete recheck is carried from the committed emit request.
            assert first.compilation.body_checks == 0
            assert first.compilation.ownership_checks == 0
            assert first.compilation.snapshot_hits == 0
            assert first.compilation.snapshots_built == 1
            expected = freeze_function(first.ir, 'main')
            first.ir.functions['main'].attrs.clear()
            first.ir.binding_info.clear()

            built = session.build(source, output, native_artifact='exe')
            assert built.body_hits == 1
            second = session.compile(source)
            assert second.body_hits == second.compilation.snapshot_hits == 1
            assert second.compilation.snapshots_built == 0
            assert second.compilation.snapshot('main') is first.compilation.snapshot('main')
            assert shape(second.compilation.snapshot('main')) == shape(expected)

            source.write_text('fn main()->i32 { return 2 }')
            with patch.object(_ImageBuilder, 'capture', wraps=_ImageBuilder.capture) as captures:
                edited = session.build(source, output, native_artifact='exe')
                assert edited.body_hits == 0 and edited.eligible_bodies_emitted == 1
                assert [len(call.args) for call in captures.call_args_list] == [1]
            third = session.compile(source)
            assert third.body_hits == 1 and third.compilation.snapshots_built == 1
            revised = shape(third.compilation.snapshot('main'))
            assert revised == shape(freeze_function(third.ir, 'main'))
            assert revised != shape(expected)
            session.close()
        ''')

    def test_emission_and_link_failures_preserve_published_outputs_and_body_cache(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.backends.c.backend import CBackend
            from unittest.mock import patch
            from crank_lang.backends.c import backend

            source = root / 'main.crk'
            original = ('fn leaf(x:i32)->i32 { return x+1 }\\n'
                        'fn other(x:i32)->i32 { return x+2 }\\n'
                        'fn main()->i32 { return leaf(1)+other(2) }')
            source.write_text(original)
            output = root / 'output'
            session = CEmissionSession()
            first = session.build(source, output, native_artifact='exe')
            def files():
                return {path.relative_to(output).as_posix(): path.read_bytes()
                        for path in output.rglob('*') if path.is_file()}
            previous_files = files()
            previous_bodies = dict(session._bodies)
            previous_functions = session._functions._entries

            source.write_text(original.replace('return x+1', 'return x+9'))
            with patch.object(CBackend, 'generate', side_effect=RuntimeError('emission failed')):
                try:
                    session.build(source, output, native_artifact='exe')
                except RuntimeError as error:
                    assert str(error) == 'emission failed'
                else:
                    raise AssertionError('injected emission failure was ignored')
            assert session._bodies == previous_bodies
            assert session._functions._entries is previous_functions
            assert files() == previous_files

            real_run = backend.compiler_process.run
            def fail_program_link(command, *args, **kwargs):
                if '-o' in command and any(
                        Path(arg).name == program for arg in command):
                    raise RuntimeError('link failed')
                return real_run(command, *args, **kwargs)
            with patch.object(backend.compiler_process, 'run', side_effect=fail_program_link):
                try:
                    session.build(source, output, native_artifact='exe')
                except RuntimeError as error:
                    assert str(error) == 'link failed'
                else:
                    raise AssertionError('injected link failure was ignored')
            assert session._bodies == previous_bodies
            assert session._functions._entries is previous_functions
            assert files() == previous_files

            recovered = session.build(source, output, native_artifact='exe')
            assert recovered.body_hits > 0
            assert recovered.eligible_bodies_emitted > 0
            session.close()
        ''')

    def test_source_drift_before_publication_preserves_previous_build(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from unittest.mock import patch
            from crank_lang.backends.c import backend

            source = root / 'main.crk'
            source.write_text('fn main()->i32 { return 1 }')
            output = root / 'output'
            session = CEmissionSession()
            session.build(source, output, native_artifact='exe')
            previous_entries = session._functions._entries
            previous_bodies = session._bodies
            previous = {path.relative_to(output).as_posix(): path.read_bytes()
                        for path in output.rglob('*') if path.is_file()}
            original_build = backend._build_artifacts
            def drift_after_artifacts(*args, **kwargs):
                result = original_build(*args, **kwargs)
                source.write_text('fn main()->i32 { return 2 }')
                return result
            with patch.object(backend, '_build_artifacts', side_effect=drift_after_artifacts):
                try:
                    session.build(source, output, native_artifact='exe')
                except ValueError as error:
                    assert 'Source changed during build' in str(error)
                else:
                    raise AssertionError('source drift before publication was ignored')
            assert {path.relative_to(output).as_posix(): path.read_bytes()
                    for path in output.rglob('*') if path.is_file()} == previous
            assert session._functions._entries is previous_entries
            assert session._bodies is previous_bodies
            session.close()
        ''')

    def test_imported_source_drift_before_publication_preserves_previous_build(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from unittest.mock import patch
            from crank_lang.backends.c import backend

            dependency = root / 'dep.crk'
            source = root / 'main.crk'
            dependency_text = 'export fn leaf(x:i32)->i32 { return x+1 }'
            dependency.write_text(dependency_text)
            source.write_text('import dep.{leaf}\\nfn main()->i32 { return leaf(40) }')
            output = root / 'output'
            session = CEmissionSession()
            session.build(source, output, native_artifact='exe')
            previous = {path.relative_to(output).as_posix(): path.read_bytes()
                        for path in output.rglob('*') if path.is_file()}
            original_build = backend._build_artifacts
            def drift_dependency_after_artifacts(*args, **kwargs):
                result = original_build(*args, **kwargs)
                dependency.write_text(dependency_text.replace('x+1', 'x+2'))
                return result
            with patch.object(backend, '_build_artifacts',
                              side_effect=drift_dependency_after_artifacts):
                try:
                    session.build(source, output, native_artifact='exe')
                except ValueError as error:
                    assert 'Source changed during build' in str(error)
                else:
                    raise AssertionError('imported source drift before publication was ignored')
            assert {path.relative_to(output).as_posix(): path.read_bytes()
                    for path in output.rglob('*') if path.is_file()} == previous
            session.close()
        ''')

    def test_real_foreign_declaration_is_rejected(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession

            source = root / 'main.crk'
            source.write_text('extern "C" fn foreign_value(x:i32)->i32;\\n'
                              'fn main()->i32 {unsafe {return foreign_value(1)}}')
            session = CEmissionSession()
            try:
                session.build(source, root / 'output', native_artifact='exe')
            except ValueError as error:
                assert 'foreign functions or providers' in str(error)
            else:
                raise AssertionError('native session accepted an actual C declaration')
            assert not (root / 'output').exists()
            session.close()
        ''')


if __name__ == "__main__":
    unittest.main()
