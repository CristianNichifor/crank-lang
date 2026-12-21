"""By-value record snapshots and result slots through noncapturing functions."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import compile_source


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = """type Sample {
    tag: u8
    align(32) count: i64
    ready: bool
    weight: f64
}

type Pair { left: i16, right: i16 }

fn swap(pair: Pair) -> Pair {
    return Pair { left: pair.right, right: pair.left }
}

test "small result can replace its input" {
    let flip: fn(Pair) -> Pair = swap
    mut pair = Pair { left: -9, right: 12 }
    pair = flip(pair)
    assert_equal(pair.left, 12)
    assert_equal(pair.right, -9)
}

type Actions {
    check: fn(Sample, i32, Sample) -> i64
    step: fn(Sample) -> Sample
}

fn advance(value: mut Sample) -> i32 {
    value.tag += 1
    value.count += 2
    value.ready = false
    value.weight += 0.5
    return value.tag as i32
}

fn compare(before: Sample, mark: i32, after: Sample) -> i64 {
    if before.ready == false or after.ready { return -1 }
    if before.tag != 7 or mark != 8 or after.tag != 8 { return -2 }
    if before.weight != 0.25 or after.weight != 0.75 { return -3 }
    if after.count != before.count + 2 { return -4 }
    return before.count
}

fn observe(check: fn(Sample, i32, Sample) -> i64, current: mut Sample) -> i64 {
    return check(current, advance(mut current), current)
}

fn next(value: Sample) -> Sample {
    mut copy = value
    copy.count += 1
    return copy
}

fn same(value: Sample) -> Sample {
    return value
}

fn choose(change: bool) -> fn(Sample) -> Sample {
    if change { return next }
    return same
}

fn retarget(f: mut fn(Sample) -> Sample, input: Sample) -> Sample {
    f = same
    return input
}

test "callee selected before evaluating an argument that replaces it" {
    mut f = next
    let value = Sample { tag: 1, count: 30, ready: true, weight: 1.0 }
    let result = f(retarget(mut f, value))
    assert_equal(result.count, 31)
    assert_equal(f(value).count, 30)
}

test "snapshot before mutation by a later argument" {
    let actions = Actions { check: compare, step: next }
    mut value = Sample { tag: 7, count: 4294967301, ready: true, weight: 0.25 }
    assert_equal(observe(actions.check, mut value), 4294967301)
    assert_equal(value.count, 4294967303)
    let check = actions.check
    let step = actions.step
    mut item = Sample { tag: 7, count: 11, ready: true, weight: 0.25 }
    assert_equal(check(step(item), advance(mut item), step(item)), 12)
}

test "nested record results stay independent of later calls and assignments" {
    mut transform = choose(true)
    mut value = Sample { tag: 255, count: -7, ready: true, weight: 0.5 }
    let saved = transform(transform(value))
    transform = choose(false)
    value = transform(value)
    value.count += 20
    assert_equal(value.count, 13)
    assert_equal(saved.count, -5)
    assert_equal(saved.tag, 255)
    assert(saved.ready)
    assert_equal(saved.weight, 0.5)
}
"""


class FunctionRecordAbiTests(unittest.TestCase):
    def test_record_arguments_and_results_on_all_engines(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'records.crk'
            source.write_text(PROGRAM)
            result = subprocess.run([sys.executable, ROOT / 'crank', 'test', source, '--backend', 'all'],
                                    capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def rejected(self, source, code):
        diagnostics = compile_source(source)[-1]
        self.assertTrue(diagnostics, source)
        self.assertEqual(diagnostics[0].code, code, diagnostics[0])

    def test_record_boundary_applies_to_both_parameters_and_results(self):
        for definition in [
                'type Row {}',
                'type Row { private x: i32 }',
                'enum Flag { yes, no }\ntype Row { flag: Flag }',
                'type Row { name: str }',
                'type Row { bytes: []u8 }',
                'type Row { bytes: Buffer(u8) }',
                'type Row { cells: [2]i32 }',
                'type Cell { x: i32 }\ntype Row { cell: Cell }',
                'type Row { step: fn(i32) -> i32 }',
                'extern "C" type Row { x: i32 }',
                'import "base:cleanup"\ntype Row { x: i32 }\n'
                'impl cleanup.Cleanup for Row { fn cleanup(self: mut Row) { print(self.x) } }']:
            for signature in ('fn(Row) -> i32', 'fn(i32) -> Row'):
                with self.subTest(definition=definition, signature=signature):
                    self.rejected(f'{definition}\nfn use_it(f: {signature}) {{}}\nfn main() {{}}\n', 'E711')

    def test_parameter_modes_and_nominal_identity_still_apply(self):
        prefix = 'type Row { x: i32 }\ntype Other { x: i32 }\n'
        for mode in ('mut', 'ref'):
            with self.subTest(mode=mode):
                self.rejected(prefix + f'fn read(row: {mode} Row) -> i32 {{ return row.x }}\n'
                              'fn main() { let f = read }\n', 'E710')
        read = 'fn read(row: Row) -> i32 { return row.x }\n'
        self.rejected(prefix + read + 'fn main() { let f: fn(Other) -> i32 = read }\n', 'E103')
        self.rejected(prefix + read + 'fn main() { let f = read\nprint(f(Other { x: 5 })) }\n', 'E103')
        self.rejected(prefix + 'fn make(x: i32) -> Row { return Row { x: x } }\n'
                      'fn main() { let f: fn(i32) -> Other = make }\n', 'E103')
