"""Direct Wasm shares the native range-fact rules: same output, same final trap."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_bounds_report import BELOW, COPIES, FLOORS
from test_native_bounds_facts import SOURCE

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = b'2 2 0 99 32\n49 50\n6 0\n99 50 0 50\n82 84 32\n52 0\n14 9 3\n52 52\n1 1 0 0\n'


class DirectBoundsFactsTests(unittest.TestCase):
    def test_proven_reads_match_the_interpreter_and_unproven_reads_trap(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'bounds.crk')
            source.write_text(SOURCE)
            run = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', '--backend', 'direct-wasm',
                                  str(source)], capture_output=True, timeout=120, cwd=tmp)
            self.assertTrue(run.stdout.startswith(EXPECTED), run.stdout + run.stderr)
            self.assertIn(b'error[R004]', run.stdout + run.stderr)


    def test_loop_condition_facts_end_with_the_loop(self):
        # Past the loop i == s.len, so the read must trap as in the interpreter.
        source_text = """module tests.loop_facts_leak

error Error { Failed }

fn after(s: []u8) -> u8 {
    mut i: usize = 0
    while i < s.len { i += 1 }
    return s[i]
}

fn main(host: Host) -> Error!i32 {
    let text = [3]u8 {1, 2, 3}
    print(after(text))
    return 0
}
"""
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'leak.crk')
            source.write_text(source_text)
            run = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', '--backend', 'direct-wasm',
                                  str(source)], capture_output=True, timeout=120, cwd=tmp)
            self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn(b'error[R004]', run.stdout + run.stderr)


    def test_loop_invariant_bounds_hold_only_for_unit_steps(self):
        # A loop that steps i by 1 under i < s.len leaves i <= s.len, which
        # proves s[i - 1] under i > 0; a step of 2 can overshoot, so the
        # same read must still trap.
        source_text = """module tests.loop_invariant

error Error { Failed }

fn last_by_one(s: []u8) -> u8 {
    mut i: usize = 0
    while i < s.len { i += 1 }
    if i > 0 { return s[i - 1] }
    return 0
}

fn last_by_two(s: []u8) -> u8 {
    mut i: usize = 0
    while i < s.len { i += 2 }
    if i > 0 { return s[i - 1] }
    return 0
}

fn main(host: Host) -> Error!i32 {
    let text = [3]u8 {1, 2, 3}
    print(last_by_one(text))
    print(last_by_two(text))
    return 0
}
"""
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'invariant.crk')
            source.write_text(source_text)
            for backend in ('direct-wasm', None):
                with self.subTest(backend=backend):
                    flags = ['--backend', backend] if backend else []
                    run = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', *flags, str(source)],
                                         capture_output=True, timeout=120, cwd=tmp)
                    self.assertTrue(run.stdout.startswith(b'3\n'), run.stdout + run.stderr)
                    self.assertNotIn(b'3\n3', run.stdout)
                    self.assertNotEqual(run.returncode, 0)

    def run_direct(self, text):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'facts.crk')
            source.write_text(text)
            return subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', '--backend', 'direct-wasm',
                                   str(source)], capture_output=True, timeout=120, cwd=tmp)

    def test_copied_indexes_floors_and_guarded_steps_read_what_the_interpreter_reads(self):
        for text, expected in ((COPIES, b'32 49 84 49\n'), (FLOORS, b'2 49 99 50 51 32\n'),
                               (BELOW, b'4 0 9\n')):
            with self.subTest(expected=expected):
                run = self.run_direct(text)
                self.assertTrue(run.stdout.startswith(expected), run.stdout + run.stderr)

    def test_facts_of_copies_floors_lengths_and_steps_end_where_they_stop_holding(self):
        # Each read is outside its slice, so a fact kept too long would read past it instead of trapping.
        bodies = {
            "a copy stepped after it was made": """
fn read(s: []u8, at: usize) -> u8 {
    if at < s.len {
        mut j = at
        j += 1
        return s[j]
    }
    return 0
}
fn probe(s: []u8) -> u8 { return read(s, s.len - 1) }
""",
            "a copy made in a branch that did not run": """
fn read(s: []u8, at: usize) -> u8 {
    mut j: usize = 7
    if at < s.len { j = at }
    return s[j]
}
fn probe(s: []u8) -> u8 { return read(s, 3) }
""",
            "a floor after a step down": """
fn read(s: []u8) -> u8 {
    mut i: usize = 1
    i -= 1
    if i < s.len { return s[i - 1] }
    return 0
}
fn probe(s: []u8) -> u8 { return read(s) }
""",
            "a floor after a plain assignment": """
fn read(s: []u8, to: usize) -> u8 {
    mut i: usize = 1
    i = to
    if i < s.len { return s[i - 1] }
    return 0
}
fn probe(s: []u8) -> u8 { return read(s, 0) }
""",
            "a length test that did not return": """
fn read(s: []u8) -> u8 {
    mut seen: u8 = 0
    if s.len != 0 { seen = 1 }
    return s[0] + seen
}
fn probe(s: []u8) -> u8 { return read(s[0..0]) }
""",
            "a step under a guard that says nothing of the index": """
fn read(s: []u8, root: usize, deeper: bool) -> u8 {
    mut child = 2 * root + 1
    if child >= s.len { return 0 }
    if deeper { child += 1 }
    return s[child]
}
fn probe(s: []u8) -> u8 { return read(s[0..2], 0, true) }
""",
            "an index below one that the loop raises": """
fn read(s: []u8) -> u8 {
    mut i: usize = 0
    mut j = s.len
    while i < j and s[i] < 9 {
        i += 1
        j += 1
    }
    return 0
}
fn probe(s: []u8) -> u8 { return read(s) }
""",
            "an index that may equal the bounded one": """
fn read(s: []u8, at: usize) -> u8 {
    mut j = s.len
    if at <= j { return s[at] }
    return 0
}
fn probe(s: []u8) -> u8 { return read(s, s.len) }
""",
            "a step of two under a guard for one": """
fn read(s: []u8, root: usize) -> u8 {
    mut child = 2 * root + 1
    if child >= s.len { return 0 }
    if child + 1 < s.len { child += 2 }
    return s[child]
}
fn probe(s: []u8) -> u8 { return read(s, 0) }
""",
        }
        for name, body in bodies.items():
            with self.subTest(name):
                run = self.run_direct("module tests.fact_ends\n" + body + """
fn main() {
    let text = [4]u8 {1, 2, 3, 4}
    print(probe(text[0..3]))
}
""")
                self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn(b'error[R00', run.stdout + run.stderr)


if __name__ == '__main__':
    unittest.main()
