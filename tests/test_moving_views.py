"""Local views that are set again, mut rest: []T (SPEC.md, "Read-only views and origins")."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Fault  # noqa: E402
from crank_lang.ir.pass_verify import nodes  # noqa: E402
from crank_lang.semantics.origins import Origins  # noqa: E402
from tools.checks import returned_views as programs  # noqa: E402
from tools.checks.conformance import checked  # noqa: E402
from tools.checks.fuzz_differential import interpret  # noqa: E402
from tools.checks.ownership_programs import check  # noqa: E402

REPLAY = 'origin replay'


def verdict(source):
    """(code, message): 'ok', an E-code, or 'crash' when the independent replay of the IR disagrees."""
    with tempfile.TemporaryDirectory() as work: return check(source, work)[:2]


def rejected(name): return (ROOT / 'tests' / 'reject' / f'view-moves-{name}.crk').read_text(encoding='utf-8')


class RuleTests(unittest.TestCase):
    def test_a_range_loop_counts_to_the_length_that_the_view_had(self):
        # A test of rest.len in every round would end the loop early, or read behind the view.
        program = 'fn main() { let a = [4]u8 { 1, 2, 3, 4 } mut rest = a[0..] mut n = 0 for i in 0..rest.len { rest = a[i..] n += 1 } assert_equal(n, 4) }'
        self.assertEqual(verdict(program), ('ok', ''))

    def test_the_help_names_the_view_and_the_way_out(self):
        for name, words in (('source-before', 'r borrows all that it is ever set to'), ('inner-block', 'Declare c before the block, or r inside it')):
            with self.subTest(name), tempfile.TemporaryDirectory() as work:
                path = Path(work) / 'main.crk'
                path.write_text(rejected(name), encoding='utf-8')
                with self.assertRaises(Fault) as refused: checked(path)
                self.assertIn(words, refused.exception.diagnostic.hint)


class PlantedFaultTests(unittest.TestCase):
    """The replay of the IR knows nothing of the sets that origins.py builds, so it sees what these forget."""

    def assert_replay_refuses(self, name, method, fault):
        with patch.object(Origins, method, fault): code, message = verdict(rejected(name))
        self.assertEqual(code, 'crash', message)
        self.assertIn(REPLAY, message)

    def test_a_forgotten_source(self):
        self.assert_replay_refuses('source-before', 'move_view', lambda self, identity, right, roots: None)

    def test_a_source_that_ends_with_an_inner_block(self):
        self.assert_replay_refuses('inner-block', 'move_view', lambda self, identity, right, roots: self.add_source(identity, right, roots))

    def test_views_that_feed_each_other_read_only_once(self):
        def once(self, function):
            self.enforce, self.settling, enforce = False, True, self.enforce
            self.moving = {}
            self.read_function(function)
            self.enforce, self.settling = enforce, False
        self.assert_replay_refuses('source-chain', 'settle_moving', once)

    def test_a_chain_of_views_needs_a_round_for_each_link(self):
        # m0 takes what m1 showed, m1 what m2 showed, and only the last one is set to b.
        def program(links):
            chain = ''.join(f'mut m{n} = a[0..] ' for n in range(links + 1))
            sets = ' '.join(f'm{n} = m{n + 1}' for n in range(links))
            return (f'fn main() {{ let a = [1]u8 {{ 1 }} mut b = [1]u8 {{ 5 }} {chain}'
                    f'for _ in 0..{links + 1} {{ {sets} m{links} = b[0..] }} b[0] = 9 print(m0[0]) }}')

        def stopped(rounds):
            def settle(self, function):
                self.enforce, self.settling, enforce = False, True, self.enforce
                self.moving = {}
                for _ in range(rounds): self.read_function(function)
                self.enforce, self.settling = enforce, False
            return settle
        for links in (1, 2, 3):
            with self.subTest(links=links), tempfile.TemporaryDirectory() as work:
                self.assertEqual(verdict(program(links))[0], 'E172')
                path = Path(work) / 'main.crk'
                path.write_text(program(links), encoding='utf-8')
                # Without the replay the program is accepted, and the view of the old b reads the new one.
                with patch.object(Origins, 'settle_moving', stopped(links)): self.assertEqual(interpret(checked(path))['output'], b'9\n')
                with patch.object(Origins, 'settle_moving', stopped(links + 1)), self.assertRaises(Fault): checked(path)

    def test_the_random_programs_find_a_view_that_lends_nothing(self):
        lends = Origins.loans

        def careless(self, node, holders=None, alone=None):
            live, self.live = self.live, {identity for identity in self.live if 'moves' not in self.info[identity]}
            try: return lends(self, node, holders, alone)
            finally: self.live = live
        with patch.object(Origins, 'loans', careless):
            self.assertIn('after its storage was written', programs.examine(17, (), True)[1] or '')
        self.assertIsNone(programs.examine(17, (), True)[1])

    def test_the_random_programs_find_a_forgotten_ref_field(self):
        moves = Origins.move_view

        def careless(self, identity, right, roots):
            if not any(node.kind == 'member' and node.value in {'near', 'far'} for node in nodes([right])): moves(self, identity, right, roots)
        with patch.object(Origins, 'move_view', careless):
            self.assertIn('after its storage was written', programs.examine(17, (), True)[1] or '')


@unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang are required')
@unittest.skipIf(sys.platform == 'win32', 'the sanitizers of this check need a POSIX Clang')
class RandomProgramTests(unittest.TestCase):
    def test_random_programs_print_what_the_model_prints(self):
        happened = set()
        for seed in range(16):
            what, finding = programs.examine(seed, tuple(programs.BACKENDS) if seed == 2 else ('interpreter',), True)
            with self.subTest(seed=seed): self.assertIsNone(finding)
            happened.add(what)
        self.assertLessEqual({'accepted, fields apart', 'accepted, any fields', 'refused E172'}, happened)


if __name__ == '__main__':
    unittest.main()
