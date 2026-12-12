"""Source-body replay must retain fresh checking at its admission boundaries."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
OBSERVERS = '''
from contextlib import contextmanager
import copy
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
from crank_lang.frontend.frontend import Checker, Fault, Node, reject_foreign_features
from crank_lang.incremental.incremental_functions import FunctionReuseSession
from crank_lang.frontend import generic_data
from crank_lang.incremental import incremental_functions as reuse
from crank_lang.ir import ir as ir_module
from crank_lang.ir.ir import Lowerer


@contextmanager
def observe():
    seen = {key: [] for key in ('checks', 'source', 'lower', 'thaw', 'capture', 'copy')}
    bodies = {}
    check, block, lower, deepcopy = Checker.check, Checker.block, Lowerer.node, copy.deepcopy
    thaw, capture = reuse._thaw_lowered_body, reuse._capture_lowered_body

    def observed_check(checker):
        if not seen['checks']:
            bodies.update((id(fn.children), fn.value) for fn in checker.program.children
                          if fn.kind == 'fn')
        seen['checks'].append(checker)
        return check(checker)

    def observed_block(checker, body, *rest):
        current = checker.current
        if checker is seen['checks'][0] and current.children is body:
            seen['source'].append(current.value)
            bodies[id(body)] = current.value
        return block(checker, body, *rest)

    def observed_lower(lowerer, node, mapping):
        if node.kind == 'fn':
            seen['lower'].append(node.value)
        return lower(lowerer, node, mapping)

    def observed_copy(value, *args, **kwargs):
        if type(value) is Node and value.kind == 'fn':
            seen['copy'].append(value.value)
        elif id(value) in bodies:
            seen['copy'].append(bodies[id(value)])
        return deepcopy(value, *args, **kwargs)

    def observed_thaw(body, **kwargs):
        fn = thaw(body, **kwargs)
        seen['thaw'].append(fn)
        if fn is not None:
            bodies[id(fn.children)] = fn.value
        return fn

    def observed_capture(fn):
        seen['capture'].append(fn.value)
        return capture(fn)

    with patch.object(Checker, 'check', observed_check), patch.object(Checker, 'block', observed_block), \\
         patch.object(Lowerer, 'node', observed_lower), patch.object(copy, 'deepcopy', observed_copy), \\
         patch.object(ir_module, 'clone_ast', observed_copy), \\
         patch.object(generic_data, 'clone_ast', observed_copy), \\
         patch.object(reuse, '_thaw_lowered_body', observed_thaw), \\
         patch.object(reuse, '_capture_lowered_body', observed_capture):
        yield seen


def summarized(seen):
    return {**seen, 'thaw': [fn.value if fn is not None else None for fn in seen['thaw']]}


def compile_observed(session, path):
    with observe() as seen:
        result = session.compile(path)
    return result, seen


def assert_parity(path, result):
    fresh = compile_fresh_stable(path)
    assert canonical_ir_sha256(result.ir) == canonical_ir_sha256(fresh)
    actual, expected = CBackend(result.ir), CBackend(fresh)
    assert (actual.generate(), actual.native_header, tuple(actual.native_modules.items()),
            actual.native_entry) == (
                expected.generate(), expected.native_header, tuple(expected.native_modules.items()),
                expected.native_entry)


def diagnostic(operation):
    try:
        operation()
    except Fault as fault:
        item = fault.diagnostic
        return (item.code, item.message, item.hint, item.token.file, item.token.start, item.token.end)
    raise AssertionError('Expected a compiler diagnostic')
'''


class SourceCheckReuseTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "client.py"
            script.write_text("from pathlib import Path\nroot = Path(__file__).parent\n"
                              + OBSERVERS + textwrap.dedent(body))
            result = subprocess.run(
                [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/semantic_session.py"), str(script)],
                capture_output=True, text=True, timeout=180)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_closed_leaves_reuse_one_root_without_rechecking_or_copying(self):
        self.client(r'''
            from dataclasses import replace

            path = root / 'main.crk'
            source = ('fn alpha(x:i32)->i32 { let y=x+1 return y }\n'
                      'fn beta(x:i32,y:i32)->i32 { if x<0 { return y } return x*2 }\n'
                      'fn main()->i32 { return beta(alpha(7),2) }\n')
            path.write_text(source)
            session = FunctionReuseSession()

            cold, seen = compile_observed(session, path)
            assert seen['source'] == ['alpha', 'beta', 'main'], summarized(seen)
            assert seen['capture'] == ['alpha', 'beta'], summarized(seen)
            assert seen['thaw'] == [] and seen['copy'] == ['alpha'], summarized(seen)
            # Loader shares the first declaration token with its source program.
            # Ordinary lowering clones that function but retains the program token.
            source_checker = seen['checks'][0]
            assert source_checker.program.token is source_checker.functions['alpha'].token
            assert cold.ir.program.token is source_checker.program.token
            assert cold.ir.functions['alpha'].token is not cold.ir.program.token
            assert_parity(path, cold)

            def assert_hits(result, seen, checked, thawed, captured):
                assert seen['source'] == checked, summarized(seen)
                assert seen['lower'] == checked, summarized(seen)
                assert [fn.value for fn in seen['thaw']] == thawed, summarized(seen)
                assert seen['capture'] == captured and seen['copy'] == [], summarized(seen)
                assert result.source_body_skips == result.lowered_body_hits == len(thawed)
                for fn in seen['thaw']:
                    assert result.ir.functions[fn.value] is fn
                assert result.ir.program.token is seen['checks'][0].functions['alpha'].token
                assert result.ir.functions['alpha'].token is not result.ir.program.token
                assert_parity(path, result)

            warm, seen = compile_observed(session, path)
            assert_hits(warm, seen, ['main'], ['alpha', 'beta'], [])

            edited_source = source.replace('x*2', 'x*3')
            path.write_text(edited_source)
            edited, seen = compile_observed(session, path)
            assert_hits(edited, seen, ['beta', 'main'], ['alpha'], ['beta'])

            for invalid, code, bodies in (
                (edited_source.replace('return x*3', 'return true'), 'E103', ['beta', 'main']),
                (edited_source.replace('x:i32,y:i32', 'x:i32,x:i32'), 'E104', ['main']),
            ):
                old_entries = session._entries
                path.write_text(invalid)
                with observe() as seen:
                    failure = diagnostic(lambda: session.compile(path))
                assert failure == diagnostic(lambda: compile_fresh_stable(path))
                assert failure[0] == code and failure[3] == str(path), failure
                assert seen['source'] == bodies, summarized(seen)
                assert [fn.value for fn in seen['thaw']] == ['alpha'], summarized(seen)
                assert session._entries is old_entries

                path.write_text(edited_source)
                recovered, seen = compile_observed(session, path)
                assert_hits(recovered, seen, ['main'], ['alpha', 'beta'], [])

            # A valid image under the wrong key must neither skip checking nor
            # be decoded a second time by the ordinary lowered replay path.
            alpha, beta = (recovered.ir.functions[name].attrs['function_instance_id']
                           for name in ('alpha', 'beta'))
            session._entries[alpha] = replace(session._entries[alpha],
                                              body=session._entries[beta].body)
            repaired, seen = compile_observed(session, path)
            assert seen['source'] == seen['lower'] == ['alpha', 'main'], summarized(seen)
            assert [fn.value for fn in seen['thaw']] == ['beta', 'beta'], summarized(seen)
            assert seen['capture'] == seen['copy'] == ['alpha'], summarized(seen)
            assert repaired.source_body_skips == repaired.lowered_body_hits == 1
            assert repaired.ir.functions['beta'] is seen['thaw'][1]
            assert_parity(path, repaired)
            warm, seen = compile_observed(session, path)
            assert_hits(warm, seen, ['main'], ['alpha', 'beta'], [])
            session.close()
        ''')

    def test_imported_namespace_and_later_native_evidence_keep_source_checks(self):
        self.client(r'''
            lib = root / 'lib.crk'
            library = 'export fn helper(x:i32)->i32 { return x*2 }\n'
            path = root / 'main.crk'
            path.write_text('import lib.{helper}\n'
                            'fn leaf(x:i32)->i32 { return x+1 }\n'
                            'fn main()->i32 { return helper(leaf(7)) }\n')
            lib.write_text(library)
            session = FunctionReuseSession()

            def assert_warm():
                warm, seen = compile_observed(session, path)
                assert seen['source'] == ['main'], summarized(seen)
                assert warm.lowered_body_hits == 2
                assert_parity(path, warm)

            session.compile(path)
            assert_warm()

            # An unselected type enters the checker namespace. An unused
            # generic template instead changes source ownership during checking.
            for addition in ('type Hidden { value:i32 }\n',
                             'type Hidden(comptime T:Type) { value:T }\n'):
                lib.write_text(library + addition)
                changed, seen = compile_observed(session, path)
                assert seen['source'] == ['m1__helper', 'leaf', 'main'], summarized(seen)
                assert changed.lowered_body_hits == 2  # Lowered replay stays available.
                assert_parity(path, changed)
                lib.write_text(library)
                assert_warm()

            # The native-only generic never specializes and is visited after helper.
            # Its evidence must still veto any early reservation in the request.
            lib.write_text(library + 'fn hidden(comptime T:Type,x:T,a:mut NativeAllocator)->T { return x }\n')
            native, seen = compile_observed(session, path)
            assert seen['source'] == ['m1__helper', 'm1__hidden', 'leaf', 'main'], summarized(seen)
            assert not seen['thaw'] and not seen['capture'], summarized(seen)
            assert native.lowered_body_hits == 0 and not session._entries
            assert_parity(path, native)
            failure = diagnostic(lambda: reject_foreign_features(native.ir, 'direct Wasm'))
            fresh = compile_fresh_stable(path)
            assert failure == diagnostic(lambda: reject_foreign_features(fresh, 'direct Wasm'))
            assert failure[0] == 'E212' and failure[3] == str(lib), failure

            lib.write_text(library)
            cold, seen = compile_observed(session, path)
            assert seen['source'] == ['m1__helper', 'leaf', 'main'], summarized(seen)
            assert cold.lowered_body_hits == 0
            assert_warm()
            session.close()
        ''')

    def test_erased_policy_call_still_checks_current_policy(self):
        self.client(r'''
            policy = root / 'policies.crk'
            original = ('fn hash_key(k:i32)->u64 { return k as u64 }\n'
                        'fn equal_key(a:i32,b:i32)->bool { return a == b }\n'
                        'export keypolicy Key(i32) { hash:hash_key, equal:equal_key }\n')
            policy.write_text(original)
            path = root / 'main.crk'
            path.write_text('import policies.{Key}\n'
                            'fn probe()->bool { return key_policy_check(Key,i32) }\n')
            session = FunctionReuseSession()
            cold, seen = compile_observed(session, path)
            assert 'probe' in seen['source'] and 'probe' in seen['capture'], summarized(seen)
            assert cold.ir.functions['probe'].children[0].children[0].kind == 'literal'
            assert_parity(path, cold)

            warm, seen = compile_observed(session, path)
            assert 'probe' in seen['source'], summarized(seen)
            assert 'probe' in [fn.value for fn in seen['thaw']], summarized(seen)
            assert_parity(path, warm)

            old_entries = session._entries
            policy.write_text(original.replace('i32', 'u32'))
            with observe() as seen:
                failure = diagnostic(lambda: session.compile(path))
            assert failure == diagnostic(lambda: compile_fresh_stable(path))
            assert failure[0] == 'E184' and failure[3] == str(path), failure
            assert 'probe' in seen['source'] and not seen['thaw'], summarized(seen)
            assert session._entries is old_entries
            policy.write_text(original)

            restored, seen = compile_observed(session, path)
            assert 'probe' in seen['source'], summarized(seen)
            assert 'probe' in [fn.value for fn in seen['thaw']], summarized(seen)
            assert_parity(path, restored)
            session.close()
        ''')


if __name__ == "__main__":
    unittest.main()
