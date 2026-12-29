"""Keep target restrictions authoritative before function replay."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SessionNativeEvidenceTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\nroot = Path(__file__).parent\n' + textwrap.dedent(body))
            result = subprocess.run([sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'),
                                     str(script)], capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_scan_per_request_only_where_a_source_spells_the_evidence(self):
        self.client('''
            from unittest.mock import patch
            from crank_lang.frontend.frontend import native_only_feature_token
            from crank_lang.backends.c.emitted_c import CEmissionSession
            path = root / 'main.crk'
            path.write_text('fn identity(comptime T:Type, x:T)->T { return x }\\n'
                            'fn main()->i32 { return identity(i32, 7) }')
            session = CEmissionSession()
            with patch('crank_lang.incremental.incremental_functions.native_only_feature_token', wraps=native_only_feature_token) as raw:
                with patch('crank_lang.ir.ir.native_only_feature_token', wraps=native_only_feature_token) as checked:
                    cold = session.compile(path)
                    warm = session.compile(path)
                    artifact = session.emit(path)
                    assert warm.body_hits == artifact.body_hits == 1
                    assert cold.source == warm.source == artifact.source
                    checked.assert_not_called()
                    raw.assert_not_called()
                    # The word in a comment is enough to look, once a request.
                    path.write_text(path.read_text() + '\\n// extern')
                    for requests in (1, 2):
                        assert session.compile(path).source == cold.source
                        assert checked.call_count == requests
            # Generic data retains the conservative raw-source observation,
            # made by the loader during rewriting instead of a second walk.
            path.write_text('type Box(comptime T:Type) { value:T }\\nfn main()->i32 { return 7 }')
            with patch('crank_lang.incremental.incremental_functions.native_only_feature_token', wraps=native_only_feature_token) as raw:
                with patch('crank_lang.ir.ir.native_only_feature_token', wraps=native_only_feature_token) as checked:
                    session.compile(path)
                    raw.assert_not_called()
                    checked.assert_not_called()
            session.close()
        ''')

    def test_new_native_evidence_disables_existing_replay_before_lookup(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from tools.bench.benchmark_semantic_session import compile_fresh_stable, canonical_ir_sha256
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.frontend.frontend import Fault, reject_foreign_features
            pure = 'fn main()->i32 { return 7 }\\n'
            additions = (
                'fn hidden(comptime T:Type,x:T,a:mut NativeAllocator)->T { return x }',
                'extern "C" fn external(x:i32)->i32;',
                'extern "C" allocator pool;',
            )
            path = root / 'main.crk'
            session = CEmissionSession()
            for addition in additions:
                session.clear()
                path.write_text(pure)
                session.compile(path)
                assert session.compile(path).body_hits == 1
                path.write_text(pure + addition)
                result = session.compile(path)
                assert result.body_hits == result.compilation.lowered_body_hits == 0
                assert not session._functions._entries
                assert result.compilation.snapshots == ()
                fresh = compile_fresh_stable(path)
                assert canonical_ir_sha256(result.ir) == canonical_ir_sha256(fresh)
                backend = CBackend(fresh)
                assert backend.generate() == (result.source, result.manifest)
                assert backend.native_header == result.native_header
                assert tuple(backend.native_modules.items()) == tuple(result.native_modules.items())
                assert backend.native_entry == result.native_entry
                for ir in (result.ir, fresh):
                    try:
                        reject_foreign_features(ir, 'direct Wasm')
                    except Fault as error:
                        diagnostic = error.diagnostic
                        assert diagnostic.code == 'E212'
                        location = (diagnostic.token.file, diagnostic.token.start, diagnostic.token.end)
                        if ir is result.ir: expected_location = location
                        else: assert location == expected_location
                    else:
                        raise AssertionError('native-only generic or declaration was lost')
            session.close()
        ''')

    def test_raw_evidence_requires_a_native_only_spelling(self):
        from crank_lang.frontend.frontend import may_spell_native_only, native_only_feature_token
        from crank_lang.frontend.modules import ModuleLoader
        sources = (
            'type Box(comptime T:Type) { value:T }\nfn main()->i32 { return 7 }',
            'fn hidden(comptime T:Type,x:T,a:mut NativeAllocator)->T { return x }\nfn main()->i32 { return 7 }',
            'extern "C" fn external(x:i32)->i32;\nfn main()->i32 { return 7 }',
            'extern "C" allocator pool;\nfn main()->i32 { return 7 }',
            'type Box(comptime T:Type) { value:T }\n'
            'fn take(comptime T:Type, a:NativeAllocator)->i32 { return 1 }\nfn main()->i32 { return 7 }',
            'type Box(comptime T:Type) { value:T, a:NativeAllocator }\nfn main()->i32 { return 7 }',
        )
        paths = [ROOT / 'examples' / 'compiler-workload' / 'main.crk',
                 ROOT / 'applications' / 'graph_analyzer' / 'main.crk',
                 *sorted((ROOT / 'examples').glob('*.crk'))]
        found = []
        with tempfile.TemporaryDirectory() as directory:
            for index, source in enumerate(sources):
                path = Path(directory) / f'case{index}.crk'
                path.write_text(source)
                paths.append(path)
            for path in paths:
                loader = ModuleLoader(stable_identities=True)
                program = loader.discover(path)
                evidence = native_only_feature_token(program) is not None
                # The text filter may overapproximate but must never hide evidence.
                if evidence:
                    self.assertTrue(may_spell_native_only(loader.sources.values()), path)
                found.append(evidence)
        self.assertIn(True, found)
        self.assertIn(False, found)

    def test_each_spelling_alone_reaches_the_lowered_program(self):
        from unittest.mock import patch
        from crank_lang.frontend import frontend
        from crank_lang.frontend.modules import ModuleLoader
        from crank_lang.ir.ir import lower
        sources = {
            'extern': 'extern "C" fn external(x: i32) -> i32;\nfn main() -> i32 { return 7 }',
            'NativeAllocator': 'fn hidden(a: mut NativeAllocator) -> i32 { return 1 }\nfn main() -> i32 { return 7 }',
            '"base:c"': 'import "base:c"\nfn known(p: NullablePtr(u8), q: Ptr(u8)) -> Ptr(u8) {\n'
                        '    return c.non_null(p) catch q\n}\nfn main() -> i32 { return 7 }',
        }
        self.assertLessEqual(set(sources), set(frontend._NATIVE_ONLY_SPELLINGS))

        def token(source):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'main.crk'
                path.write_text(source)
                _, checker, diagnostics, _ = ModuleLoader().load(path)
                self.assertEqual(diagnostics, [])
                self.assertIsNotNone(frontend.native_only_feature_token(checker.program))
                return lower(checker).source_native_only_token
        for spelling, source in sources.items():
            with self.subTest(spelling=spelling):
                self.assertEqual([s for s in frontend._NATIVE_ONLY_SPELLINGS if s in source], [spelling])
                self.assertIsNotNone(token(source))
                # The control: without its spelling the evidence is lost.
                others = tuple(s for s in frontend._NATIVE_ONLY_SPELLINGS if s != spelling)
                with patch.object(frontend, '_NATIVE_ONLY_SPELLINGS', others): self.assertIsNone(token(source))

    def test_a_checker_without_the_text_of_its_program_is_searched(self):
        from unittest.mock import patch
        from crank_lang.frontend.frontend import compile_source, native_only_feature_token
        from crank_lang.ir.ir import lower
        _, _, checker, diagnostics = compile_source('fn main()->i32 { return 7 }')
        self.assertEqual(diagnostics, [])
        self.assertFalse(getattr(checker, 'source_inputs', None))
        with patch('crank_lang.ir.ir.native_only_feature_token', wraps=native_only_feature_token) as checked:
            lower(checker)
        checked.assert_called_once()

    def test_public_mutable_source_does_not_cache_negative_feature_result(self):
        from crank_lang.frontend.frontend import Parser, native_only_feature_token
        program = Parser('fn main()->i32 { return 7 }').program()
        self.assertIsNone(native_only_feature_token(program))
        nested = Parser('fn nested(x:[]NativeAllocator)->i32 { return 1 }').program()
        self.assertIs(native_only_feature_token(nested), nested.children[0].attrs['params'][0].token)
        native_function = Parser('fn hidden(a:mut NativeAllocator)->i32 { return 9 }').program().children[0]
        program.children.append(native_function)
        self.assertIsNotNone(native_only_feature_token(program))


if __name__ == '__main__':
    unittest.main()
