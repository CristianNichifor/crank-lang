"""Recipe validation precedes cached graph thaw without changing replay output."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ReplayPreflightTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "client.py"
            script.write_text("from pathlib import Path\nroot = Path(__file__).parent\n" +
                              textwrap.dedent(body))
            result = subprocess.run(
                [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"), str(script)],
                capture_output=True, text=True, timeout=180)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_preflight_declines_stale_recipes_before_thaw_and_preserves_leaf_hits(self):
        self.client(r'''
            from unittest.mock import patch
            from crank_lang.backends.c.backend import CBackend
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
            from crank_lang.frontend.frontend import Fault
            from crank_lang.ir.immutable_ir import freeze_functions
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.incremental import incremental_functions as reuse
            from crank_lang.ir import ir as lowering

            generic = root / 'generic.crk'
            generic_source = ('module generic\n'
                              'export fn identity(comptime T:Type,x:T)->T { return x }\n'
                              'export fn offset(comptime T:Type,x:T)->T { return x }\n')
            generic.write_text(generic_source)
            entry = root / 'main.crk'
            entry.write_text('import generic.{identity,offset}\n'
                             'fn wrapper(x:i32)->i32 { return identity(i32,x)+offset(i32,x) }\n'
                             'fn leaf(x:i32)->i32 { return x+1 }\n'
                             'fn main()->i32 { return wrapper(2)+leaf(3) }\n')
            session = FunctionReuseSession()
            counts = {'thaw': [], 'capture': [], 'lower': [],
                      'preflight': [], 'during_preflight_specialize': []}
            phase = {'preflight': False}
            thaw, capture, lower_node = (reuse._thaw_lowered_body,
                                          reuse._capture_lowered_body,
                                          lowering.Lowerer.node)
            preflight = reuse._Transaction._preflight_recipes
            specialize = lowering.Lowerer.specialize
            def observed_thaw(body, **kwargs):
                function = thaw(body, **kwargs)
                counts['thaw'].append(function.value)
                return function
            def observed_capture(function):
                counts['capture'].append(function.value)
                return capture(function)
            def observed_node(self, node, mapping):
                if node.kind == 'fn':
                    counts['lower'].append(node.value)
                return lower_node(self, node, mapping)
            def observed_preflight(self, recipes, lowerer):
                names = tuple(recipe[0][-1] for recipe in recipes)
                phase['preflight'] = True
                try:
                    result = preflight(self, recipes, lowerer)
                    counts['preflight'].append((names, result is not None))
                    return result
                finally:
                    phase['preflight'] = False
            def observed_specialize(self, name, mapping, site=None):
                if phase['preflight']:
                    counts['during_preflight_specialize'].append(name)
                return specialize(self, name, mapping, site)

            def parity(compilation):
                fresh = compile_fresh_stable(entry)
                assert canonical_ir_sha256(compilation.ir) == canonical_ir_sha256(fresh)
                actual, expected = CBackend(compilation.ir), CBackend(fresh)
                assert (actual.generate(), actual.native_header,
                        tuple(actual.native_modules.items()), actual.native_entry) == (
                            expected.generate(), expected.native_header,
                            tuple(expected.native_modules.items()), expected.native_entry)
                expected_snapshots = {snapshot.name: snapshot for snapshot in freeze_functions(fresh)}
                for snapshot in compilation.snapshots:
                    reference = expected_snapshots[snapshot.name]
                    assert (snapshot.name, snapshot.root, snapshot.binding_info,
                            snapshot.summary_context, snapshot.graph) == (
                                reference.name, reference.root, reference.binding_info,
                                reference.summary_context, reference.graph)

            def run_counts(operation):
                before = {name: len(values) for name, values in counts.items()}
                result = operation()
                return result, {name: values[before[name]:]
                                for name, values in counts.items()}

            with patch.object(reuse, '_thaw_lowered_body', new=observed_thaw), \
                    patch.object(reuse, '_capture_lowered_body', new=observed_capture), \
                    patch.object(lowering.Lowerer, 'node', new=observed_node), \
                    patch.object(reuse._Transaction, '_preflight_recipes', new=observed_preflight), \
                    patch.object(lowering.Lowerer, 'specialize', new=observed_specialize):
                cold, cold_counts = run_counts(lambda: session.compile(entry))
                assert cold.lowered_body_hits == 0
                assert not cold_counts['thaw']
                assert {'wrapper', 'leaf'} <= set(cold_counts['capture'])
                parity(cold)

                warm, warm_counts = run_counts(lambda: session.compile(entry))
                assert warm.lowered_body_hits >= 2
                assert len(warm_counts['thaw']) >= 2
                assert warm_counts['capture'] == []
                parity(warm)

                # The wrapper source/key remains unchanged. A changed generic
                # body invalidates its recipe before thaw; the unrelated leaf
                # remains a useful ordinary replay.
                generic.write_text(generic_source.replace(
                    'export fn offset(comptime T:Type,x:T)->T { return x }',
                    'export fn offset(comptime T:Type,x:T)->T { let y=x return y }'))
                changed_body, body_counts = run_counts(lambda: session.compile(entry))
                assert len(body_counts['thaw']) == 1
                # Identity passes first and offset fails second. No target may
                # be specialized until the complete recipe set is validated.
                assert (('identity', 'offset'), False) in body_counts['preflight'], body_counts['preflight']
                assert not body_counts['during_preflight_specialize']
                assert body_counts['capture'] and any(name.endswith('wrapper')
                                                      for name in body_counts['capture'])
                assert any(name.endswith('wrapper') for name in body_counts['lower'])
                parity(changed_body)

                # Renaming the generic parameter changes its signature digest;
                # it must also reject the previous wrapper graph before thaw.
                current_generic = generic.read_text()
                generic.write_text(current_generic.replace(
                    'offset(comptime T:Type,x:T)->T { let y=x return y }',
                    'offset(comptime T:Type,value:T)->T { let y=value return y }'))
                changed_signature, signature_counts = run_counts(lambda: session.compile(entry))
                assert len(signature_counts['thaw']) == 1
                assert any(name.endswith('wrapper') for name in signature_counts['lower'])
                parity(changed_signature)

                # The declaration body and signature stay stable, but moving
                # its source span invalidates the recipe's location revision.
                current_generic = generic.read_text()
                generic.write_text('// moved declaration\n' + current_generic)
                changed_location, location_counts = run_counts(lambda: session.compile(entry))
                assert len(location_counts['thaw']) == 1
                assert any(name.endswith('wrapper') for name in location_counts['lower'])
                parity(changed_location)

                # A failed generic specialization publishes no replacement;
                # the fresh and cached diagnostics match, and restoring the
                # last successful dependency restores normal replay.
                last_generic = generic.read_text()
                good_entries = session._entries
                generic.write_text(last_generic.replace(
                    'offset(comptime T:Type,value:T)->T { let y=value return y }',
                    'offset(comptime T:Type,value:T)->T { return true }'))
                def diagnostic(compile):
                    try:
                        compile()
                    except Fault as error:
                        item = error.diagnostic
                        return (item.code, item.message, item.token.file,
                                item.token.start, item.token.end)
                    raise AssertionError('invalid generic body compiled')
                cached_error, failure_counts = run_counts(lambda: diagnostic(lambda: session.compile(entry)))
                fresh_error = diagnostic(lambda: compile_fresh_stable(entry))
                assert cached_error == fresh_error
                # The unrelated source leaf can be thawed before the generic
                # specialization is reached. The invalid wrapper remains unthawed.
                assert failure_counts['thaw'] == ['leaf'], failure_counts['thaw']
                assert session._entries is good_entries
                generic.write_text(last_generic)
                recovered, recovered_counts = run_counts(lambda: session.compile(entry))
                assert recovered.lowered_body_hits >= 2 and len(recovered_counts['thaw']) >= 2
                parity(recovered)
            session.close()
        ''')

    def test_replay_remaps_specialization_after_request_order_changes(self):
        self.client(r'''
            from unittest.mock import patch
            from crank_lang.backends.c.backend import CBackend
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
            from crank_lang.ir.immutable_ir import freeze_functions
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.incremental import incremental_functions as reuse

            (root / 'generic.crk').write_text(
                'module generic\nexport fn identity(comptime T:Type,x:T)->T { return x }\n')
            worker0 = root / 'worker0.crk'
            worker0.write_text('module worker0\nimport generic.{identity}\n'
                               'export fn score_0(x:i32)->i32 { return identity(i32,x) }\n')
            worker1 = root / 'worker1.crk'
            worker1.write_text('module worker1\nimport generic.{identity}\n'
                               'export fn wrapper(x:i32)->i32 { return identity(i32,x) }\n'
                               'fn leaf(x:i32)->i32 { return x+1 }\n')
            entry = root / 'main.crk'
            entry.write_text('module main\nimport worker0.{score_0}\nimport worker1.{wrapper}\n'
                             'fn main()->i32 { return score_0(1)+wrapper(2) }\n')
            session = FunctionReuseSession()
            thawed = []
            original_thaw = reuse._thaw_lowered_body
            def observe_thaw(body, **kwargs):
                thawed.append('thaw')
                return original_thaw(body, **kwargs)

            def identity_call(ir_value):
                fn = next(function for name, function in ir_value.functions.items()
                          if name.endswith('wrapper'))
                pending = [fn]
                while pending:
                    node = pending.pop()
                    if node.kind == 'call' and 'identity' in node.attrs.get('callee', ''):
                        return node.attrs['callee']
                    pending.extend(node.children)
                    for value in node.attrs.values():
                        if type(value) is list:
                            pending.extend(item for item in value if hasattr(item, 'kind'))
                raise AssertionError('wrapper did not contain its generic identity call')

            def parity(compilation):
                fresh = compile_fresh_stable(entry)
                assert canonical_ir_sha256(compilation.ir) == canonical_ir_sha256(fresh)
                a, b = CBackend(compilation.ir), CBackend(fresh)
                assert (a.generate(), a.native_header, tuple(a.native_modules.items()), a.native_entry) == (
                    b.generate(), b.native_header, tuple(b.native_modules.items()), b.native_entry)
                expected = {snapshot.name: snapshot for snapshot in freeze_functions(fresh)}
                for snapshot in compilation.snapshots:
                    reference = expected[snapshot.name]
                    assert (snapshot.root, snapshot.binding_info, snapshot.summary_context,
                            snapshot.graph) == (reference.root, reference.binding_info,
                                               reference.summary_context, reference.graph)

            with patch.object(reuse, '_thaw_lowered_body', new=observe_thaw):
                cold = session.compile(entry)
                first_call = identity_call(cold.ir)
                assert cold.lowered_body_hits == 0
                parity(cold)
                thawed.clear()
                warm = session.compile(entry)
                assert warm.lowered_body_hits > 0 and len(thawed) >= 2
                assert identity_call(warm.ir) == first_call
                parity(warm)

                # New specialization is requested earlier by worker0, while
                # worker1 (the replayed wrapper) and its source stay unchanged.
                worker0.write_text(worker0.read_text().replace(
                    'export fn score_0',
                    'fn extra(x:i64)->i64 { return identity(i64,x) }\nexport fn score_0', 1))
                thawed.clear()
                reordered = session.compile(entry)
                second_call = identity_call(reordered.ir)
                assert reordered.lowered_body_hits > 0
                assert len(thawed) >= 2
                assert second_call != first_call
                assert second_call in reordered.ir.functions
                parity(reordered)

                # The next unchanged request follows the newly published recipe.
                thawed.clear()
                stable_order = session.compile(entry)
                assert stable_order.lowered_body_hits > 0 and len(thawed) >= 2
                assert identity_call(stable_order.ir) == second_call
                parity(stable_order)
            session.close()
        ''')


if __name__ == "__main__":
    unittest.main()
