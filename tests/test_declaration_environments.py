"""Carried function checks survive edits in modules the function cannot depend on."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]

PRELUDE = r'''
from pathlib import Path
from unittest.mock import patch
root = Path(__file__).parent
from crank_lang.incremental.incremental_functions import FunctionReuseSession, _Transaction
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from tools.bench.benchmark_semantic_session import canonical_ir_sha256

# main -> left -> shared, main -> right. left and right never see each other.
FILES = {
    'shared': 'module shared\n'
              'pub type Pair { first:i32, second:i32 }\n'
              'export fn sum(pair:ref Pair)->i32 { return pair.first + pair.second }\n',
    'left': 'module left\n'
            'import shared.{Pair,sum}\n'
            'export fn left_total(a:i32)->i32 { let pair = Pair {first:a,second:2} return left_sum(ref pair) }\n'
            'fn left_sum(pair:ref Pair)->i32 { return sum(ref pair) }\n',
    'right': 'module right\n'
             'pub type Box { data:Buffer(u8) }\n'
             'export fn twice(comptime T:Type, value:T)->T { return value }\n'
             'export fn pack(data:Buffer(u8))->Box { return Box {data:move data} }\n'
             'export fn width(box:ref Box)->i32 { return box.data.len as i32 }\n',
    'main': 'import "base:mem"\n'
            'import left.{left_total}\n'
            'import right.{pack,width,twice}\n'
            'error Error { include mem.Error }\n'
            'fn run()->Error!i32 { mut heap = system_allocator() \n'
            '    mut data = try buffer(u8,mut heap,2)\n'
            '    let box = pack(move data)\n'
            '    return width(ref box) + left_total(twice(i32,3))\n'
            '}\n'
            'fn main()->i32 { return run() catch 99 }\n',
}
LEFT, RIGHT, SHARED, TOP = {'left_total', 'left_sum'}, {'pack', 'width'}, {'sum'}, {'run', 'main'}
ALL = LEFT | RIGHT | SHARED | TOP
main = root / 'main.crk'

def edited(**edits):
    """FILES with one (old, new) replacement per named module; every anchor occurs."""
    files = dict(FILES)
    for name, (old, new) in edits.items():
        assert old in files[name], (name, old)
        files[name] = files[name].replace(old, new)
    return files

def write(files=FILES):
    for name, text in files.items():
        (root / f'{name}.crk').write_text(text)

def fresh():
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(main)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint)
    return lower(checker, stable_bindings=True)

def output(ir):
    c = CBackend(ir)
    return canonical_ir_sha256(ir), c.generate(), c.native_header, DirectWasmBackend(ir).generate()

def names(functions):
    return {function.split('__')[-1] for function in functions}

def compile(session):
    """The functions whose recheck was carried; the result equals a fresh compile."""
    skipped = {'body': [], 'ownership': []}
    body, ownership = _Transaction.skip_body_check, _Transaction.skip_ownership
    def skip_body(self, function, checker):
        result = body(self, function, checker)
        if result: skipped['body'].append(function.value)
        return result
    def skip_ownership(self, function, ir):
        result = ownership(self, function, ir)
        if result: skipped['ownership'].append(function.value)
        return result
    with patch.object(_Transaction, 'skip_body_check', skip_body), \
         patch.object(_Transaction, 'skip_ownership', skip_ownership):
        result = session.compile(main)
    assert skipped['body'] == skipped['ownership'], skipped
    assert output(result.ir) == output(fresh())
    return names(skipped['body']) & ALL

def failure(action):
    try: action()
    except Fault as error:
        d = error.diagnostic
        return d.code, d.message, d.token.file, d.token.start
    raise AssertionError('expected a diagnostic')

def warm(files=FILES):
    write(files)
    session = FunctionReuseSession()
    assert compile(session) == set()
    return session
'''


class DeclarationEnvironmentTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(PRELUDE + textwrap.dedent(body))
            result = subprocess.run([sys.executable, '-I', '-S',
                                     str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_edits_recheck_only_modules_that_can_see_them(self):
        self.client('''
            session = warm()
            assert compile(session) == ALL
            cases = {
                'record layout': (edited(right=('data:Buffer(u8) }\\n', 'data:Buffer(u8), spare:i32 }\\n')), None),
                'signature': (edited(right=('width(box:ref Box)->i32 { return box.data.len as i32 }',
                                            'width(box:ref Box)->i64 { return box.data.len as i64 }'),
                                     main=('width(ref box)', '(width(ref box) as i32)')), LEFT | SHARED),
                'generic body': (edited(right=('{ return value }', '{ let copy = value return copy }')),
                                 LEFT | SHARED),
                'location only': (edited(right=('pub type Box', '// note\\npub type Box')), LEFT | SHARED),
                'new declaration': (edited(right=('module right\\n', 'module right\\nfn spare()->i32 { return 0 }\\n')),
                                    LEFT | SHARED),
                # Only the root changes, and nothing imports the root.
                'root interface': (edited(main=('fn main()', 'fn extra()->i32 { return 1 }\\nfn main()')),
                                   LEFT | RIGHT | SHARED),
                # A transitive import: left does, right does not see shared.
                'shared layout': (edited(shared=('second:i32 }', 'second:i32, third:i32 }'),
                                         left=('second:2}', 'second:2,third:0}')), RIGHT),
                # left_sum itself is unchanged and names Pair only through its import.
                'callee signature': (edited(shared=('sum(pair:ref Pair)', 'sum(items:ref Pair)')) | {
                    'shared': FILES['shared'].replace('sum(pair:ref Pair)->i32 { return pair.first + pair.second }',
                                                      'sum(items:ref Pair)->i32 { return items.first + items.second }')},
                    RIGHT),
            }
            files, _ = cases['record layout']
            files['right'] = files['right'].replace('{data:move data}', '{data:move data,spare:0}')
            cases['record layout'] = files, LEFT | SHARED
            for name, (files, expected) in cases.items():
                write()
                compile(session)
                assert compile(session) == ALL, name
                write(files)
                found = compile(session)
                assert found == expected, (name, found)
                assert compile(session) == ALL, name
            session.close()
        ''')

    def test_an_unrelated_edit_still_reports_errors_in_carried_functions(self):
        self.client('''
            session = warm()
            compile(session)
            before = session._entries
            breaks = {
                'type': edited(shared=('second:i32 }', 'second:i64 }')),
                'interface': edited(shared=('sum(pair:ref Pair)', 'sum(pair:ref Pair, by:i32)')),
                'visibility': edited(shared=('export fn sum', 'fn sum')),
                'ownership': edited(main=('return width(ref box)', 'let gone = move box return width(ref box)')),
            }
            for name, files in breaks.items():
                # An unrelated interface edit comes with each error.
                files['right'] = files['right'].replace('module right', 'module right // note')
                write(files)
                assert failure(lambda: session.compile(main)) == failure(fresh), name
                assert session._entries is before, name
            write()
            assert compile(session) == ALL
            session.close()
        ''')

    def test_impls_and_import_order_reach_every_function(self):
        self.client('''
            # right now declares an impl: it can act on functions that never import it.
            derived = FILES['right'].replace('pub type Box', 'type Mark { id:i32 }\\nimpl Equal for Mark from fields\\npub type Box')
            session = warm()
            compile(session)
            write({**FILES, 'right': derived})
            assert compile(session) == set()
            assert compile(session) == ALL
            write({**FILES, 'right': derived.replace('pub type Box', '// note\\npub type Box')})
            assert compile(session) == set()
            # Removing the impl is as visible as adding it.
            write()
            assert compile(session) == set()
            assert compile(session) == ALL
            # Loading right first renumbers the declarations of left and shared.
            write(edited(main=('import left.{left_total}\\nimport right.{pack,width,twice}\\n',
                               'import right.{pack,width,twice}\\nimport left.{left_total}\\n')))
            assert compile(session) == set()
            session.close()
        ''')

    def test_environment_of_synthesized_and_unknown_functions_is_the_program(self):
        self.client('''
            from crank_lang.incremental.query_graph import DeclarationEnvironments
            def build(right='2', sources=None, order=('main', 'left', 'right'), edges=None):
                sources = sources or dict.fromkeys(order, '')
                digests = {'main': '0', 'left': '1', 'right': right}
                return DeclarationEnvironments(
                    tuple((name, digests[name]) for name in order),
                    edges or [('main', 'left'), ('main', 'right')], sources, 'main', bundled=set())
            def key(module, name, declared='f'):
                return ((module, '', 'fn', declared), ()), name
            base, moved = build(), build(right='3')
            def same(a, b, *spelled): return a.of(key(*spelled)) == b.of(key(*spelled))
            assert same(base, moved, 'left', 'm1__f')
            assert not same(base, moved, 'right', 'm2__f')
            assert not same(base, moved, 'main', 'f')
            # A specialised copy, a number that is not the module's, a module not loaded.
            for spelled in (('left', 'm1__f__for_mut_0'), ('left', 'm2__f'), ('gone', 'm1__f')):
                assert not same(base, moved, *spelled), spelled
            # An ambient word, and a module no import names.
            words = {'main': '', 'left': '', 'right': 'impl Equal for X from fields'}
            assert not same(build(sources=words), build('3', words), 'left', 'm1__f')
            loose = [('main', 'left')]
            assert not same(build(edges=loose), build('3', edges=loose), 'left', 'm1__f')
            # The same files under another resolution are another environment.
            chained = [('main', 'left'), ('left', 'right'), ('main', 'right')]
            assert not same(base, build(edges=chained), 'left', 'm1__f')
            swapped = build(order=('main', 'right', 'left'))
            assert base.of(key('left', 'm1__f')) != swapped.of(key('left', 'm2__f'))
            keys = frozenset({key('left', 'm1__f'), key('right', 'm2__f')})
            assert moved.carried(None) == frozenset()
            assert build().carried((base, keys)) is keys
            assert moved.carried((base, keys)) == {key('left', 'm1__f')}
        ''')

    def test_warm_operand_type_guard_survives_unrelated_edits(self):
        self.client(f'''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            fixtures = Path({str(ROOT / 'tests/pass')!r})
            def bundle(emission):
                return (emission.source, emission.manifest, emission.native_header,
                        emission.native_modules, emission.native_entry)
            session = CEmissionSession(reuse_unchanged_bundle=False)
            (root / 'aside.crk').write_text('module aside\\nexport fn aside_value()->i32 {{ return 1 }}\\n')
            for name in ('return-void-call', 'map-dense', 'iteration-for-mut', 'map-errors'):
                session.clear()
                source = root / (name + '.crk')
                source.write_text('import aside.{{aside_value}}\\n' + (fixtures / source.name).read_text())
                (root / 'aside.crk').write_text('module aside\\nexport fn aside_value()->i32 {{ return 1 }}\\n')
                cold = session.emit(source)
                warm = session.emit(source)
                assert not warm.bundle_reused and session._functions._entries.work[1] > 0, name
                assert bundle(warm) == bundle(cold), name
                # The guarded functions must stay checked when others are carried.
                (root / 'aside.crk').write_text(
                    'module aside\\npub type Extra {{ id:i32 }}\\nexport fn aside_value()->i32 {{ return 1 }}\\n')
                edited = session.emit(source)
                session.clear()
                assert bundle(edited) == bundle(session.emit(source)), name
            session.close()
        ''')


if __name__ == '__main__':
    unittest.main()
