"""Producer-owned call-recipe reuse acceptance on the exact scaling generator."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class IncrementalCallReuseTests(unittest.TestCase):
    def test_integer_generic_constraint_revision_invalidates_recipe(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'constraints.py'
            script.write_text('from pathlib import Path\nroot = Path(__file__).parent\n' +
                textwrap.dedent(r'''
                from crank_lang.incremental.incremental_functions import FunctionReuseSession
                from crank_lang.frontend.modules import ModuleLoader
                from crank_lang.ir.ir import lower
                from crank_lang.frontend.frontend import Fault
                from tools.bench.benchmark_semantic_session import canonical_ir_sha256
                helper = root / 'helper.crk'
                source = ('module helper\nexport fn step(comptime N:usize,x:i32)->i32 '
                          'where N<=8 { return x+N as i32 }')
                helper.write_text(source)
                entry = root / 'main.crk'
                entry.write_text('import helper.{step}\nfn main()->i32 { return step(3,10) }')
                def fresh():
                    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(entry)
                    if diagnostics:
                        d = diagnostics[0]
                        raise Fault(d.code, d.message, d.token, d.hint)
                    return lower(checker, stable_bindings=True)
                session = FunctionReuseSession()
                first = session.compile(entry)
                warm = session.compile(entry)
                assert warm.snapshot('main') is first.snapshot('main')
                helper.write_text(source.replace('N<=8', 'N<=4'))
                revised = session.compile(entry)
                assert revised.snapshot('main') is not first.snapshot('main')
                assert canonical_ir_sha256(revised.ir) == canonical_ir_sha256(fresh())
                helper.write_text(source.replace('N<=8', 'N<=2'))
                diagnostics = []
                for compile in (lambda: session.compile(entry), fresh):
                    try: compile()
                    except Fault as error:
                        d = error.diagnostic
                        diagnostics.append((d.code, d.message, d.token.start))
                    else: raise AssertionError('violated generic constraint was accepted')
                assert diagnostics[0] == diagnostics[1]
                helper.write_text(source.replace('N<=8', 'N<=4'))
                assert session.compile(entry).snapshot('main') is revised.snapshot('main')
            '''))
            result = subprocess.run([sys.executable, '-I', '-S',
                str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_exact_scalability_workload_and_call_dependency_invalidation(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'acceptance.py'
            script.write_text('from pathlib import Path\n'
                              'root = Path(__file__).parent\n' + textwrap.dedent(r'''
                import copy
                from tools.bench.benchmark_scalability import generate_workload, mutate
                from tools.bench.benchmark_semantic_session import canonical_ir_sha256
                from crank_lang.backends.c.backend import CBackend
                from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
                from crank_lang.frontend.frontend import Fault
                from crank_lang.incremental.incremental_functions import FunctionReuseSession
                from crank_lang.ir.ir import lower
                from crank_lang.ir import ir as lowering
                from crank_lang.frontend.modules import ModuleLoader, compile_path
                from unittest.mock import patch

                def checked_stable(path):
                    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
                    assert not diagnostics, diagnostics
                    return lower(checker, stable_bindings=True)

                def checked_normal(path):
                    _, checker, diagnostics, _ = compile_path(path)
                    assert not diagnostics, diagnostics
                    return lower(checker)

                def emitted(ir):
                    c = CBackend(ir)
                    source, manifest = c.generate()
                    return (source, manifest, c.native_header, tuple(c.native_modules.items()),
                            c.native_entry, DirectWasmBackend(ir).generate())

                def assert_fresh(compilation, path):
                    stable = checked_stable(path)
                    normal = checked_normal(path)
                    expected = canonical_ir_sha256(stable)
                    assert canonical_ir_sha256(compilation.ir) == expected
                    assert emitted(compilation.ir) == emitted(stable)
                    assert emitted(compilation.ir) == emitted(normal)
                    return stable, normal

                # Exercise the real scaling generator and its generic-call rows.
                work = root / 'scaling'
                workload = generate_workload(work, 'small', lines=500, modules=2)
                session = FunctionReuseSession()
                visited = []
                original_node = lowering.Lowerer.node
                def observe(self, node, mapping):
                    if node.kind == 'fn': visited.append(node.value)
                    return original_node(self, node, mapping)

                with patch.object(lowering.Lowerer, 'node', new=observe):
                    cold = session.compile(workload.source)
                assert cold.lowered_body_hits == cold.snapshot_hits == 0
                assert_fresh(cold, workload.source)
                visited.clear()
                with patch.object(lowering.Lowerer, 'node', new=observe):
                    unchanged = session.compile(workload.source)
                assert unchanged.lowered_body_hits > 0 and unchanged.snapshot_hits > 0
                assert_fresh(unchanged, workload.source)
                score1 = next(name for name in unchanged.ir.functions if name.endswith('__score_1'))
                old_score1_snapshot = unchanged.snapshot(score1)

                mutate(work, 'leaf-body')
                edited = session.compile(workload.source)
                assert edited.lowered_body_hits > 0 and edited.snapshot_hits > 0
                assert_fresh(edited, workload.source)

                # Add a new generic specialization before the existing calls in
                # worker0 without changing the import graph. This renumbers the
                # concrete callee while worker1's own source key stays stable.
                generic = work / 'bench' / 'generic.crk'
                generic_text = generic.read_text()
                worker0 = work / 'bench' / 'worker0.crk'
                worker0_text = worker0.read_text()
                worker0.write_text(worker0_text.replace(
                    'export fn score_0',
                    'fn extra_i64(x:i64)->i64 { return identity(i64, x) }\nexport fn score_0', 1))
                main = workload.source
                remapped = session.compile(main)
                assert remapped.lowered_body_hits > 0
                assert_fresh(remapped, main)
                assert any('__ct_' in name and 'identity' in name for name in remapped.ir.functions)
                remapped_score1 = remapped.snapshot(score1)
                assert remapped_score1 is not old_score1_snapshot
                after_remap = session.compile(main)
                assert after_remap.lowered_body_hits > 0 and after_remap.snapshot_hits > 0
                assert after_remap.snapshot(score1) is remapped_score1
                assert_fresh(after_remap, main)

                # A newly imported generic caller is a distinct conservative
                # invalidation case; it must still produce exact fresh output.
                extra = work / 'bench' / 'extra.crk'
                extra.write_text('module bench.extra\nimport generic.{identity}\n'
                                 'export fn use_i64(x:i64)->i64 { return identity(i64, x) }\n')
                main_text = main.read_text()
                main.write_text(main_text.replace('module bench.main\n',
                    'module bench.main\nimport extra.{use_i64}\n', 1))
                imported = session.compile(main)
                assert_fresh(imported, main)
                score1 = next(name for name in imported.ir.functions if name.endswith('__score_1'))

                # Imported generic body changes invalidate dependent callers.
                generic.write_text(generic_text.replace('return value', 'return value + value', 1))
                changed_generic = session.compile(main)
                assert_fresh(changed_generic, main)
                assert changed_generic.snapshot(score1) is not imported.snapshot(score1)

                # A generic parameter/signature revision also invalidates call
                # recipes even when concrete call syntax still type-checks.
                generic.write_text(generic.read_text().replace(
                    'comptime T: Type, value: T) -> T',
                    'comptime U: Type, value: U) -> U'))
                changed_signature = session.compile(main)
                assert_fresh(changed_signature, main)
                assert changed_signature.snapshot(score1) is not changed_generic.snapshot(score1)

                # Failed compilation retains the last successful cache; returned
                # mutable IR is detached from both cached body and snapshots.
                good_sources = {p: p.read_bytes() for p in (generic, main)}
                changed_signature.ir.functions[score1].attrs['poison'] = [1]
                generic.write_text(generic.read_text().replace('return value + value', 'return true', 1))
                try:
                    session.compile(main)
                except Fault:
                    pass
                else:
                    raise AssertionError('invalid generic body compiled')
                for path, content in good_sources.items(): path.write_bytes(content)
                recovered = session.compile(main)
                assert 'poison' not in recovered.ir.functions[score1].attrs
                assert recovered.lowered_body_hits > 0
                assert_fresh(recovered, main)
                session.close()
            '''))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=240)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
