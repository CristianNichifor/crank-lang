"""Direct Wasm tests an integer comparison with its complement instead of
negating the result, keeping float comparisons, operands and traps in place."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.backends.direct_wasm.wasm_code import complement_tests, decode

ROOT = Path(__file__).resolve().parents[1]
GET = 0x20
IF_VOID, END, EQZ, I64_EQZ, UNREACHABLE = b"\x04\x40", b"\x0b", b"\x45", b"\x50", b"\x00"
ADD, SET = b"\x6a", b"\x21\x09"
# Each pair is a comparison and the one that holds exactly when it does not.
PAIRS = ((0x46, 0x47), (0x48, 0x4e), (0x49, 0x4f), (0x4a, 0x4c), (0x4b, 0x4d),
         (0x51, 0x52), (0x53, 0x59), (0x54, 0x5a), (0x55, 0x57), (0x56, 0x58))
FLOAT_TESTS = range(0x5b, 0x67)


def get(*locals_):
    return bytes(byte for local in locals_ for byte in (GET, local))


def br_if(depth):
    return bytes([0x0d, depth])


class ComplementTests(unittest.TestCase):
    def test_every_integer_comparison_becomes_its_complement(self):
        for one, other in PAIRS:
            for test, opposite in ((one, other), (other, one)):
                code = get(1, 2) + bytes([test]) + EQZ + br_if(1)
                self.assertEqual(complement_tests(code), get(1, 2) + bytes([opposite]) + br_if(1))

    def test_the_value_is_the_same_wherever_it_goes(self):
        # Stored, not branched on: the complement leaves the same 0 or 1.
        code = get(1, 2) + b"\x54" + EQZ + SET
        self.assertEqual(complement_tests(code), get(1, 2) + b"\x5a" + SET)
        guard = get(1, 2) + b"\x49" + EQZ + IF_VOID + UNREACHABLE + END
        self.assertEqual(complement_tests(guard), get(1, 2) + b"\x4f" + IF_VOID + UNREACHABLE + END)

    def test_a_float_comparison_keeps_its_negation(self):
        for test in FLOAT_TESTS:
            code = get(1, 2) + bytes([test]) + EQZ + br_if(1)
            self.assertIs(complement_tests(code), code)

    def test_zero_tests_have_no_single_complement(self):
        for code in (get(1) + I64_EQZ + EQZ + br_if(1), get(1) + EQZ + SET, get(1) + EQZ + br_if(1)):
            self.assertIs(complement_tests(code), code)

    def test_a_double_negation_goes_only_in_front_of_a_branch(self):
        self.assertEqual(complement_tests(get(1) + EQZ + EQZ + br_if(1)), get(1) + br_if(1))
        self.assertEqual(complement_tests(get(1) + EQZ + EQZ + IF_VOID + END), get(1) + IF_VOID + END)
        # 2 becomes 1 here, which an addition or a store would see.
        for code in (get(1) + EQZ + EQZ + get(2) + ADD + SET, get(1) + EQZ + EQZ + SET, get(1) + EQZ + EQZ):
            self.assertIs(complement_tests(code), code)

    def test_a_comparison_then_two_negations_is_the_comparison(self):
        code = get(1, 2) + b"\x46" + EQZ + EQZ + br_if(0)
        self.assertEqual(complement_tests(code), get(1, 2) + b"\x46" + br_if(0))

    def test_a_label_between_them_keeps_both(self):
        # The comparison ends a block: the eqz also receives branches to its end.
        code = b"\x02\x7f" + get(1, 2) + b"\x46" + END + EQZ + br_if(0)
        self.assertIs(complement_tests(code), code)

    def test_an_immediate_that_looks_like_a_test_is_not_rewritten(self):
        # i32.const 0x46, then i32.eqz: the 0x46 is data.
        code = b"\x41\xc6\x00" + EQZ + br_if(0)
        self.assertIs(complement_tests(code), code)

    def test_undecodable_code_is_returned_unchanged(self):
        code = get(1, 2) + b"\x46" + EQZ + b"\xfd\x0c" + bytes(16)
        self.assertIs(complement_tests(code), code)


SOURCE = """\
fn count_below(limit: usize) -> usize {
    mut pos: usize = 0
    while pos < limit { pos += 1 }
    return pos
}

fn signed_steps(from: i32, to: i32) -> i32 {
    mut at = from
    mut steps = 0
    while at <= to { at += 1  steps += 1 }
    return steps
}

fn until_not(flags: []bool) -> usize {
    mut pos: usize = 0
    mut done = false
    while !done {
        if pos == flags.len or flags[pos] { done = true } else { pos += 1 }
    }
    return pos
}

fn below(values: []f64, limit: f64) -> usize {
    mut pos: usize = 0
    mut more = true
    while more {
        more = values[pos] < limit
        if more { pos += 1 }
    }
    return pos
}

// The condition reads one element past the end on its last evaluation.
fn past(data: []u8) -> usize {
    mut pos: usize = 0
    while data[pos] != 0 { pos += 1 }
    return pos
}

fn main() -> i32 {
    let flags = [3]bool { false, false, true }
    if count_below(5) + until_not(view(flags)) != 7 { return 1 }
    if signed_steps(-2, 2) != 5 { return 2 }
    return 0
}

test "integer loop tests leave where they did" {
    assert_equal(count_below(0), 0)
    assert_equal(count_below(1), 1)
    assert_equal(count_below(300), 300)
    assert_equal(signed_steps(-3, -3), 1)
    assert_equal(signed_steps(-3, -4), 0)
    assert_equal(signed_steps(-2147483648, -2147483647), 2)
    assert_equal(signed_steps(2147483600, 2147483646), 47)
    let flags = [4]bool { false, false, true, false }
    assert_equal(until_not(view(flags)), 2)
    assert_equal(until_not(view(flags)[0..2]), 2)
    assert_equal(until_not(view(flags)[2..4]), 0)
}

test "a NaN is below nothing" {
    let zero = 0.0
    let values = [3]f64 { 1.0, zero / zero, 3.0 }
    assert_equal(below(view(values), 5.0), 1)
    assert_equal(below(view(values), 0.5), 0)
}

test "the condition still traps" traps index_out_of_bounds {
    print(past(view("abc")))
}

test "a signed bound still overflows" traps integer_overflow {
    print(signed_steps(2147483646, 2147483647))
}
"""


class EveryBackendAgrees(unittest.TestCase):
    def test_exits_and_traps_match_the_other_backends(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "complement_tests.crk"
            source.write_text(SOURCE)
            run = subprocess.run([sys.executable, str(ROOT / "crank"), "test", str(source), "--backend", "all"],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            built = Path(folder) / "out"
            build = subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "--target", "wasm",
                                    "--wasm-backend", "direct", "--verify-ir", "-o", str(built)],
                                   capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)

    def test_no_function_negates_an_integer_comparison(self):
        from tools.profiling.wasm_instruction_profile import direct_module, sections, Reader
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "complement_tests.crk"
            source.write_text(SOURCE)
            binary = direct_module(source)[0]
        code = next(payload for identifier, payload in sections(binary) if identifier == 10)
        reader, integer, bodies = Reader(code), {test for pair in PAIRS for test in pair}, 0
        for _ in range(reader.leb()):
            size = reader.leb()
            body = Reader(code, reader.position, reader.position + size)
            for _ in range(body.leb()):
                body.leb(); body.byte()
            instructions = decode(code[body.position:reader.position + size])
            for before, after in zip(instructions, instructions[1:]):
                self.assertFalse(before[0] in integer and after[0] == 0x45, "a negated integer comparison remains")
            reader.position += size
            bodies += 1
        self.assertGreater(bodies, 4)


if __name__ == "__main__":
    unittest.main()
