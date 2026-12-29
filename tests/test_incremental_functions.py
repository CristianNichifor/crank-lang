"""Trusted incremental producer contracts, without timing measurements."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class IncrementalFunctionTests(unittest.TestCase):
    def test_capture_purity_fuses_nested_call_and_leaf_checks(self):
        from crank_lang.frontend.frontend import Node, Token
        from crank_lang.incremental.incremental_functions import _capture_is_pure

        token = Token('identifier', 'x', 0, 1, 1, 1)
        shared = Node('literal', token, attrs={})
        call = Node('call', token, attrs={'callee': 'leaf'})
        root = Node('fn', token, children=[shared, shared],
                    attrs={'metadata': {'nested': [call]}})
        self.assertTrue(_capture_is_pure(root, {'leaf'}))
        self.assertFalse(_capture_is_pure(root, set()))
        shared.attrs['alias_mutable'] = True
        self.assertFalse(_capture_is_pure(root, {'leaf'}))
        shared.attrs.pop('alias_mutable')
        root.attrs['metadata']['nested'].append(Node('record', token))
        self.assertFalse(_capture_is_pure(root, {'leaf'}))

    def test_capture_purity_checks_types_fields_and_tuple_bodies(self):
        from crank_lang.frontend.frontend import Node, Token, Ty
        from crank_lang.incremental.incremental_functions import _capture_is_pure

        token = Token('identifier', 'x', 0, 1, 1, 1)
        leaf = Node('literal', token, attrs={'resolved': Ty('i32')})
        root = Node('fn', token, attrs={'body': (leaf,), 'type': Ty('i64')})
        self.assertTrue(_capture_is_pure(root, set()))
        leaf.attrs['resolved'] = Ty('slice', Ty('u8'))
        self.assertFalse(_capture_is_pure(root, set()))
        leaf.attrs['resolved'] = Ty('i32')
        leaf.attrs['fields'] = {'x': leaf}
        self.assertFalse(_capture_is_pure(root, set()))

    def test_capture_purity_rejects_malformed_executable_collections(self):
        from crank_lang.frontend.frontend import Node, Token
        from crank_lang.incremental.incremental_functions import _capture_is_pure

        token = Token('identifier', 'x', 0, 1, 1, 1)
        self.assertFalse(_capture_is_pure(Node('fn', token, children=[None]), set()))
        for field in ('body', 'else', 'params'):
            for value in (None, 'not a node list', [None]):
                with self.subTest(field=field, value=value):
                    node = Node('fn', token, attrs={field: value})
                    self.assertFalse(_capture_is_pure(node, set()))

    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\n'
                              'root = Path(__file__).parent\n' + textwrap.dedent(body))
            result = subprocess.run([sys.executable, '-I', '-S',
                                     str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                                    capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_an_edited_constant_reaches_its_unchanged_readers(self):
        for session in ('FunctionReuseSession', 'SemanticSession'):
            with self.subTest(session): self.check_edited_constant(session)

    def check_edited_constant(self, session):
        self.client('''
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.incremental.semantic_session import SemanticSession
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.interpreter.runtime import Interpreter
            from crank_lang.ir.ir import lower
            table, entry = root / 'table.crk', root / 'main.crk'
            entry.write_text('import table.{ROWS, Row}\\nconst OWN: [1]Row = [1]Row { Row { name: "own", n: 5 } }\\n'
                             'fn read(i: usize) -> u64 { return ROWS[i].n }\\nfn name() -> str { return OWN[0].name }\\n'
                             'fn main() { print(read(1), name()) }\\n')
            def write(n):
                table.write_text('pub type Row { name: str, n: u64 }\\n'
                                 'const LAST: Row = Row { name: "b", n: %d }\\n'
                                 'pub const ROWS: [2]Row = [2]Row { Row { name: "a", n: 1 }, LAST }\\n' % n)
            session = SESSION()
            for n in (2, 3, 3, 2):
                write(n)
                fresh = lower(ModuleLoader().load(entry)[1])
                wanted = CBackend(fresh).generate()[0], DirectWasmBackend(fresh).generate()[0]
                ir = session.compile(entry)
                ir = getattr(ir, 'ir', ir)
                assert (CBackend(ir).generate()[0], DirectWasmBackend(ir).generate()[0]) == wanted, n
                lines = []
                Interpreter(ir, lines.append).run()
                assert lines == [f'{n} own'], lines
        '''.replace('SESSION', session))

    def test_source_closure_walk_only_visits_replay_candidates_on_edit_and_undo(self):
        self.client(r'''
            from unittest.mock import patch
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.frontend import closures
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.interpreter.runtime import Interpreter
            from crank_lang.ir.ir import lower

            entry = root / 'main.crk'
            source = ('fn keep(x:i32)->i32 { return x+1 }\n'
                      'fn apply(f:ref fn(i32)->i32)->i32 { return f(2) }\n'
                      'fn main()->i32 { let k = keep(3) return apply(fn [copy k](x) { return x+k+%d }) }')
            session = FunctionReuseSession()
            visits = []
            original = closures.must_check

            def observe(checker, fn):
                if checker._source_body_reuse is not None and checker.closure_templates:
                    visits.append(fn.value)
                    if force_check:
                        return True
                return original(checker, fn)

            # Edit and undo, then veto replay for an otherwise eligible leaf.
            for step, delta in enumerate((1, 5, 1, 1)):
                force_check = step == 3
                entry.write_text(source % delta)
                visits.clear()
                with patch.object(closures, 'must_check', observe):
                    result = session.compile(entry)
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(entry)
                assert not diagnostics, diagnostics
                fresh = lower(checker, stable_bindings=True)
                assert CBackend(result.ir).generate() == CBackend(fresh).generate(), step
                assert Interpreter(result.ir).run('main') == 6 + delta
                if step:
                    assert visits == ['keep'], visits
                    assert result.source_body_skips == (0 if force_check else 1), result.source_body_skips
        ''')

    def test_leaf_edit_reuses_unrelated_snapshot_and_skips_lowering(self):
        self.client('''
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.ir.ir import lower
            from crank_lang.ir import ir as lowering
            from unittest.mock import patch
            from crank_lang.interpreter.runtime import Interpreter
            helper = root / 'helpers.crk'
            helper.write_text('module helpers\\n'
                'export fn keep(x:i32)->i32 { let n = x+2 return n }\\n'
                'export fn edit(x:i32)->i32 { return x+1 }\\n')
            entry = root / 'main.crk'
            entry.write_text('import helpers.{keep,edit}\\n'
                             'fn main()->i32 { return keep(3)+edit(4) }')
            session = FunctionReuseSession()
            def fresh():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(entry)
                assert not diagnostics
                return lower(checker, stable_bindings=True)
            def bundle(ir):
                graph = canonical_ir_sha256(ir)
                c = CBackend(ir)
                source, manifest = c.generate()
                return (graph, source, manifest, c.native_header,
                        tuple(c.native_modules.items()), c.native_entry,
                        DirectWasmBackend(ir).generate())
            first = session.compile(entry)
            assert bundle(first.ir) == bundle(fresh())
            keep = next(name for name in first.ir.functions if name.endswith('__keep'))
            edit = next(name for name in first.ir.functions if name.endswith('__edit'))
            assert first.lowered_body_hits == first.snapshot_hits == 0
            helper.write_text(helper.read_text().replace('return x+1', 'return x+9'))
            visited = []
            original_node = lowering.Lowerer.node
            def observe(self, node, mapping):
                if node.kind == 'fn': visited.append(node.value)
                return original_node(self, node, mapping)
            with patch.object(lowering.Lowerer, 'node', new=observe):
                second = session.compile(entry)
            assert second.snapshot(keep) is first.snapshot(keep)
            assert second.snapshot(edit) is not first.snapshot(edit)
            assert second.lowered_body_hits >= 1 and second.snapshot_hits >= 1
            assert keep not in visited and edit in visited
            assert bundle(second.ir) == bundle(fresh())
            assert Interpreter(second.ir).run('main') == 18
            # Caller-owned compatibility IR must never be the cache's graph.
            second.ir.functions[keep].attrs['poison'] = [1]
            third = session.compile(entry)
            assert 'poison' not in third.ir.functions[keep].attrs
            assert third.snapshot(keep) is first.snapshot(keep)
            assert bundle(third.ir) == bundle(fresh())
        ''')

    def test_invalidated_guard_discards_retained_functions(self):
        self.client('''
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.incremental.semantic_session import CompilerDrift
            entry = root / 'main.crk'
            entry.write_text('fn main()->i32 { return 1 }')
            session = FunctionReuseSession()
            session.compile(entry)
            assert session._entries
            session._guard.close()
            try: session.compile(entry)
            except CompilerDrift: pass
            else: raise AssertionError('invalidated producer accepted work')
            assert not session._entries
        ''')

    def test_failure_retains_last_success_and_diagnostics_match_fresh(self):
        self.client('''
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.frontend.frontend import Fault
            from crank_lang.frontend.modules import ModuleLoader
            path = root / 'main.crk'
            good = ('fn leaf(x:i32)->i32 { return x+1 }\\n'
                    'fn main()->i32 { return leaf(2) }')
            path.write_text(good)
            session = FunctionReuseSession()
            first = session.compile(path)
            path.write_text(good.replace('return leaf(2)', 'return true'))
            _, _, errors, _ = ModuleLoader(stable_identities=True).load(path)
            assert errors
            try: session.compile(path)
            except Fault as caught:
                assert caught.diagnostic.code == errors[0].code
                assert caught.diagnostic.message == errors[0].message
                assert caught.diagnostic.token.start == errors[0].token.start
            else: raise AssertionError('bad edit accepted')
            path.write_text(good)
            recovered = session.compile(path)
            assert recovered.snapshot('leaf') is first.snapshot('leaf')
            session.clear()
            assert session.compile(path).snapshot('leaf') is not first.snapshot('leaf')
            session.close()
            try: session.compile(path)
            except RuntimeError: pass
            else: raise AssertionError('closed producer accepted work')
        ''')

    def test_source_location_edit_invalidates_snapshot_without_changing_binding_ids(self):
        self.client('''
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            path = root / 'main.crk'
            source = 'fn leaf(x:i32)->i32 { let n = x+1 return n }'
            path.write_text(source)
            session = FunctionReuseSession()
            before = session.compile(path)
            ids = set(before.ir.binding_info)
            path.write_text('\\n' + source)
            after = session.compile(path)
            assert set(after.ir.binding_info) == ids
            assert after.snapshot('leaf') is not before.snapshot('leaf')
            assert after.ir.functions['leaf'].token.line == 2
        ''')


if __name__ == '__main__':
    unittest.main()
