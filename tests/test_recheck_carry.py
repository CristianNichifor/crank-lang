"""Concrete functions carry their post-lowering checks across body edits."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]

PRELUDE = '''
    from crank_lang.incremental.incremental_functions import FunctionReuseSession, _Transaction
    from crank_lang.frontend.modules import ModuleLoader
    from crank_lang.ir.ir import lower
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
    from crank_lang.frontend.frontend import Fault
    from tools.bench.benchmark_semantic_session import canonical_ir_sha256
    from unittest.mock import patch

    SHAPES = (
        'module shapes\\n'
        'pub type Pair { first:i32, second:i32 }\\n'
        'pub enum Outcome { Empty, Scalar(i32), Owned(Buffer(u8)) }\\n'
        'export fn identity(comptime T:Type, value:T)->T { return value }\\n'
        'export fn make(value:i32)->Pair { return Pair {first:value,second:value+1} }\\n'
        'export fn total(pair:ref Pair)->i32 { return pair.first + pair.second }\\n'
        'export fn bump(pair:mut Pair) { pair.first = pair.first + 1 }\\n'
        'export fn wrap(data:Buffer(u8))->Outcome { return Outcome.Owned(move data) }\\n'
        'export fn weigh(outcome:Outcome)->i32 {\\n'
        '    match move outcome {\\n'
        '        Outcome.Empty { return 1 }\\n'
        '        Outcome.Scalar(value) { return value }\\n'
        '        Outcome.Owned(data) { return data.len as i32 }\\n'
        '    }\\n'
        '}\\n')
    MAIN = (
        'import "base:mem"\\n'
        'import shapes.{Pair,Outcome,identity,make,total,bump,wrap,weigh}\\n'
        'error Error { include mem.Error }\\n'
        'fn run()->Error!i32 { mut heap = system_allocator() \\n'
        '    mut pair = make(identity(i32,3))\\n'
        '    bump(mut pair)\\n'
        '    mut data = try buffer(u8,mut heap,2)\\n'
        '    data[0] = 4\\n'
        '    return total(ref pair) + weigh(wrap(move data))\\n'
        '}\\n'
        'fn main()->i32 { return run() catch 99 }\\n')
    AGGREGATES = ('make', 'total', 'bump', 'wrap', 'weigh', 'run')

    shapes, main = root / 'shapes.crk', root / 'main.crk'

    def write(shapes_text=SHAPES, main_text=MAIN):
        shapes.write_text(shapes_text)
        main.write_text(main_text)

    def fresh():
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(main)
        assert not diagnostics, diagnostics
        return lower(checker, stable_bindings=True)

    def output(ir):
        c = CBackend(ir)
        return (canonical_ir_sha256(ir), c.generate(), c.native_header,
                tuple(c.native_modules.items()), c.native_entry,
                DirectWasmBackend(ir).generate())

    def compile(session):
        """Compile, name the functions whose rechecks were carried, compare with fresh."""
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

        with patch.object(_Transaction, 'skip_body_check', skip_body), \\
             patch.object(_Transaction, 'skip_ownership', skip_ownership):
            result = session.compile(main)
        assert skipped['body'] == skipped['ownership'], skipped
        assert output(result.ir) == output(fresh())
        assert result.body_skips == result.ownership_skips == len(skipped['body'])
        assert result.body_checks + result.body_skips == len(result.ir.functions)
        return {name.split('__')[-1] for name in skipped['body']}

    def carried(names):
        return {name for name in AGGREGATES if name in names}
'''


class RecheckCarryTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\n'
                              'root = Path(__file__).parent\n'
                              + textwrap.dedent(PRELUDE) + textwrap.dedent(body))
            result = subprocess.run([sys.executable, '-I', '-S',
                                     str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                                    capture_output=True, text=True, timeout=180)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_copies_made_for_a_caller_are_never_replayed_or_carried(self):
        # The copy keeps its template's identity and revisions, but the caller's
        # body chose its types: only that body changes between the requests.
        self.client('''
            HEAD = ('import "base:mem"\\nerror Error { include mem.Error }\\n'
                    'fn both(comptime T:Type, value:T, f: ref fn(T)->i32)->i32 {'
                    ' let a = f(move value) let b = f(move value) return a + b }\\n'
                    'fn same(comptime T:Type, value:T, f: ref fn(i32)->i32)->T { return value }\\n'
                    'fn run()->Error!i32 { mut heap = system_allocator()\\n')
            TAIL = '}\\nfn main()->i32 { return run() catch 99 }\\n'
            SMALL = '    let n: i32 = 3\\n    return both(i32, n, fn (x) { return x })\\n'
            OWNER = ('    mut n = try buffer(u8, mut heap, 2)\\n'
                     '    return both(Buffer(u8), move n, fn (x) { return x.len as i32 })\\n')
            def scalar(ty):
                return f'    let n: {ty} = 3\\n    return same({ty}, n, fn (x) {{ return x }}) as i32\\n'
            def failure(action):
                try: action()
                except Fault as error:
                    d = error.diagnostic
                    return d.code, d.message, d.token.file, d.token.start
                raise AssertionError('expected a diagnostic')

            main.write_text(HEAD + SMALL + TAIL)
            session = FunctionReuseSession()
            session.compile(main)
            main.write_text(HEAD + OWNER + TAIL)
            expected = failure(fresh)
            assert expected[0] == 'E160' and failure(lambda: session.compile(main)) == expected
            for ty in ('i32', 'i64', 'i32'):
                main.write_text(HEAD + scalar(ty) + TAIL)
                for _ in range(2):
                    assert output(session.compile(main).ir) == output(fresh()), ty
            session.close()
        ''')


    def test_session_preserves_borrower_diagnostic_notes(self):
        self.client(f'''
            from tools.bench.benchmark_semantic_session import compile_fresh_stable
            main.write_bytes(Path({str(ROOT / 'tests/reject/stored-view-outlive.crk')!r}).read_bytes())
            session = FunctionReuseSession()
            for compile_source in (session.compile, compile_fresh_stable):
                try: compile_source(main)
                except Fault as error:
                    diagnostic = error.diagnostic
                    assert diagnostic.code == 'E245', diagnostic
                    assert diagnostic.notes, diagnostic
                else: raise AssertionError('expected E245')
            session.close()
        ''')

    def test_warm_indirect_calls_and_borrowed_results_have_concrete_operand_types(self):
        self.client(f'''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            fixtures = Path({str(ROOT / 'tests/pass')!r})
            session = CEmissionSession(reuse_unchanged_bundle=False)
            for name in ('return-void-call', 'map-dense', 'iteration-for-mut', 'map-errors'):
                session.clear()
                source = root / (name + '.crk')
                source.write_bytes((fixtures / source.name).read_bytes())
                cold = session.emit(source)
                warm = session.emit(source)
                assert not warm.bundle_reused
                assert (warm.source, warm.manifest, warm.native_header, warm.native_modules,
                        warm.native_entry) == (cold.source, cold.manifest, cold.native_header,
                                              cold.native_modules, cold.native_entry), name
            session.close()
        ''')

    def test_body_edit_rechecks_only_the_edited_function_and_specializations(self):
        self.client('''
            write()
            session = FunctionReuseSession()
            assert compile(session) == set()
            assert carried(compile(session)) == set(AGGREGATES)
            write(SHAPES.replace('return value }\\n    ', 'return value + 1 }\\n    '))
            names = compile(session)
            assert carried(names) == set(AGGREGATES) - {'weigh'}, names
            # A specialization's concrete check is its only type check.
            assert not any('identity' in name for name in names), names
            assert carried(compile(session)) == set(AGGREGATES)
            session.clear()
            assert compile(session) == set()
        ''')

    def test_emission_session_publishes_the_carry_with_or_without_bundle_reuse(self):
        # The emission session commits the staged entries itself; a plain dict
        # copy there would drop the carried keys without any wrong output.
        for reuse in (False, True):
            with self.subTest(reuse_unchanged_bundle=reuse):
                self.client(f'''
                    from crank_lang.backends.c.emitted_c import CEmissionSession
                    from crank_lang.incremental.incremental_functions import _Entries
                    reuse = {reuse}
                    write()
                    session = CEmissionSession(reuse_unchanged_bundle=reuse)
                    assert not session.emit(main).bundle_reused
                    entries = session._functions._entries
                    assert type(entries) is _Entries and entries.rechecked is not None
                    cold = entries.work
                    assert cold[1] == cold[3] == 0, cold
                    assert session.emit(main).bundle_reused is reuse
                    if not reuse:
                        work = session._functions._entries.work
                        assert work[1] == work[3] >= len(AGGREGATES), work
                    write(SHAPES.replace('return value }}\\n    ', 'return value + 1 }}\\n    '))
                    edited = session.emit(main)
                    assert not edited.bundle_reused
                    entries = session._functions._entries
                    assert type(entries) is _Entries and entries.rechecked is not None
                    work = entries.work
                    # Every aggregate but the edited one keeps both verdicts.
                    assert work[1] == work[3] >= len(AGGREGATES) - 1, work
                    assert work[0] + work[1] == cold[0], (work, cold)
                    assert (edited.source, edited.manifest) == CBackend(fresh()).generate()
                    session.close()
                ''')

    def test_interface_layout_generic_and_import_edits_carry_nothing(self):
        self.client('''
            edits = {
                'signature': (SHAPES.replace('total(pair:ref Pair)->i32', 'total(pair:ref Pair)->i64')
                              .replace('pair.first + pair.second }', '(pair.first + pair.second) as i64 }'),
                              MAIN.replace('total(ref pair) +', '(total(ref pair) as i32) +')),
                'borrow mode': (SHAPES.replace('total(pair:ref Pair)', 'total(pair:Pair)'),
                                MAIN.replace('total(ref pair)', 'total(pair)')),
                'record layout': (SHAPES.replace('second:i32 }', 'second:i32, third:i32 }')
                                  .replace('second:value+1}', 'second:value+1,third:0}'), MAIN),
                'enum layout': (SHAPES.replace('Scalar(i32),', 'Scalar(i32), Wide(i64),')
                                .replace('Outcome.Empty { return 1 }',
                                         'Outcome.Empty { return 1 }\\n        Outcome.Wide(wide) { return 2 }'),
                                MAIN),
                'generic body': (SHAPES.replace('{ return value }', '{ let copy = value return copy }'), MAIN),
                'import list': (SHAPES + 'export fn spare()->i32 { return 0 }\\n',
                                MAIN.replace('wrap,weigh}', 'wrap,weigh,spare}')),
                'comment outside a body': (SHAPES.replace('pub type Pair', '// note\\npub type Pair'), MAIN),
            }
            session = FunctionReuseSession()
            for name, (shapes_text, main_text) in edits.items():
                write()
                compile(session)
                assert carried(compile(session)) == set(AGGREGATES), name
                write(shapes_text, main_text)
                assert carried(compile(session)) == set(), name
                assert carried(compile(session)) == set(AGGREGATES), name
        ''')

    def test_callee_body_edit_still_reports_caller_lifetime_and_ownership_errors(self):
        self.client('''
            VIEW = (
                'type Packet { bytes:Buffer(u8) }\\n'
                'fn make(data:Buffer(u8))->Packet { return Packet{bytes:move data} }\\n'
                'fn pick(a:ref Packet, b:ref Packet)->[]u8 { return view(a.bytes) }\\n'
                'fn consume(packet:Packet) {}\\n'
                'import "base:mem"\\n'
                'error Error { include mem.Error }\\n'
                'fn work()->Error!i32 { mut heap = system_allocator() \\n'
                '    let a0 = try buffer.fill(mut heap,2,7 as u8) let a = make(move a0)\\n'
                '    let b0 = try buffer.fill(mut heap,2,9 as u8) let b = make(move b0)\\n'
                '    let view = pick(a,b)\\n'
                '    consume(move b)\\n'
                '    return view[0] as i32\\n'
                '}\\n'
                'fn main()->i32 { return work() catch 9 }\\n')
            main.write_text(VIEW)
            session = FunctionReuseSession()
            session.compile(main)
            unchanged = session.compile(main)
            assert unchanged.body_skips == unchanged.ownership_skips == 5
            # Only the callee body changes; its caller keeps its carried checks
            # and must still fail the fresh cross-function lifetime analysis.
            main.write_text(VIEW.replace('return view(a.bytes) }', 'return view(b.bytes) }'))
            def failure(action):
                try: action()
                except Fault as error: return error.diagnostic.code, error.diagnostic.message
                raise AssertionError('expected a diagnostic')
            def load():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(main)
                assert not diagnostics, diagnostics
                lower(checker, stable_bindings=True)
            expected = failure(load)
            assert failure(lambda: session.compile(main)) == expected, expected
            # The failed request published nothing: the old program is intact.
            main.write_text(VIEW)
            restored = session.compile(main)
            assert restored.body_skips == 5
        ''')

    def test_edited_body_that_breaks_ownership_is_rechecked_and_rejected(self):
        self.client('''
            write()
            session = FunctionReuseSession()
            compile(session)
            compile(session)
            write(SHAPES.replace('return Outcome.Owned(move data) }',
                                 'let twice = Outcome.Owned(move data) return Outcome.Owned(move data) }'))
            def failure(action):
                try: action()
                except Fault as error: return error.diagnostic.code, error.diagnostic.message
                raise AssertionError('expected a diagnostic')
            def load():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(main)
                if diagnostics:
                    raise Fault(diagnostics[0].code, diagnostics[0].message, diagnostics[0].token)
                lower(checker, stable_bindings=True)
            assert failure(lambda: session.compile(main)) == failure(load)
            write()
            assert carried(compile(session)) == set(AGGREGATES)
        ''')

    def test_interface_revision_ignores_only_concrete_function_bodies(self):
        self.client('''
            from crank_lang.incremental.incremental_functions import _interface_revision, _recheck_key
            from crank_lang.incremental.semantic_dependencies import _RecordingLoader

            def revision():
                loader = _RecordingLoader(stable_identities=True)
                return _interface_revision(loader, loader.discover(str(main)))

            write()
            base = revision()
            assert base is not None and len(base) == 3 and base == revision()
            write(SHAPES.replace('Outcome.Empty { return 1 }', 'Outcome.Empty { return 7 }'),
                  MAIN.replace('data[0] = 4', 'data[0] = 5'))
            assert revision() == base
            for old, new in (('{ return value }', '{ let copy = value return copy }'),
                             ('second:i32 }', 'second:i64 }'),
                             ('bump(pair:mut Pair)', 'bump(pair:mut Pair, by:i32)'),
                             ('module shapes', 'module shapes // trivia')):
                assert old in SHAPES
                write(SHAPES.replace(old, new))
                assert revision() != base, old
            write(SHAPES, MAIN.replace('weigh}', 'weigh }'))
            assert revision() != base
            hidden = SHAPES + 'fn hidden()->i32 { return 0 }\\n'
            write(hidden)
            private = revision()
            write(hidden.replace('return 0', 'return 1'))
            assert revision() == private != base
            write(hidden.replace('fn hidden', 'export fn hidden'))
            assert revision() != private
            write()
            ir = fresh()
            keyed = {name.split('__')[-1] for name, function in ir.functions.items()
                     if _recheck_key(function) is not None}
            assert keyed == {*AGGREGATES, 'main'}, keyed
        ''')


if __name__ == '__main__':
    unittest.main()
