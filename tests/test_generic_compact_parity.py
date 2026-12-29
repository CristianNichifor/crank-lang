"""Generic compact replay must preserve fresh diagnostics, IR and every C artifact."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLIENT = r'''
from contextlib import ExitStack, contextmanager
from unittest.mock import patch
from crank_lang.backends.c.backend import CBackend
from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.frontend.frontend import Checker, Fault
from crank_lang.ir.ir import Lowerer
from crank_lang.incremental import incremental_functions as reuse

path = root / 'main.crk'
session = CEmissionSession(reuse_unchanged_bundle=False)

@contextmanager
def observe():
    seen = {key: [] for key in ('source', 'lower', 'thaw', 'ir')}
    block, lower = Checker.block, Lowerer.node
    thaw, generate = reuse._thaw_lowered_body, CBackend.generate
    def check(checker, body):
        fn = checker.current
        if fn is not None and fn.children is body and checker._analysis_reuse is None:
            seen['source'].append(fn.value)
        return block(checker, body)
    def node(lowerer, value, mapping):
        if value.kind == 'fn': seen['lower'].append(value.value)
        return lower(lowerer, value, mapping)
    def decode(image, **kwargs):
        result = thaw(image, **kwargs)
        seen['thaw'].append(None if result is None else result.value)
        return result
    def emit(backend):
        seen['ir'].append(backend.ir)
        return generate(backend)
    with ExitStack() as stack:
        for obj, name, hook in ((Checker, 'block', check), (Lowerer, 'node', node),
                                (reuse, '_thaw_lowered_body', decode), (CBackend, 'generate', emit)):
            stack.enter_context(patch.object(obj, name, hook))
        yield seen

def bundle(result):
    return (result.source, result.manifest, result.native_header,
            tuple(result.native_modules.items()), result.native_entry)

def run(operation=None):
    with observe() as seen:
        result = session.emit(path) if operation is None else operation()
    ir, = seen['ir']
    fresh = compile_fresh_stable(path)
    assert canonical_ir_sha256(ir) == canonical_ir_sha256(fresh)
    backend = CBackend(fresh)
    source, manifest = backend.generate()
    assert bundle(result) == (source, manifest, backend.native_header,
                             tuple(backend.native_modules.items()), backend.native_entry)
    return result, ir, seen

def hit(seen, name='caller'):
    assert name in seen['source'], seen['source']
    assert name not in seen['lower'] and name not in seen['thaw'], (seen['lower'], seen['thaw'])

def miss(seen, name='caller'):
    assert name in seen['source'] and name in seen['lower'], (seen['source'], seen['lower'])
    assert name not in seen['thaw'], seen['thaw']

def target(ir, name='caller'):
    call = ir.functions[name].children[-1].children[0]
    assert call.kind == 'call'
    head = call.children[0]
    assert head.kind == 'name' and head.value == call.attrs['callee']
    return head.value

def diagnostic(operation):
    try: operation()
    except Fault as fault:
        d = fault.diagnostic
        return (d.code, d.message, d.hint, d.token.file, d.token.start, d.token.end,
                d.token.line, d.token.col, d.token.kind, d.token.text)
    raise AssertionError('expected diagnostic')

def failure():
    entries, bodies, environment = session._functions._entries, session._bodies, session._environment
    actual = diagnostic(lambda: session.emit(path))
    assert actual == diagnostic(lambda: compile_fresh_stable(path)), actual
    assert session._functions._entries is entries
    assert session._bodies is bodies and session._environment is environment
    return actual
'''


class GenericCompactParityTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\nroot = Path(__file__).parent\n'
                              + CLIENT + textwrap.dedent(body))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_generic_revisions_type_arguments_and_failed_signature_rollback(self):
        self.client(r'''
            lib = root / 'lib.crk'
            generic = 'export fn identity(comptime T:Type,x:T)->T { return x }\n'
            caller = 'export fn caller(x:i32)->i32 { return identity(i32,x) }\n'
            lib.write_text(generic)
            path.write_text('import lib.{identity}\n' + caller)
            run()
            warm, _, seen = run()
            hit(seen)
            for revised in (generic.replace('return x', 'let y=x return y'),
                            generic.replace('comptime T:Type,x:T)->T', 'comptime U:Type,x:U)->U')):
                lib.write_text(revised)
                changed, _, seen = run()
                miss(seen)
                again, _, seen = run()
                hit(seen)
                assert bundle(again) == bundle(changed)
            good = lib.read_text()
            lib.write_text(good.replace('return x', 'return true'))
            failure()
            lib.write_text(good)
            restored, _, seen = run()
            hit(seen)
            assert bundle(restored) == bundle(again)
            lib.write_text(good.replace('x:U', 'x:mut U'))
            assert failure()[0] in {'E111', 'E172'}
            lib.write_text(good)
            recovered, _, seen = run()
            hit(seen)
            assert bundle(recovered) == bundle(again)

            # The caller still returns i32, but the selected specialization is i64.
            path.write_text(('import lib.{identity}\n' + caller).replace(
                'identity(i32,x)', 'identity(i64,x as i64) as i32'))
            _, _, seen = run()
            miss(seen)
            run()
            # Restore the admitted type argument after the conservative fallback.
            path.write_text('import lib.{identity}\n' + caller)
            run()
            _, _, seen = run()
            hit(seen)
            session.close()
        ''')

    def test_comptime_constraint_revisions_and_diagnostic_rollback(self):
        self.client(r'''
            lib = root / 'lib.crk'
            generic = ('export fn step(comptime N:usize,x:i32)->i32 '
                       'where N<=8 { return x }\n')
            lib.write_text(generic)
            path.write_text('import lib.{step}\nexport fn caller(x:i32)->i32 { return step(3,x) }\n')
            run()
            warm, _, seen = run()
            hit(seen)
            lib.write_text(generic.replace('N<=8', 'N<=4'))
            revised, _, seen = run()
            miss(seen)
            _, _, seen = run()
            hit(seen)
            lib.write_text(generic.replace('N<=8', 'N<=2'))
            failure()
            lib.write_text(generic.replace('N<=8', 'N<=4'))
            recovered, _, seen = run()
            hit(seen)
            assert bundle(recovered) == bundle(revised)
            # A different valid substitution must not reuse the previous call.
            path.write_text(path.read_text().replace('step(3,x)', 'step(2,x)'))
            changed, _, seen = run()
            miss(seen)
            _, _, seen = run()
            hit(seen)
            session.close()
        ''')

    def test_registration_order_import_retarget_and_emission_rollback(self):
        self.client(r'''
            left, right = root / 'left.crk', root / 'rght.crk'
            generic = ('export fn keep()->i32 { return 7 }\n'
                       'export fn identity(comptime T:Type,x:T)->T { return x }\n')
            left.write_text(generic)
            right.write_text(generic.replace('keep', 'also').replace('return x', 'return x+x'))
            imports = ('import left.{keep}\nimport rght.{also}\n'
                       'import left.{identity}\n')
            caller = 'export fn caller(x:i32)->i32 { return identity(i32,x) }\n'
            extra = 'fn extra(x:i64)->i64 { return ' + 'x'.ljust(15) + ' }\n'
            path.write_text(imports + extra + caller)
            run()
            before, ir, seen = run()
            hit(seen)
            old = target(ir)
            # New i64 registration precedes the unchanged i32 caller's recipe.
            extra = extra.replace('x'.ljust(15), 'identity(i64,x)')
            path.write_text(imports + extra + caller)
            reordered, ir, seen = run()
            hit(seen)
            assert target(ir) != old, (target(ir), old)
            stable, _, seen = run()
            hit(seen)
            assert bundle(stable) == bundle(reordered)

            # Identically spelled imports must resolve to the current declaration.
            imports = imports.replace('import left.{identity}', 'import rght.{identity}')
            path.write_text(imports + extra + caller)
            retargeted, _, seen = run()
            miss(seen)
            assert retargeted.source != before.source
            warm, _, seen = run()
            hit(seen)
            entries, bodies, environment = session._functions._entries, session._bodies, session._environment
            # Fail after successful replay and C generation, before publication.
            with patch.object(CBackend, 'helper_source', side_effect=RuntimeError('emission failed')):
                try: session.emit(path)
                except RuntimeError as error: assert str(error) == 'emission failed'
                else: raise AssertionError('expected emission failure')
            assert session._functions._entries is entries
            assert session._bodies is bodies and session._environment is environment
            recovered, _, seen = run()
            hit(seen)
            assert bundle(recovered) == bundle(warm)
            session.close()
        ''')

    def test_comptime_expression_fallback_and_inspection_transitions(self):
        self.client(r'''
            generic = 'fn identity(comptime T:Type,x:T)->T { return x }\n'
            path.write_text(generic + 'fn caller(x:i32)->i32 { return identity(i32,x) }\n')
            run()
            warm, _, seen = run()
            hit(seen)
            inspecting, _, seen = run(lambda: session.compile(path))
            miss(seen)
            snapshot = inspecting.compilation.snapshot('caller')
            inspecting.ir.functions['caller'].children.clear()
            inspecting.manifest.clear()
            inspecting.native_modules['poison'] = 'poison'
            again, _, seen = run(lambda: session.compile(path))
            assert again.compilation.snapshot('caller') is snapshot
            assert 'caller' in seen['source'] and 'caller' in seen['thaw']
            assert bundle(again) == bundle(warm)
            promoted, _, seen = run()
            assert 'caller' in seen['source'] and 'caller' in seen['thaw']
            assert bundle(promoted) == bundle(warm)
            compact, _, seen = run()
            hit(seen)
            assert bundle(compact) == bundle(warm)

            # Valid affine comptime expressions stay on the ordinary image path.
            path.write_text('fn step(comptime N:usize,x:i32)->i32 where N<=8 { return x }\n'
                            'fn caller(x:i32)->i32 { return step(1+2,x) }\n')
            run()
            expression, _, seen = run()
            assert 'caller' in seen['source'] and 'caller' in seen['thaw']
            assert 'caller' not in seen['lower']
            repeated, _, seen = run()
            assert 'caller' in seen['thaw']
            assert bundle(repeated) == bundle(expression)
            session.close()
        ''')

    def test_byte_replay_repeated_calls_and_both_loaded_import_retarget(self):
        self.client(r'''
            generic = ('export fn keep()->i32 { return 7 }\n'
                       'export fn identity(comptime T:Type,x:T)->T { return x }\n')
            (root / 'left.crk').write_text(generic)
            (root / 'rght.crk').write_text(generic.replace('keep', 'also').replace('return x', 'return x+x'))
            imports = ('import left.{keep}\nimport rght.{also}\n'
                       'import left.{identity}\n')
            # Runtime i64 parameters keep the caller on byte replay. Registration
            # visits i64, i32, then the already registered i64 specialization.
            caller = ('fn caller(x:i64)->i64 { let a=identity(i64,x) '
                      'let b=identity(i32,1) return identity(i64,a)+b as i64 }\n')
            path.write_text(imports + caller)
            run()
            before, _, seen = run()
            assert 'caller' in seen['source'] and 'caller' in seen['thaw']
            assert 'caller' not in seen['lower']
            path.write_text(imports.replace('import left.{identity}', 'import rght.{identity}') + caller)
            changed, _, seen = run()
            miss(seen)
            assert changed.source != before.source
            after, _, seen = run()
            assert 'caller' in seen['source'] and 'caller' in seen['thaw']
            assert bundle(after) == bundle(changed)
            session.close()
        ''')


if __name__ == '__main__':
    unittest.main()
