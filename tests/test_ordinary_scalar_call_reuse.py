"""Artifact replay of direct scalar calls follows current resolved dependencies."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLIENT = r'''
from contextlib import contextmanager, ExitStack
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.frontend.frontend import Checker, Fault
from crank_lang.incremental import incremental_functions as reuse
from crank_lang.ir.ir import Lowerer


path = root / 'main.crk'
session = CEmissionSession(reuse_unchanged_bundle=False)


def diagnostic(operation):
    try:
        operation()
    except Fault as fault:
        d = fault.diagnostic
        return d.code, d.message, d.hint, d.token.file, d.token.start, d.token.end
    raise AssertionError('Expected compiler diagnostic')


@contextmanager
def observe():
    seen = {key: [] for key in ('source', 'concrete', 'lower', 'thaw', 'ir')}
    block, lower, thaw, generate = Checker.block, Lowerer.node, reuse._thaw_lowered_body, CBackend.generate

    def observe_block(checker, body):
        fn = checker.current
        if fn is not None and fn.children is body:
            mode = 'source' if checker._analysis_reuse is None else 'concrete'
            seen[mode].append(fn.value)
        return block(checker, body)

    def observe_lower(lowerer, node, mapping):
        if node.kind == 'fn':
            seen['lower'].append(node.value)
        return lower(lowerer, node, mapping)

    def observe_thaw(image, **kwargs):
        fn = thaw(image, **kwargs)
        seen['thaw'].append(None if fn is None else fn.value)
        return fn

    def observe_generate(backend):
        seen['ir'].append(backend.ir)
        return generate(backend)

    with ExitStack() as stack:
        for obj, name, hook in (
            (Checker, 'block', observe_block), (Lowerer, 'node', observe_lower),
            (reuse, '_thaw_lowered_body', observe_thaw), (CBackend, 'generate', observe_generate),
        ):
            stack.enter_context(patch.object(obj, name, hook))
        yield seen


def bundle(output):
    return (output.source, output.manifest, output.native_header,
            tuple(output.native_modules.items()), output.native_entry)


def run(operation=None):
    if operation is None:
        operation = lambda: session.emit(path)
    with observe() as seen:
        result = operation()
    ir, = seen['ir']
    fresh = compile_fresh_stable(path)
    assert canonical_ir_sha256(ir) == canonical_ir_sha256(fresh)
    backend = CBackend(fresh)
    c, manifest = backend.generate()
    assert bundle(result) == (c, manifest, backend.native_header,
                              tuple(backend.native_modules.items()), backend.native_entry)
    return result, ir, seen


def assert_hit(seen, name='caller'):
    for phase in ('source', 'lower', 'thaw'):
        assert name not in seen[phase], (phase, seen[phase])


def assert_miss(seen, name='caller'):
    assert name in seen['source'] and name in seen['lower'], (seen['source'], seen['lower'])
    assert name not in seen['thaw'], seen['thaw']


def call_target(ir, name='caller'):
    call = ir.functions[name].children[-1].children[0]
    assert call.kind == 'call'
    head = call.children[0]
    assert head.kind == 'name' and head is not call and head.token is call.token
    assert head.value == call.attrs['callee']
    return head.value


def source_stamp(ir):
    attrs = ir.functions['caller'].attrs
    return tuple(attrs[field] for field in ('source_declaration_id', 'source_signature_sha256',
                                            'source_body_sha256', 'source_location_sha256'))


def assert_failure(code):
    entries, bodies, environment = session._functions._entries, session._bodies, session._environment
    observed = diagnostic(lambda: session.emit(path))
    assert observed == diagnostic(lambda: compile_fresh_stable(path))
    assert observed[0] == code, observed
    assert session._functions._entries is entries
    assert session._bodies is bodies and session._environment is environment
    return observed
'''


class OrdinaryScalarCallReuseTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\nroot = Path(__file__).parent\n'
                              + CLIENT + textwrap.dedent(body))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_warm_hits_and_leaf_caller_signature_and_transitive_edits(self):
        self.client(r'''
            lib = root / 'lib.crk'
            helper = ('export fn leaf(x:i32,p:i32)->i32 { return x+1 }\n'
                      'fn deeper(x:i32)->i32 { return x-1 }\n')
            entry = ('import lib.{leaf}\n'
                     'export fn caller(x:i32)->i32 { return leaf(x,2) }\n'
                     'fn unrelated(x:i32)->i32 { return x*2 }\n'
                     'fn main()->i32 { return leaf(5,2) }\n')
            lib.write_text(helper)
            path.write_text(entry)

            cold, _, seen = run()
            assert_miss(seen)
            assert cold.body_hits == 0
            unchanged, ir, seen = run()
            assert_hit(seen)
            assert_hit(seen, 'main')
            # Their concrete rechecks are carried under the unchanged interface.
            assert not {'caller', 'main'} & set(seen['concrete'])
            assert unchanged.body_hits == 5 and not seen['thaw'], (unchanged.body_hits, seen['thaw'])
            assert call_target(ir) == call_target(ir, 'main') == 'm1__leaf'
            assert bundle(unchanged) == bundle(cold)

            def invalidate():
                changed, ir, seen = run()
                assert_miss(seen)
                assert_hit(seen, 'unrelated')
                return changed, ir

            lib.write_text(helper.replace('x+1', 'x+4'))
            changed, ir = invalidate()
            assert changed.source != unchanged.source
            assert call_target(ir) == 'm1__leaf'
            fresh, _, seen = run()
            assert_hit(seen)
            assert bundle(fresh) == bundle(changed)

            current_helper = lib.read_text().replace('p:i32', 'q:i32')
            lib.write_text(current_helper)
            invalidate()
            entry = entry.replace('leaf(x,2)', 'leaf(x,3)')
            path.write_text(entry)
            invalidate()
            warm, _, seen = run()
            assert_hit(seen)

            lib.write_text(current_helper.replace('q:i32', 'q:mut i32'))
            observed = assert_failure('E111')
            assert observed[3] == str(path), observed
            lib.write_text(current_helper)
            recovered, _, seen = run()
            assert_hit(seen)
            assert bundle(recovered) == bundle(warm)

            # The unchanged caller's old leaf is now itself a caller. The
            # inner edge may warm, but that cannot authorize the outer edge.
            lib.write_text(current_helper.replace('return x+4', 'return deeper(x)'))
            invalidate()
            _, ir, seen = run()
            assert_miss(seen)
            assert_hit(seen, 'm1__leaf')
            assert call_target(ir, 'm1__leaf') == 'm1__deeper'

            # Inspecting requests retain owned mutable IR and ordinary source
            # checking. The unrelated existing scalar snapshot still shares.
            inspect, _, seen = run(lambda: session.compile(path))
            assert_miss(seen)
            snapshot = inspect.compilation.snapshot('unrelated')
            final, _, _ = run(lambda: session.compile(path))
            assert final.compilation.snapshot('unrelated') is snapshot
            session.close()
        ''')

    def test_resolution_retarget_mangling_and_shadowing(self):
        self.client(r'''
            (root / 'left.crk').write_text(
                'export fn keep()->i32 { return 7 }\n'
                'export fn leaf(x:i32)->i32 { return x+1 }\n')
            right_module = root / 'rght.crk'
            right_source = ('export fn also()->i32 { return 8 }\n'
                            'export fn leaf(x:i32)->i32 { return x+1 }\n')
            right_module.write_text(right_source)
            caller = 'export fn caller(x:i32)->i32 { return leaf(x) }\n'

            def warm(target):
                result, ir, seen = run()
                assert_hit(seen)
                assert call_target(ir) == target
                return result, ir

            # Same mangled spelling, signature and body, different declaration IDs.
            path.write_text('import left.{leaf}\n' + caller)
            run()
            left, left_ir = warm('m1__leaf')
            path.write_text('import rght.{leaf}\n' + caller)
            right, ir, seen = run()
            assert_miss(seen)
            assert call_target(ir) == 'm1__leaf' and right.source != left.source
            assert source_stamp(ir) == source_stamp(left_ir)
            warm('m1__leaf')

            # Keep both modules (including the old target) loaded. Retargeting
            # must check the actual current edge, not search for an old ID.
            right_module.write_text(right_source.replace('x+1', 'x+2'))
            imports = 'import left.{keep}\nimport rght.{also}\nimport left.{leaf}\n'
            path.write_text(imports + caller)
            run()
            _, left_ir = warm('m1__leaf')
            imports = imports.replace('import left.{leaf}', 'import rght.{leaf}')
            path.write_text(imports + caller)
            _, ir, seen = run()
            assert_miss(seen)
            assert call_target(ir) == 'm2__leaf'
            assert source_stamp(ir) == source_stamp(left_ir)
            _, right_ir = warm('m2__leaf')

            # The same target now lives under a different mangled name.
            keep, also, selected = imports.splitlines(keepends=True)
            imports = also + keep + selected
            path.write_text(imports + caller)
            _, ir, seen = run()
            assert_miss(seen)
            assert call_target(ir) == 'm1__leaf'
            assert source_stamp(ir) == source_stamp(right_ir)
            warm('m1__leaf')

            for shadowed in (caller.replace('x:i32', 'leaf:i32'),
                             caller.replace('return', 'let leaf=1 return')):
                path.write_text(imports + shadowed)
                observed = assert_failure('E205')
                assert observed[3] == str(path), observed
            path.write_text(imports + caller)
            warm('m1__leaf')
            session.close()
        ''')

    def test_generic_owning_native_and_intrinsic_boundaries(self):
        self.client(r'''
            source = ('fn leaf(x:i32)->i32 { return x+1 }\n'
                      'export fn caller(x:i32)->i32 { return leaf(x) }\n'
                      'fn identity(comptime T:Type,x:T)->T { return x }\n'
                      'fn generic(x:i32)->i32 { return identity(i32,x) }\n'
                      'fn with_owner(x:i32)->i32 { mut heap = system_allocator() let _ = buffer.fill(mut heap,1,7 as u8) return x }\n'
                      'fn owner_wrapper(x:i32)->i32 { return with_owner(x) }\n'
                      'fn intrinsic(x:i32)->i32 { print(x) return x }\n')
            path.write_text(source)
            run()
            warm, _, seen = run()
            assert_hit(seen)
            assert 'generic' in seen['source']
            assert 'generic' not in seen['thaw'] and 'generic' not in seen['lower']
            assert_miss(seen, 'owner_wrapper')
            assert_miss(seen, 'intrinsic')
            assert warm.body_hits > 0

            # Adding unused native-only evidence invalidates earlier hits.
            path.write_text(source + 'fn native_only(a:mut NativeAllocator)->i32 { return 1 }\n')
            native, _, seen = run()
            assert_miss(seen)
            assert not seen['thaw'] and native.body_hits == 0
            assert not session._functions._entries
            session.close()
        ''')


if __name__ == '__main__':
    unittest.main()
