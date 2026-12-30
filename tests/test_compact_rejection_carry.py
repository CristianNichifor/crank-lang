"""Image replays carry a rejected compact conversion across emission requests."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]

PRELUDE = r'''
from crank_lang.incremental.incremental_functions import FunctionReuseSession, _SnapshotMode
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower
from crank_lang.frontend.frontend import Fault
from tools.bench.edit_support import canonical_ir_sha256

HELPER = ('module helper\n'
          'export fn identity(comptime T:Type, value:T)->T { return value }\n'
          'export fn spare(comptime T:Type, value:T)->T { return value }\n')
# wide is a scalar caller whose generic call is not i32, so its retained image
# has no compact payload; score has one.
MAIN = ('import helper.{identity,spare}\n'
        'fn wide(x:u64)->u64 { return identity(u64,x)+1 }\n'
        'fn score(x:i32)->i32 { return identity(i32,x)+1 }\n'
        'fn main()->i32 { return score(1)+(wide(2) as i32)+spare(i32,0) }\n')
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

def stage(parser_replay=True):
    return session._stage(main, snapshot_mode=_SnapshotMode.OMIT,
                          _allow_parser_replay=parser_replay)

def request(parser_replay=True):
    """(conversions attempted, rejections carried, names carried to the next request)."""
    staged = stage(parser_replay)
    assert canonical_ir_sha256(staged.ir) == canonical_ir_sha256(fresh())
    session._entries = staged.entries
    entries = session._entries
    return (*entries.compact_work, {key[1].split('__')[-1] for key in entries.compact_rejected[1]})
'''


class CompactRejectionCarryTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\nroot = Path(__file__).parent\n'
                              + PRELUDE + textwrap.dedent(body))
            result = subprocess.run([sys.executable, '-I', '-S',
                str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_rejection_is_attempted_once_then_carried_until_the_body_changes(self):
        self.client(r'''
            write()
            assert request() == (0, 0, set())               # nothing retained yet
            made, carried, names = request()                # first image hit attempts
            assert carried == 0 and made >= 1 and 'wide' in names, (made, carried, names)
            assert 'score' not in names, names
            assert request() == (0, len(names), names)      # unchanged: carried
            write(main_text=MAIN.replace('identity(u64,x)+1', 'identity(u64,x)+2'))
            made, carried, edited = request()               # wide is lowered afresh
            assert (made, carried) == (0, len(names) - 1) and 'wide' not in edited, (
                made, carried, edited)
            assert request() == (1, len(names) - 1, names)  # attempted once more
            assert request() == (0, len(names), names)
            session.clear()
            assert request() == (0, 0, set())
        ''')

    def test_interface_edits_and_other_request_kinds_carry_nothing(self):
        self.client(r'''
            write()
            request(); _, _, names = request()
            assert 'wide' in names and request() == (0, len(names), names)
            # A generic body is part of the interface: the conversion is tried again.
            write(HELPER.replace('spare(comptime T:Type, value:T)->T { return value }',
                                 'spare(comptime T:Type, value:T)->T { let kept = value\n return kept }'))
            made, carried, names = request()
            assert carried == 0 and made >= 1 and 'wide' in names, (made, carried, names)
            assert request() == (0, len(names), names)
            # A request that never converts neither reads nor republishes the fact.
            assert request(parser_replay=False) == (0, 0, set())
            made, carried, again = request()
            assert carried == 0 and made >= len(again) and again == names, (made, carried, again)
            assert request() == (0, len(names), names)
        ''')

    def test_failed_requests_report_fresh_errors_and_publish_nothing(self):
        self.client(r'''
            write()
            request(); _, _, names = request()
            assert 'wide' in names
            before = session._entries
            write(main_text=MAIN.replace('identity(u64,x)+1', 'identity(u64,x)+true'))
            assert failure(stage) == failure(fresh)
            # Only resolution of the unchanged, carried caller can see this one.
            write(HELPER.replace('identity(comptime T:Type, value:T)',
                                 'identity(comptime T:Type, value:T, more:T)'))
            assert failure(stage) == failure(fresh)
            assert session._entries is before
            write()
            assert request() == (0, len(names), names)      # the last success still stands
        ''')


if __name__ == '__main__':
    unittest.main()
