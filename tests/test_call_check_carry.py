"""Replayed scalar callers carry their call-sequence comparison across requests."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]

PRELUDE = r'''
from crank_lang.incremental.incremental_functions import FunctionReuseSession
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower
from crank_lang.frontend.frontend import Fault
from tools.bench.benchmark_semantic_session import canonical_ir_sha256

HELPER = ('module helper\n'
          'export fn identity(comptime T:Type, value:T)->T { return value }\n'
          'export fn spare(comptime T:Type, value:T)->T { return value }\n')
MAIN = ('import helper.{identity,spare}\n'
        'fn score(x:i32)->i32 { return identity(i32,x)+1 }\n'
        'fn other(x:i32)->i32 { return identity(i32,x)+2 }\n'
        'fn main()->i32 { return score(1)+other(2)+spare(i32,0) }\n')
helper, main = root / 'helper.crk', root / 'main.crk'

def write(helper_text=HELPER, main_text=MAIN):
    helper.write_text(helper_text)
    main.write_text(main_text)

def fresh():
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(main)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint)
    return lower(checker, stable_bindings=True)

def failure(compile):
    try: compile()
    except Fault as error:
        d = error.diagnostic
        return d.code, d.message, d.token.start
    raise AssertionError('the edit was accepted')

session = FunctionReuseSession()

def request():
    """(comparisons made, comparisons carried, names carried to the next request)."""
    result = session.compile(main)
    assert canonical_ir_sha256(result.ir) == canonical_ir_sha256(fresh())
    entries = session._entries
    return (*entries.call_work, {key[1] for key in entries.call_checked[1]})
'''


class CallCheckCarryTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\nroot = Path(__file__).parent\n'
                              + PRELUDE + textwrap.dedent(body))
            result = subprocess.run([sys.executable, '-I', '-S',
                str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_unchanged_and_leaf_edit_requests_hit_and_miss_exactly(self):
        self.client(r'''
            write()
            assert request() == (0, 0, set())               # nothing retained yet
            made, carried, names = request()                # first hit compares
            assert carried == 0 and made == len(names) >= 2, (made, carried, names)
            assert {'score', 'other'} <= {name.split('__')[-1] for name in names}, names
            hits = made
            assert request() == (0, hits, names)            # unchanged: all carried
            write(main_text=MAIN.replace('+2', '+3'))       # one leaf body
            made, carried, edited = request()
            assert (made, carried) == (0, hits - 1), (made, carried)
            assert len(names - edited) == 1                 # relowered, not yet compared
            assert request() == (1, hits - 1, names)        # compared once, then carried
            assert request() == (0, hits, names)
            session.clear()
            assert request() == (0, 0, set())
        ''')

    def test_interface_and_signature_edits_carry_nothing(self):
        self.client(r'''
            write()
            request(); made, _, names = request()
            assert request() == (0, made, names)
            # A generic body is part of the interface: every caller compares again.
            write(HELPER.replace('spare(comptime T:Type, value:T)->T { return value }',
                                 'spare(comptime T:Type, value:T)->T { let kept = value\n return kept }'))
            assert request()[1] == 0
            assert request()[1] > 0
            # The called generic itself changes: its callers are lowered afresh.
            write(HELPER.replace('value:T)->T { return value }', 'item:T)->T { return item }', 1))
            assert request()[:2] == (0, 0)
            assert request()[1] == 0 and request()[1] > 0
            # A concrete signature changes: nothing is carried into that request.
            write(HELPER.replace('value:T)->T { return value }', 'item:T)->T { return item }', 1),
                  MAIN.replace('fn other(x:i32)', 'fn other(x:i32, y:i32)')
                      .replace('other(2)', 'other(2, 0)'))
            made, carried, _ = request()
            assert carried == 0, carried
            # Trivia outside function bodies also belongs to the interface.
            write(HELPER.replace('value:T)->T { return value }', 'item:T)->T { return item }', 1)
                  + '// note\n',
                  MAIN.replace('fn other(x:i32)', 'fn other(x:i32, y:i32)')
                      .replace('other(2)', 'other(2, 0)'))
            assert request()[1] == 0
        ''')

    def test_effect_edit_carries_nothing(self):
        self.client(r'''
            write()
            request(); request()
            assert request()[1] > 0
            write(main_text=(
                'import "core:io"\n'
                'import helper.{identity,spare}\n'
                'fn score(x:i32)->i32 using IO { return identity(i32,x)+1 }\n'
                'fn other(x:i32)->i32 { return identity(i32,x)+2 }\n'
                'fn main(host:Host)->i32 {\n'
                '    mut total = 0\n'
                '    with IO = stdio(host) { total = score(1)+other(2)+spare(i32,0) }\n'
                '    return total\n'
                '}\n'))
            made, carried, names = request()
            assert carried == 0, carried
            assert not any(name.endswith('score') for name in names), names
            made, carried, names = request()
            assert not any(name.endswith('score') for name in names), names
        ''')

    def test_failed_requests_report_fresh_errors_and_publish_nothing(self):
        self.client(r'''
            write()
            request(); _, _, names = request()
            before = session._entries
            # An error in a carried caller's own body.
            write(main_text=MAIN.replace('identity(i32,x)+2', 'identity(i32,x)+true'))
            assert failure(lambda: session.compile(main)) == failure(fresh)
            assert session._entries is before
            # An error that only resolution of an unchanged caller can see.
            write(HELPER.replace('identity(comptime T:Type, value:T)',
                                 'identity(comptime T:Type, value:T, more:T)'))
            assert failure(lambda: session.compile(main)) == failure(fresh)
            write(HELPER.replace('export fn identity', 'fn identity'))
            assert failure(lambda: session.compile(main)) == failure(fresh)
            assert session._entries is before
            write()
            assert request() == (0, len(names), names)      # the last success still stands
        ''')


if __name__ == '__main__':
    unittest.main()
