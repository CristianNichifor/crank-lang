"""Artifact-only scalar replay reuses immutable facts, not mutable syntax."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLIENT = r'''
from contextlib import contextmanager, ExitStack
import copy
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
from crank_lang.backends.c.emitted_c import CEmission, CEmissionSession
from crank_lang.frontend.frontend import Checker, Fault, Node, Token
from crank_lang.frontend import generic_data
from crank_lang.incremental import incremental_functions as reuse
from crank_lang.ir import ir as ir_module
from crank_lang.ir.ir import Lowerer
from crank_lang.incremental.liveness_sidecar import _ScalarBody


path = root / 'main.crk'
source = ('fn alpha(x:i32)->i32 { let n=x-1 return n }\n'
          'fn beta(x:i32)->i32 { return x*2147483647 }\n'
          # Division keeps this driver outside the compact replay grammar.
          'fn main()->i32 { return alpha(beta(1)) / 1 }\n')
leaves = {'alpha', 'beta'}
path.write_text(source)
session = CEmissionSession(reuse_unchanged_bundle=False)


def bundle(output):
    return (output.source, output.manifest, output.native_header,
            tuple(output.native_modules.items()), output.native_entry)


def assert_fresh(result, ir):
    fresh = compile_fresh_stable(path)
    assert canonical_ir_sha256(ir) == canonical_ir_sha256(fresh)
    backend = CBackend(fresh)
    c, manifest = backend.generate()
    assert bundle(result) == (c, manifest, backend.native_header,
                              tuple(backend.native_modules.items()), backend.native_entry)


def diagnostic(operation):
    try:
        operation()
    except Fault as fault:
        d = fault.diagnostic
        return d.code, d.message, d.hint, d.token.file, d.token.start, d.token.end
    raise AssertionError('Expected compiler diagnostic')


@contextmanager
def observe():
    seen = {key: [] for key in ('visits', 'concrete', 'copy', 'lower', 'thaw', 'capture', 'ir')}
    checkers, source_roots, preconcrete = [], {}, {}
    seen['source'], seen['preconcrete'] = source_roots, preconcrete
    check, block, lower = Checker.check, Checker.block, Lowerer.node
    deepcopy, generate = copy.deepcopy, CBackend.generate
    thaw, capture = reuse._thaw_lowered_body, reuse._capture_lowered_body

    def observe_check(checker):
        if not checkers:
            source_roots.update((fn.value, (fn, fn.token, fn.children, tuple(fn.children)))
                                for fn in checker.program.children if fn.kind == 'fn')
        else:
            preconcrete.update((fn.value, fn.children) for fn in checker.program.children
                               if fn.kind == 'fn')
        checkers.append(checker)
        return check(checker)

    def observe_block(checker, body):
        if body is checker.current.children:
            seen['visits' if checker is checkers[0] else 'concrete'].append(checker.current.value)
        return block(checker, body)

    def observe_copy(value, *args, **kwargs):
        if type(value) is Node and value.kind == 'fn':
            seen['copy'].append(value.value)
        else:
            for name, (_, _, body, _) in source_roots.items():
                if value is body:
                    seen['copy'].append(name)
        return deepcopy(value, *args, **kwargs)

    def observe_lower(lowerer, node, mapping):
        if node.kind == 'fn':
            seen['lower'].append(node.value)
        return lower(lowerer, node, mapping)

    def observe_thaw(image, **kwargs):
        fn = thaw(image, **kwargs)
        seen['thaw'].append(None if fn is None else fn.value)
        return fn

    def observe_capture(fn):
        seen['capture'].append(fn.value)
        return capture(fn)

    def observe_generate(backend):
        seen['ir'].append(backend.ir)
        return generate(backend)

    with ExitStack() as stack:
        for obj, name, hook in (
            (Checker, 'check', observe_check), (Checker, 'block', observe_block),
            (copy, 'deepcopy', observe_copy), (Lowerer, 'node', observe_lower),
            (ir_module, 'clone_ast', observe_copy), (generic_data, 'clone_ast', observe_copy),
            (reuse, '_thaw_lowered_body', observe_thaw),
            (reuse, '_capture_lowered_body', observe_capture),
            (CBackend, 'generate', observe_generate),
        ):
            stack.enter_context(patch.object(obj, name, hook))
        yield seen


def emit():
    with observe() as seen:
        result = session.emit(path)
    assert type(result) is CEmission and not hasattr(result, 'ir')
    ir, = seen['ir']
    assert_fresh(result, ir)
    return result, ir, seen


def mutable_ids(root):
    pending, identities = [root], set()
    while pending:
        value = pending.pop()
        if type(value) in (Node, Token, dict, list, set):
            if id(value) in identities:
                continue
            identities.add(id(value))
            pending.extend(vars(value).values() if type(value) in (Node, Token) else
                           value.values() if type(value) is dict else value)
        elif type(value) is tuple:
            pending.extend(value)
    return identities


def assert_owned_hits(seen, ir, names):
    for phase in ('visits', 'lower', 'concrete', 'copy', 'thaw', 'capture'):
        assert not names.intersection(seen[phase]), (phase, seen[phase])
    for name in names:
        original, _token, body, statements = seen['source'][name]
        assert seen['preconcrete'][name] is body and ir.functions[name] is original
        # The liveness/drop pass replaces the outer list, not its statements.
        assert len(ir.functions[name].children) == len(statements)
        assert all(got is expected for got, expected in zip(ir.functions[name].children, statements))


def cached_shapes(entries):
    shapes = {entry.key[1]: entry.body for entry in entries.values()}
    assert shapes.keys() == leaves
    assert all(type(body) is _ScalarBody for body in shapes.values())
    return shapes
'''


class ScalarImmutableReplayTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\nroot = Path(__file__).parent\n'
                              + CLIENT + textwrap.dedent(body))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_artifact_hits_use_the_current_parsed_body_without_thaw_or_copy(self):
        self.client(r'''
            from dataclasses import replace

            cold, cold_ir, cold_seen = emit()
            assert cold_seen['visits'] == ['alpha', 'beta', 'main'], cold_seen['visits']
            assert cold.body_hits == 0 and not cold_seen['thaw']
            cold_entries = session._functions._entries

            warm, warm_ir, seen = emit()
            assert not seen['thaw'], seen['thaw']
            assert seen['visits'] == ['main'], seen['visits']
            assert not cold_seen['capture']
            cold_shapes = cached_shapes(cold_entries)
            assert warm.body_hits == 2 and bundle(warm) == bundle(cold)
            assert_owned_hits(seen, warm_ir, leaves)
            # The first parsed declaration initially shares the program token.
            # Replay preserves only the detached-token convention, not a full clone.
            assert warm_ir.program.token is seen['source']['alpha'][1]
            assert warm_ir.functions['alpha'].token is not warm_ir.program.token
            warm_shapes = cached_shapes(session._functions._entries)
            for name in leaves:
                assert warm_shapes[name] is cold_shapes[name]
                assert mutable_ids(warm_ir.functions[name]).isdisjoint(
                    mutable_ids(cold_ir.functions[name]))
            warm_ir.functions['alpha'].children.clear()

            # Same-width edit keeps the other source key and positions stable.
            path.write_text(source.replace('2147483647', '2147483646'))
            edited, edited_ir, seen = emit()
            assert seen['visits'] == seen['lower'] == ['beta', 'main'], (seen['visits'], seen['lower'])
            assert not seen['thaw'] and not seen['capture']
            assert edited.body_hits == 1 and edited.source != warm.source
            assert_owned_hits(seen, edited_ir, {'alpha'})
            updated = cached_shapes(session._functions._entries)
            assert updated['alpha'] is warm_shapes['alpha']
            assert updated['beta'] != warm_shapes['beta']

            # Even with a matching key, a mismatched immutable operand has
            # no authority to alter or skip the ordinary source/lowering path.
            key = edited_ir.functions['beta'].attrs['function_instance_id']
            shape = updated['beta']
            bad_shape = replace(shape, nodes=(*shape.nodes[:-1], replace(shape.nodes[-1], value=0)))
            entry = session._functions._entries[key]
            session._functions._entries[key] = replace(entry, body=bad_shape)
            block = Checker.block

            def assert_untyped_fallback(checker, body):
                fn = checker.current
                if (fn.value == 'beta' and fn.children is body
                        and 'function_instance_id' not in fn.attrs):
                    expression = body[0].children[0]
                    assert 'resolved' not in expression.attrs
                    assert all('resolved' not in operand.attrs for operand in expression.children)
                return block(checker, body)

            with patch.object(Checker, 'block', assert_untyped_fallback):
                repaired, repaired_ir, seen = emit()
            assert seen['visits'] == seen['lower'] == ['beta', 'main']
            assert not seen['thaw'] and bundle(repaired) == bundle(edited)
            assert_owned_hits(seen, repaired_ir, {'alpha'})
            assert cached_shapes(session._functions._entries)['beta'] == shape
            session.close()
        ''')

    def test_inspection_is_detached_and_failed_edits_do_not_publish(self):
        self.client(r'''
            emit()
            warm, warm_ir, _ = emit()

            previous_entries = session._functions._entries
            previous_bodies = session._bodies
            previous_environment = session._environment
            # Earlier alpha can use its certificate even when a later
            # source body fails its signed literal range check.
            path.write_text(source.replace('2147483647', '2147483648'))
            with observe() as seen:
                failure = diagnostic(lambda: session.emit(path))
            assert failure == diagnostic(lambda: compile_fresh_stable(path))
            assert failure[0] == 'E103' and failure[3] == str(path), failure
            assert seen['visits'] == ['beta', 'main'] and not seen['lower']
            assert not seen['thaw'] and not seen['ir']
            assert session._functions._entries is previous_entries
            assert session._bodies is previous_bodies
            assert session._environment is previous_environment

            path.write_text(source.replace('2147483647', '2147483646'))
            with patch.object(CBackend, 'helper_source', side_effect=RuntimeError('emission failed')):
                try:
                    session.emit(path)
                except RuntimeError as error:
                    assert str(error) == 'emission failed'
                else:
                    raise AssertionError('expected failed emission')
            assert session._functions._entries is previous_entries
            assert session._bodies is previous_bodies
            assert session._environment is previous_environment
            path.write_text(source)
            recovered, recovered_ir, seen = emit()
            assert recovered.body_hits == 2 and bundle(recovered) == bundle(warm)
            assert_owned_hits(seen, recovered_ir, leaves)

            with observe() as seen:
                inspecting = session.compile(path)
            assert seen['visits'] == seen['lower'] == ['alpha', 'beta', 'main']
            assert not inspecting.compilation.source_body_skips
            assert inspecting.compilation.lowered_body_hits == 0
            assert inspecting.body_hits == 2
            assert_fresh(inspecting, inspecting.ir)
            for name in leaves:
                assert mutable_ids(inspecting.ir.functions[name]).isdisjoint(
                    mutable_ids(warm_ir.functions[name]))
            inspecting.ir.functions['alpha'].children.clear()
            inspecting.manifest.clear()
            inspecting.native_modules['poison'] = 'poison'
            after_inspection, _, seen = emit()
            assert seen['thaw'] == ['alpha', 'beta']
            assert bundle(after_inspection) == bundle(warm)
            warm_again, warm_again_ir, seen = emit()
            assert not seen['thaw'] and bundle(warm_again) == bundle(warm)
            assert_owned_hits(seen, warm_again_ir, leaves)
            session.close()
        ''')


if __name__ == '__main__':
    unittest.main()
