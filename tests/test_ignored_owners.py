"""A consuming arm ends the owners that it ignores before its body (SPEC.md, "Enums and exhaustive matching")."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from crank_lang.frontend.frontend import compile_source  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from crank_lang.ir.pass_verify import CleanupEvidence, nodes  # noqa: E402
from tools.checks.conformance import checked  # noqa: E402
from tools.checks.fuzz_differential import interpret  # noqa: E402

FIXTURE = ROOT / 'tests' / 'pass' / 'match-ignored-owners.crk'
SOURCE = '''import "base:mem"
enum Held { Heap(Buffer(u8)), Two { a: Buffer(u8), n: i64 }, Count(i64), None }
fn take(held: Held) -> i64 {
    match move held {
        ARMS
    }
}
fn main() {}
'''


def drops(arms):
    """For each arm that ends its owners first: (owning variants, whether they are all of the arm), and the function."""
    checker, faults = compile_source(SOURCE.replace('ARMS', arms))[2:]
    assert not faults, [fault.message for fault in faults]
    ir = lower(checker)
    found = [node for node in nodes(ir.functions['take'].children) if 'arm_tags' in node.attrs]
    return sorted((node.attrs['arm_tags'], node.attrs['tag_known']) for node in found), ir


class IgnoredOwnerTests(unittest.TestCase):
    def test_the_owners_end_before_the_body(self):
        lines = interpret(checked(FIXTURE))['output'].decode().split('\n')
        self.assertEqual(lines[:4], ['end 1', 'condition 0', 'end 2', 'following 0'])
        first = lines[lines.index('kind 2'):lines.index('kind 3')]
        self.assertEqual(first[1:7], ['end 4', 'end 3', 'copy 0', 'after', 'end 4', 'end 3'])
        self.assertEqual(lines[lines.index('kind 0') + 1:][:6], ['end 1', 'read 0', 'after', 'end 1', 'read, raw or idle 0', 'after'])
        whole = lines[lines.index('end whole'):]
        self.assertEqual(whole[:9], ['end whole', 'bytes 0', 'after', 'end whole', '0', 'end whole', 'after', 'end whole', 'rest'])

    def test_only_an_arm_with_an_ignored_owner_and_a_body_ends_the_value(self):
        for arms, expected in (
                ('Held.Heap(_) { return 1 } Held.Two { a: _, n: _ } { return 2 } Held.Count(n) { return n } Held.None { return 0 }',
                 [((1,), True), ((2,), True)]),
                ('Held.Heap(b) { return b.len as i64 } Held.Two { a, n: _ } { return a.len as i64 } _ { return 0 }', []),
                ('Held.Count(n) { return n } _ { return 0 }', [((1, 2), False)]),
                ('Held.Heap(_), Held.None { return 1 } Held.Two { a: _, n: _ }, Held.Count(_) { return 2 }', [((1,), False), ((2,), False)])):
            with self.subTest(arms): self.assertEqual(drops(arms)[0], expected)

    def test_the_verifier_refuses_an_end_after_the_first_statement(self):
        ir = drops('Held.Heap(_) { print("one"); return 1 } _ { return 0 }')[1]
        arm = next(node.attrs[key] for node in nodes(ir.functions['take'].children) for key in ('body', 'else')
                   if node.attrs.get(key) and 'arm_tags' in node.attrs[key][0].attrs)
        evidence = object.__new__(CleanupEvidence)
        evidence.planned = {}
        evidence._verify_blocks('take', arm)
        arm[0], arm[1] = arm[1], arm[0]
        with self.assertRaisesRegex(Exception, 'after its first statement'): evidence._verify_blocks('take', arm)


if __name__ == '__main__':
    unittest.main()
