"""Scalar analysis skips stay tied to producer authorization and full parity."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ScalarAnalysisReuseTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "client.py"
            script.write_text("from pathlib import Path\nroot = Path(__file__).parent\n" +
                              textwrap.dedent(body))
            result = subprocess.run(
                [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"), str(script)],
                capture_output=True, text=True, timeout=180)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_scalar_skips_are_exact_across_warm_edit_line_move_and_failure(self):
        self.client(r'''
            from unittest.mock import patch
            from crank_lang.backends.c.backend import CBackend
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
            from crank_lang.frontend.frontend import Fault
            from crank_lang.ir.immutable_ir import freeze_functions
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.semantics.origins import Origins
            from crank_lang.ir import ir as lowering

            path = root / 'main.crk'
            original = ('fn alpha(x:i32)->i32 { return x+1 }\n'
                        'fn beta(x:i32)->i32 { return x*2 }\n'
                        'fn gamma()->i32 { return 7 }\n')
            path.write_text(original)
            session = FunctionReuseSession()
            seen = {'literal': [], 'origin': []}
            original_literal = lowering._validate_literals
            original_origin = Origins.analyze_function

            def literal(function):
                seen['literal'].append(function.value)
                return original_literal(function)

            def origin(self, function):
                seen['origin'].append(function.value)
                return original_origin(self, function)

            def assert_parity(compilation):
                fresh = compile_fresh_stable(path)
                assert canonical_ir_sha256(compilation.ir) == canonical_ir_sha256(fresh)
                expected_backend = CBackend(fresh)
                actual_backend = CBackend(compilation.ir)
                expected = (expected_backend.generate(), expected_backend.native_header,
                            tuple(expected_backend.native_modules.items()), expected_backend.native_entry)
                actual = (actual_backend.generate(), actual_backend.native_header,
                          tuple(actual_backend.native_modules.items()), actual_backend.native_entry)
                assert actual == expected
                expected_snapshots = {item.name: item for item in freeze_functions(fresh)}
                for name in compilation.ir.functions:
                    actual_snapshot = compilation.snapshot(name)
                    expected_snapshot = expected_snapshots[name]
                    assert (actual_snapshot.name, actual_snapshot.root,
                            actual_snapshot.binding_info, actual_snapshot.summary_context,
                            actual_snapshot.graph) == (
                                expected_snapshot.name, expected_snapshot.root,
                                expected_snapshot.binding_info, expected_snapshot.summary_context,
                                expected_snapshot.graph)

            with patch.object(lowering, '_validate_literals', new=literal), \
                    patch.object(Origins, 'analyze_function', new=origin):
                cold = session.compile(path)
                assert set(seen['literal']) == {'alpha', 'beta', 'gamma'}
                assert {'alpha', 'beta', 'gamma'} <= set(seen['origin'])
                assert_parity(cold)

                seen['literal'].clear(); seen['origin'].clear()
                warm = session.compile(path)
                assert warm.lowered_body_hits > 0 and warm.snapshot_hits > 0
                assert not seen['literal']
                assert not seen['origin']
                assert_parity(warm)

                path.write_text(original.replace('return x+1', 'return x+3'))
                seen['literal'].clear(); seen['origin'].clear()
                edited = session.compile(path)
                assert edited.lowered_body_hits > 0
                assert seen['literal'] == ['alpha']
                assert seen['origin'] == ['alpha']
                assert_parity(edited)

                # Location is part of the producer key: even a comment-only
                # prefix changes these functions' diagnostic/source positions.
                moved = path.read_text()
                path.write_text('// moved declarations\n' + moved)
                seen['literal'].clear(); seen['origin'].clear()
                line_moved = session.compile(path)
                assert line_moved.lowered_body_hits == 0
                assert set(seen['literal']) == {'alpha', 'beta', 'gamma'}
                assert {'alpha', 'beta', 'gamma'} <= set(seen['origin'])
                assert_parity(line_moved)
                last_good = path.read_text()

                entries = session._entries
                path.write_text(path.read_text().replace('return 7', 'return true'))
                try:
                    session.compile(path)
                except Fault:
                    pass
                else:
                    raise AssertionError('ill-typed edit was accepted')
                assert session._entries is entries
                path.write_text(last_good)
                recovered = session.compile(path)
                assert recovered.lowered_body_hits > 0
                assert_parity(recovered)
            session.close()
        ''')

    def test_generic_recipe_mode_and_mutable_callers_keep_current_origin_checks(self):
        self.client(r'''
            from unittest.mock import patch
            from crank_lang.backends.c.backend import CBackend
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
            from crank_lang.frontend.frontend import Fault
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.semantics.origins import Origins

            path = root / 'main.crk'
            source = ('fn identity(comptime T:Type,x:T)->T { return x }\n'
                      'fn wrapper(x:i32)->i32 { return identity(i32,x) }\n'
                      'fn bump(comptime T:Type,a:mut T,b:T)->T { a+=b return a }\n'
                      'fn mutable_wrapper(x:i32)->i32 { mut y=x return bump(i32,mut y,1) }\n')
            path.write_text(source)
            session = FunctionReuseSession()
            calls = []
            original = Origins.analyze_function
            def observed(self, function):
                calls.append(function.value)
                return original(self, function)

            def fresh():
                return compile_fresh_stable(path)

            def parity(result):
                baseline = fresh()
                assert canonical_ir_sha256(result.ir) == canonical_ir_sha256(baseline)
                actual, expected = CBackend(result.ir), CBackend(baseline)
                assert (actual.generate(), actual.native_header,
                        tuple(actual.native_modules.items()), actual.native_entry) == (
                            expected.generate(), expected.native_header,
                            tuple(expected.native_modules.items()), expected.native_entry)

            with patch.object(Origins, 'analyze_function', new=observed):
                cold = session.compile(path)
                assert 'wrapper' in calls and 'mutable_wrapper' in calls
                parity(cold)
                calls.clear()
                warm = session.compile(path)
                assert warm.lowered_body_hits > 0
                # The by-value scalar recipe target is origin-free. A mutable
                # generic argument still requires the current Origins walk.
                assert 'wrapper' not in calls
                assert 'mutable_wrapper' in calls
                parity(warm)

                # Changing only a generic callee body invalidates the unchanged
                # caller's recipe before it can authorize analysis skips.
                path.write_text(source.replace('return x }', 'let y=x return y }', 1))
                calls.clear()
                changed_body = session.compile(path)
                assert 'wrapper' in calls
                parity(changed_body)

                # An inner call may change the local that the outer call lends.
                mutable_good = path.read_text()
                path.write_text(mutable_good.replace(
                    'bump(i32,mut y,1)', 'bump(i32,mut y,bump(i32,mut y,1))'))
                parity(session.compile(path))
                parity(session.compile(path))

                path.write_text(mutable_good.replace('mut y=x return bump(i32,mut y,1)',
                    'mut y=[1]i32{x} return bump(i32,mut y[0],bump(i32,mut y[0],1))'))
                good_entries = session._entries
                def diagnostic(compile):
                    try:
                        compile()
                    except Fault as error:
                        item = error.diagnostic
                        return (item.code, item.message, item.token.file,
                                item.token.start, item.token.end)
                    raise AssertionError('overlapping mutable call unexpectedly compiled')
                cached_error = diagnostic(lambda: session.compile(path))
                fresh_error = diagnostic(fresh)
                assert cached_error == fresh_error
                assert cached_error[0] in {'E112', 'E172'}
                assert session._entries is good_entries
                path.write_text(mutable_good)
                recovered = session.compile(path)
                assert recovered.lowered_body_hits > 0
                parity(recovered)

                # A signature mode change makes the unchanged call invalid;
                # failed validation must agree with fresh lowering and publish
                # no replacement cache entries.
                good_entries = session._entries
                path.write_text(path.read_text().replace(
                    'identity(comptime T:Type,x:T)', 'identity(comptime T:Type,x:mut T)'))
                def mode_diagnostic(compile):
                    try:
                        compile()
                    except Fault as error:
                        item = error.diagnostic
                        return (item.code, item.message, item.token.file,
                                item.token.start, item.token.end)
                    raise AssertionError('changed generic mode unexpectedly compiled')
                cached_error = mode_diagnostic(lambda: session.compile(path))
                fresh_error = mode_diagnostic(fresh)
                assert cached_error == fresh_error
                assert cached_error[0] in {'E111', 'E172'}
                assert session._entries is good_entries
            session.close()
        ''')

    def test_views_owners_and_native_evidence_are_not_scalar_origin_skips(self):
        self.client(r'''
            from unittest.mock import patch
            from crank_lang.backends.c.backend import CBackend
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
            from crank_lang.frontend.frontend import Fault, reject_foreign_features
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.semantics.origins import Origins
            from crank_lang.ir import ir as lowering

            path = root / 'main.crk'
            ordinary = ('fn leaf(x:i32)->i32 { return x+1 }\n'
                        'fn view_passthrough(s:[]u8)->[]u8 { return s }\n'
                        'import "base:mem"\n'
                        'error Error { include mem.Error }\n'
                        'fn owner()->Error!Buffer(u8) { mut heap = system_allocator() return try buffer.fill(mut heap,1,7 as u8) }\n')
            path.write_text(ordinary)
            session = FunctionReuseSession()
            observed = {'origin': [], 'literal': []}
            origin = Origins.analyze_function
            literal = lowering._validate_literals
            def see_origin(self, function):
                observed['origin'].append(function.value)
                return origin(self, function)
            def see_literal(function):
                observed['literal'].append(function.value)
                return literal(function)

            def parity(result):
                fresh = compile_fresh_stable(path)
                assert canonical_ir_sha256(result.ir) == canonical_ir_sha256(fresh)
                a, b = CBackend(result.ir), CBackend(fresh)
                assert (a.generate(), a.native_header, tuple(a.native_modules.items()), a.native_entry) == (
                    b.generate(), b.native_header, tuple(b.native_modules.items()), b.native_entry)

            with patch.object(Origins, 'analyze_function', new=see_origin), \
                    patch.object(lowering, '_validate_literals', new=see_literal):
                cold = session.compile(path)
                assert set(observed['origin']) >= {'view_passthrough', 'owner', 'leaf'}
                assert set(observed['literal']) >= {'view_passthrough', 'owner', 'leaf'}
                assert 'view_passthrough' not in {entry.key[1] for entry in session._entries.values()}
                parity(cold)

                observed['origin'].clear(); observed['literal'].clear()
                warm = session.compile(path)
                assert 'leaf' not in observed['origin'] and 'leaf' not in observed['literal']
                assert 'view_passthrough' in observed['origin'] and 'owner' in observed['origin']
                assert 'view_passthrough' in observed['literal'] and 'owner' in observed['literal']
                parity(warm)

                # Native-only evidence disables producer replay for the whole
                # program, even when an eligible scalar leaf is unchanged.
                native = ordinary + ('extern "C" fn foreign(x:i32)->i32;\n'
                                     'fn native_main()->i32 { unsafe { return foreign(leaf(1)) } }\n')
                path.write_text(native)
                observed['origin'].clear(); observed['literal'].clear()
                result = session.compile(path)
                assert result.lowered_body_hits == 0
                assert not session._entries
                assert 'leaf' in observed['origin'] and 'leaf' in observed['literal']
                parity(result)
                for ir_value in (result.ir, compile_fresh_stable(path)):
                    try:
                        reject_foreign_features(ir_value, 'direct Wasm')
                    except Fault as error:
                        assert error.diagnostic.code == 'E212'
                    else:
                        raise AssertionError('native-only program reached direct Wasm')
            session.close()
        ''')


if __name__ == "__main__":
    unittest.main()
