"""Views of fields that calls return, beside writes of other fields of the record (tools/checks/returned_views.py)."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Fault, compile_source  # noqa: E402
from crank_lang.ir.descriptor_results import returned_parameters  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from crank_lang.semantics.origins import Origins  # noqa: E402
from tools.checks import returned_views as programs  # noqa: E402

PRINTED = ('append 7|put 4 5|turns 3 6|add 6 4|kept 8 8 5 4 6 4 10 6|loops 42 8|deferred 5|'
           'item 1 5 44|item 1 5 46|reader 97 2 4 97').split('|')
SEED = 83  # keeps a view that may show either of two fields and then writes one of them
PAGE = '''import "base:mem"
type Page { leaf: Buffer(u8), last: Buffer(u8) }
fn whole(p: ref Page) -> []u8 { return view(p.leaf) }
fn put(to: mut Buffer(u8), v: []u8) { buffer.truncate(mut to, v.len) }
fn change(p: mut Page) -> mem.Error!void { BODY }
fn main() {}
'''


def refusal(source):
    _, _, checker, found = compile_source(source)
    if found: return found[0]
    try: lower(checker)
    except Fault as fault: return fault.diagnostic
    return None


class FieldViewTests(unittest.TestCase):
    def test_the_fixture_matches_on_every_backend(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, ROOT / 'tests' / 'pass' / 'field-views.crk'],
                                     capture_output=True, text=True, encoding='utf-8', cwd=ROOT)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(run.stdout.splitlines(), PRINTED)

    def test_the_help_does_not_offer_a_let_that_is_refused_too(self):
        for body, code in (('put(mut p.last, whole(p))', 'E112'), ('try buffer.append(mut p.last, whole(p))', 'E172')):
            with self.subTest(body=body):
                found = refusal(PAGE.replace('BODY', body))
                self.assertEqual(found.code, code)
                self.assertIn('only the field that is read', found.hint)
        for body in ('put(mut p.last, view(p.leaf))', 'try buffer.append(mut p.last, view(p.leaf))', 'let v = view(p.leaf) put(mut p.last, v)'):
            with self.subTest(body=body): self.assertIsNone(refusal(PAGE.replace('BODY', body)))

    def test_the_random_programs_find_a_rule_that_looks_at_one_field_of_two(self):
        def careless(self, known, place):
            return {root for root, shown in known.items() if any(self.places_disjoint(place, held) for held in shown)}
        with patch.object(Origins, 'apart', careless):
            self.assertIn('after its storage was written', programs.examine(SEED, ())[1] or '')
        self.assertEqual(programs.examine(SEED, ()), ('refused E172', None))


@unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang are required')
@unittest.skipIf(sys.platform == 'win32', 'the sanitizers of this check need a POSIX Clang')
class RandomProgramTests(unittest.TestCase):
    def test_random_programs_print_what_the_model_prints(self):
        happened = set()
        for seed in range(16):
            what, finding = programs.examine(seed, tuple(programs.BACKENDS) if seed == 0 else ('interpreter',))
            with self.subTest(seed=seed): self.assertIsNone(finding)
            happened.add(what)
        self.assertLessEqual({'accepted, fields apart', 'accepted, any fields', 'refused E112', 'refused E172'}, happened)

    def test_the_replay_of_the_ir_knows_every_argument_that_a_result_was_seen_to_come_from(self):
        several = 0
        for seed in range(0, 20, 2):
            program = programs.Program(seed)
            with tempfile.TemporaryDirectory() as work: _, _, ir = programs.check(program.source, work)
            for name in program.writer.used & set(ir.functions if ir else ()):
                given = [parameter for parameter, _ in program.writer.functions[name]['parameters']]
                seen = program.writer.sources(name)
                several += len(seen) > 1
                with self.subTest(seed=seed, helper=name):
                    self.assertLessEqual(seen, {given[at] for at in returned_parameters(ir, name)})
        self.assertGreater(several, 5)


if __name__ == '__main__':
    unittest.main()
