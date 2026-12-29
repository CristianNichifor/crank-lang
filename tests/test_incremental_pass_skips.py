"""The trusted reuse transaction skips only per-body work."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class IncrementalPassSkipTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\n'
                              'root = Path(__file__).parent\n' + textwrap.dedent(body))
            result = subprocess.run([sys.executable, '-I', '-S',
                                     str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                                    capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_analysis_skip_hooks_reject_nontransaction_objects(self):
        self.client('''
            from crank_lang.frontend.frontend import Checker, Node, Token
            from crank_lang.ir.ir import ProgramIR, lower
            from crank_lang.semantics.ownership import check_ownership
            token = Token('eof', '', 0, 0, 1, 1)
            try: Checker(Node('program', token), _analysis_reuse=object())
            except TypeError: pass
            else: raise AssertionError('Checker accepted a caller supplied skip hook')
            try: lower(Checker(Node('program', token)), _function_reuse=object())
            except TypeError: pass
            else: raise AssertionError('Lowerer accepted a caller supplied transaction')
            try: check_ownership(ProgramIR(), _analysis_reuse=object())
            except TypeError: pass
            else: raise AssertionError('Ownership accepted a caller supplied skip hook')
        ''')

    def test_only_unchanged_bodies_skip_and_global_analyses_stay_fresh(self):
        self.client('''
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.ir.ir import lower
            from crank_lang.backends.c.backend import CBackend
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256
            from unittest.mock import patch
            from crank_lang.frontend import frontend; from crank_lang.semantics import ownership, liveness, origins, arena_provenance; from crank_lang.ir import ir_verify

            path = root / 'main.crk'
            source = ('fn keep(x:i32)->i32 { let n=x+1 return n }\\n'
                      'fn called(x:i32)->i32 { print(x) return keep(x) }\\n'
                      'fn edit(x:i32)->i32 { return x+1 }\\n'
                      'fn main()->i32 { return called(2)+edit(3) }')
            path.write_text(source)
            session = FunctionReuseSession()

            def fresh():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
                assert not diagnostics
                return lower(checker, stable_bindings=True)

            def output(ir):
                c = CBackend(ir)
                return (canonical_ir_sha256(ir), c.generate(), c.native_header,
                        tuple(c.native_modules.items()), c.native_entry)

            first = session.compile(path)
            first_fresh = fresh()
            assert output(first.ir) == output(first_fresh)
            assert first.body_skips == first.ownership_skips == 0
            assert first.body_checks > 0 and first.ownership_checks > 0
            path.write_text(source.replace('return x+1 }\\nfn main', 'return x+8 }\\nfn main'))

            body_skips = []
            ownership_skips = []
            concrete_stmt_calls = []
            global_calls = {name: [] for name in (
                'liveness', 'origins', 'arena', 'drops', 'cleanup', 'verify')}
            from crank_lang.incremental.incremental_functions import _Transaction
            original_checker_stmt = frontend.Checker.stmt
            original_liveness = liveness.analyze_liveness
            original_origins = origins.analyze_origins
            original_arena = arena_provenance.analyze_arena_provenance
            original_drops = liveness.insert_last_use_drops
            original_cleanup = arena_provenance.verify_arena_cleanup
            original_verify = ir_verify.verify_ir

            def body_skip(self, fn, checker):
                result = original_body_skip_method(self, fn, checker)
                if result: body_skips.append(fn.value)
                return result
            original_body_skip_method = _Transaction.skip_body_check

            def ownership_skip(self, fn, ir):
                result = original_ownership_skip_method(self, fn, ir)
                if result: ownership_skips.append(fn.value)
                return result
            original_ownership_skip_method = _Transaction.skip_ownership

            def stmt(self, node):
                if self._analysis_reuse is not None:
                    concrete_stmt_calls.append(node.kind)
                return original_checker_stmt(self, node)

            def observed(name, original):
                def call(*args, **kwargs):
                    global_calls[name].append(True)
                    return original(*args, **kwargs)
                return call

            with patch.object(_Transaction, 'skip_body_check', body_skip), \\
                 patch.object(_Transaction, 'skip_ownership', ownership_skip), \\
                 patch.object(frontend.Checker, 'stmt', stmt), \\
                 patch.object(liveness, 'analyze_liveness', observed('liveness', original_liveness)), \\
                 patch.object(origins, 'analyze_origins', observed('origins', original_origins)), \\
                 patch.object(arena_provenance, 'analyze_arena_provenance', observed('arena', original_arena)), \\
                 patch.object(liveness, 'insert_last_use_drops', observed('drops', original_drops)), \\
                 patch.object(arena_provenance, 'verify_arena_cleanup', observed('cleanup', original_cleanup)), \\
                 patch.object(ir_verify, 'verify_ir', observed('verify', original_verify)):
                second = session.compile(path)

            second_fresh = fresh()
            assert output(second.ir) == output(second_fresh)
            # The replayed leaf and both unchanged callers skip; the edit does not.
            assert sorted(body_skips) == sorted(ownership_skips) == ['called', 'keep', 'main']
            assert second.body_skips == second.ownership_skips == 3
            assert second.body_checks == second.ownership_checks == 1
            assert concrete_stmt_calls, 'changed bodies must still be checked'
            assert all(global_calls[name] for name in global_calls), global_calls
        ''')


if __name__ == '__main__':
    unittest.main()
