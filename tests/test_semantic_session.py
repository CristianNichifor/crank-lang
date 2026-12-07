"""Whole-program reuse contracts run through the source-only bootstrap."""
import os
from pathlib import Path
import py_compile
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SemanticSessionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def client(self, body, compiler=ROOT):
        script = self.root / 'client.py'
        script.write_text('from pathlib import Path\nfrom semantic_session import SemanticSession, CompilerDrift\n'
                          'root = Path(__file__).parent\n' + textwrap.dedent(body))
        result = subprocess.run([sys.executable, '-I', '-S', str(compiler / 'semantic_session.py'), str(script)],
                                capture_output=True, text=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def compiler_copy(self):
        compiler = self.root / 'compiler'
        compiler.mkdir()
        for path in ROOT.glob('*.py'):
            shutil.copyfile(path, compiler / path.name)
        return compiler

    def test_hit_skips_all_semantic_passes_and_preserves_owned_graph(self):
        self.client('''
            from compiler_profile import CompilerProfiler
            from modules import compile_path
            from ir import lower
            path = root / 'main.uni'
            path.write_text('type Box(comptime T:Type){value:T}\\n'
                            'fn get(comptime T:Type,b:Box(T))->T{return b.value}\\n'
                            'fn main()->i32{return get(i32,Box(i32){value:7})}')
            session = SemanticSession()
            with CompilerProfiler() as cold:
                first = session.compile(path)
            phases = {event['phase'] for event in cold.events}
            assert {'checking', 'specialization checking', 'ownership', 'origins', 'IR verification'} <= phases
            expected = lower(compile_path(path)[1]).dump()
            assert first.dump() == expected
            name = next(iter(first.functions))
            first.functions[name].attrs['poison'] = []
            first.source_inputs.clear()
            first.analysis_stats.clear()
            first.binding_info.clear()
            first.program.attrs['poison'] = True
            with CompilerProfiler() as warm:
                second = session.compile(path)
            assert second.dump() == expected
            assert 'resolution' in {event['phase'] for event in warm.events}
            assert not ({'checking', 'specialization checking', 'ownership', 'origins', 'IR verification'} &
                        {event['phase'] for event in warm.events})
            assert second.source_inputs and second.binding_info
            assert 'poison' not in second.program.attrs
            assert next(n for n in second.program.children if n.kind == 'fn' and n.value == name) is second.functions[name]
            assert (session.hits, session.misses, session.size) == (1, 1, 1)
        ''')

    def test_bounded_lru_clear_close_and_successful_only_publication(self):
        self.client('''
            from frontend import Fault
            session = SemanticSession(max_entries=2)
            paths = [root / (str(i) + '.uni') for i in range(3)]
            for i, p in enumerate(paths): p.write_text('fn main()->i32{return ' + str(i) + '}')
            session.compile(paths[0]); session.compile(paths[1]); session.compile(paths[0])
            session.compile(paths[2])
            assert session.size == 2
            session.compile(paths[0])
            assert session.hits == 2
            session.compile(paths[1])
            assert session.misses == 4
            paths[1].write_text('fn main()->i32{return true}')
            before = (session.hits, session.misses, session.size)
            for _ in range(2):
                try: session.compile(paths[1])
                except Fault: pass
                else: raise AssertionError('failed result reused')
            assert before == (session.hits, session.misses, session.size)
            session.clear(); assert session.size == 0
            session.compile(paths[0]); assert session.misses == 5
            session.close(); assert session.size == 0
            try: session.compile(paths[0])
            except CompilerDrift: pass
            else: raise AssertionError('closed session used')
        ''')

    def test_private_edits_and_semantic_lifetime_generic_failures_after_hit(self):
        self.client('''
            import os
            from frontend import Fault
            session = SemanticSession()
            entry = root / 'main.uni'; library = root / 'lib.uni'
            entry.write_text('import lib.{value}\\nfn main()->i32{return value()}')
            library.write_text('export fn value()->i32{return helper()} fn helper()->i32{return 1}')
            session.compile(entry); session.compile(entry)
            previous = library.stat()
            library.write_text(library.read_text().replace('return 1', 'return 2'))
            os.utime(library, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            session.compile(entry); assert session.misses == 2
            errors = [
                'fn main()->i32{return true}',
                'fn mod(comptime T:Type,a:T,b:T)->T{return a%b} fn main()->f64{return mod(f64,7.0,3.0)}',
                'fn consume(b:Buffer(u8)){} fn main()->!void {let b=try buffer(u8,1) consume(move b) consume(move b) return}',
                'fn bad()->ref i32 {let value=7 return ref value}',
            ]
            for source in errors:
                entry.write_text(source)
                before = (session.misses, session.size)
                try: session.compile(entry)
                except Fault: pass
                else: raise AssertionError('semantic failure cached or skipped')
                assert before == (session.misses, session.size)
            entry.write_text('import lib.{value}\\nfn main()->i32{return value()}')
            session.compile(entry); assert session.hits == 2
            library.write_text('fn value()->i32{return 2}')
            try: session.compile(entry)
            except Fault as error: assert error.diagnostic.code == 'E204'
            else: raise AssertionError('privacy failure skipped')
        ''')

    def test_new_core_shadow_and_entry_symlink_retarget_miss(self):
        self.client('''
            session = SemanticSession()
            entry = root / 'main.uni'
            entry.write_text('import core.text.{Text}\\nfn main(){}')
            session.compile(entry); session.compile(entry)
            shadow = root / 'core/text.uni'; shadow.parent.mkdir()
            shadow.write_text('export type Text {value:i32}')
            ir = session.compile(entry)
            assert str(shadow) in ir.source_inputs
            assert session.misses == 2
            a = root / 'a.uni'; b = root / 'b.uni'; link = root / 'link.uni'
            a.write_text('fn main(){}'); b.write_text(a.read_text())
            link.symlink_to(a); session.compile(link)
            link.unlink(); link.symlink_to(b); session.compile(link)
            assert session.misses == 4
        ''')

    def test_ordinary_import_and_preloaded_compiler_are_rejected(self):
        code = ('import sys; sys.path.insert(0, ' + repr(str(ROOT)) + '); '
                'from semantic_session import SemanticSession, CompilerDrift; '
                'SemanticSession()')
        result = subprocess.run([sys.executable, '-I', '-S', '-c', code], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('strict source bootstrap', result.stderr)
        code = ('import sys, runpy; sys.path.insert(0, ' + repr(str(ROOT)) + '); import frontend; '
                'sys.argv=[' + repr(str(ROOT / 'semantic_session.py')) + ',"unused.py"]; '
                'runpy.run_path(sys.argv[0],run_name="__main__")')
        result = subprocess.run([sys.executable, '-I', '-S', '-c', code], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already imported', result.stderr)

    def test_lazy_import_ignores_timestamp_valid_stale_bytecode(self):
        compiler = self.compiler_copy()
        path = compiler / 'origins.py'
        source = path.read_bytes()
        path.write_bytes(b'raise RuntimeError("stale bytecode")\n#' + b'x' * (len(source) - 36))
        # Match the original byte length exactly, retaining the stale pyc header.
        path.write_bytes(path.read_bytes()[:len(source)].ljust(len(source), b'x'))
        py_compile.compile(str(path), doraise=True)
        previous = path.stat()
        path.write_bytes(source)
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.client('''
            import sys
            session = SemanticSession()
            assert 'origins' not in sys.modules
            path = root / 'main.uni'; path.write_text('fn main(){}')
            session.compile(path)
            import origins
            assert type(origins.__loader__).__name__ == '_PinnedLoader'
        ''', compiler)

    def test_compiler_drift_permanently_invalidates_even_after_restore(self):
        compiler = self.compiler_copy()
        self.client('''
            import semantic_session
            session = SemanticSession()
            path = root / 'main.uni'; path.write_text('fn main(){}')
            session.compile(path)
            implementation = Path(semantic_session.__file__).parent / 'ir.py'
            source = implementation.read_bytes()
            implementation.write_bytes(source + b'\\n# drift\\n')
            try:
                try: session.compile(path)
                except CompilerDrift: pass
                else: raise AssertionError('compiler drift accepted')
                assert session.size == 0
            finally: implementation.write_bytes(source)
            session.clear()
            try: session.compile(path)
            except CompilerDrift: pass
            else: raise AssertionError('invalidated session repinned')
        ''', compiler)

    def test_source_change_during_hit_copy_returns_no_stale_result(self):
        self.client('''
            import copy
            from unittest.mock import patch
            from ir import ProgramIR
            from semantic_dependencies import DependencyChanged
            session = SemanticSession()
            path = root / 'main.uni'; source = 'fn main()->i32{return 1}'
            path.write_text(source); session.compile(path)
            original = copy.deepcopy
            def mutate(value, *args, **kwargs):
                result = original(value, *args, **kwargs)
                if isinstance(value, ProgramIR):
                    path.write_text('fn main()->i32{return 2}')
                return result
            with patch('copy.deepcopy', side_effect=mutate):
                try: session.compile(path)
                except DependencyChanged: pass
                else: raise AssertionError('stale result returned')
            assert (session.hits, session.misses, session.size) == (0, 1, 1)
            path.write_text(source); session.compile(path)
            assert session.hits == 1
        ''')

    def test_cached_native_source_restrictions_remain_enforced(self):
        self.client('''
            from frontend import Fault, reject_foreign_features
            from resource_profile import prepare_freestanding
            session = SemanticSession()
            path = root / 'main.uni'
            path.write_text('extern "C" fn foreign_value(x:i32)->i32; fn main()->i32{unsafe {return foreign_value(1)}}')
            session.compile(path)
            ir = session.compile(path)
            assert ir.source_native_only_token.file == str(path)
            for validate in (lambda: reject_foreign_features(ir, 'wasm'), lambda: prepare_freestanding(ir)):
                try: validate()
                except Fault as error: assert error.diagnostic.code == 'E212'
                else: raise AssertionError('target restriction lost')
        ''')
