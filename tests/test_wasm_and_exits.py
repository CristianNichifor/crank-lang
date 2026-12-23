"""Direct Wasm turns the exit test of a loop on a short-circuit `and` into
one branch per term, keeping every term's loads, checks and traps in place."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.backends.direct_wasm.wasm_code import branch_and_exits

ROOT = Path(__file__).resolve().parents[1]
GET, CONST = 0x20, 0x41
IF_I32, IF_VOID, ELSE, END = b"\x04\x7f", b"\x04\x40", b"\x05", b"\x0b"
ZERO, ONE, EQZ, UNREACHABLE = b"\x41\x00", b"\x41\x01", b"\x45", b"\x00"
I32_EQ, I32_NE, I32_LT_U, I32_GE_U, I32_LE_U, I32_GT_U = b"\x46", b"\x47", b"\x49", b"\x4f", b"\x4d", b"\x4b"
I64_LT_U, I64_GE_U, I64_LT_S, I64_GE_S = b"\x54", b"\x5a", b"\x53", b"\x59"
F64_LT = b"\x63"
BYTE = bytes([GET, 0, GET, 1]) + b"\xa7\x6a\x2d\x00\x00"


def get(*locals_):
    return bytes(byte for local in locals_ for byte in (GET, local))


def br(depth):
    return bytes([0x0c, depth])


def br_if(depth):
    return bytes([0x0d, depth])


def both(first, second, exit_depth=1):
    return first + IF_I32 + second + ELSE + ZERO + END + EQZ + br_if(exit_depth)


class BranchAndExits(unittest.TestCase):
    def test_each_term_becomes_an_exit_branch_with_the_complement(self):
        code = both(get(1, 2) + I64_LT_U, BYTE + bytes([CONST, 48]) + I32_GE_U)
        self.assertEqual(branch_and_exits(code),
                         get(1, 2) + I64_GE_U + br_if(1) + BYTE + bytes([CONST, 48]) + I32_LT_U + br_if(1))

    def test_chain_of_three_terms_is_rewritten_from_the_last(self):
        first, second, third = get(1, 2) + I64_LT_S, BYTE + bytes([CONST, 48]) + I32_GE_U, BYTE + bytes([CONST, 57]) + I32_LE_U
        code = first + IF_I32 + second + ELSE + ZERO + END + IF_I32 + third + ELSE + ZERO + END + EQZ + br_if(1)
        self.assertEqual(branch_and_exits(code),
                         get(1, 2) + I64_GE_S + br_if(1) + BYTE + bytes([CONST, 48]) + I32_LT_U + br_if(1)
                         + BYTE + bytes([CONST, 57]) + I32_GT_U + br_if(1))

    def test_value_that_is_no_integer_comparison_keeps_a_zero_test(self):
        # A bare bool read and a float comparison: NaN makes < and >= both false.
        code = both(get(3), get(4, 5) + F64_LT)
        self.assertEqual(branch_and_exits(code), get(3) + EQZ + br_if(1) + get(4, 5) + F64_LT + EQZ + br_if(1))

    def test_negated_term_loses_its_zero_test(self):
        code = both(get(3) + EQZ, BYTE + EQZ)
        self.assertEqual(branch_and_exits(code), get(3) + br_if(1) + BYTE + br_if(1))

    def test_trap_guard_in_a_term_stays_before_its_load(self):
        guard = get(1, 2) + I64_GE_U + IF_VOID + UNREACHABLE + END
        code = both(get(3, 4) + I32_EQ, guard + BYTE + bytes([CONST, 45]) + I32_EQ)
        self.assertEqual(branch_and_exits(code),
                         get(3, 4) + I32_NE + br_if(1) + guard + BYTE + bytes([CONST, 45]) + I32_NE + br_if(1))

    def test_branch_out_of_a_term_crosses_one_label_fewer(self):
        # Depth 0 is the guard, 1 was the rewritten if, 2 and 3 lie outside.
        leave = get(1) + IF_VOID + get(2) + br_if(3) + br(2) + END
        inner = get(1) + IF_VOID + br(0) + END
        code = both(get(3, 4) + I32_EQ, leave + inner + get(5))
        lowered = get(1) + IF_VOID + get(2) + br_if(2) + br(1) + END
        self.assertEqual(branch_and_exits(code),
                         get(3, 4) + I32_NE + br_if(1) + lowered + inner + get(5) + EQZ + br_if(1))

    def test_term_that_branches_to_the_if_itself_is_left_alone(self):
        code = both(get(3), get(1) + IF_VOID + ONE + br(1) + END + get(5))
        self.assertEqual(branch_and_exits(code), code)

    def test_branch_table_in_a_term_is_left_alone(self):
        table = b"\x02\x40" + get(1) + b"\x0e\x01\x00\x02" + END
        code = both(get(3), table + get(5))
        self.assertEqual(branch_and_exits(code), code)

    def test_other_uses_of_the_value_are_left_alone(self):
        for code in (get(3) + IF_I32 + get(4) + ELSE + ZERO + END + IF_VOID + END,       # an if statement
                     get(3) + IF_I32 + get(4) + ELSE + ONE + END + EQZ + br_if(1),       # not an and
                     get(3) + IF_I32 + get(4) + ELSE + ZERO + END + br_if(1),            # no zero test
                     get(3) + IF_I32 + get(4) + ELSE + ZERO + ZERO + I32_EQ + END + EQZ + br_if(1)):
            self.assertEqual(branch_and_exits(code), code)

    def test_code_with_no_such_test_is_returned_unchanged(self):
        code = get(1, 2) + I64_LT_U + EQZ + br_if(1)
        self.assertIs(branch_and_exits(code), code)


SOURCE = """\
fn digits(data: []u8) -> usize {
    mut pos: usize = 0
    while pos < data.len and data[pos] >= '0' and data[pos] <= '9' { pos += 1 }
    return pos
}

fn unset(flags: []bool, limit: usize) -> usize {
    mut pos: usize = 0
    while pos < flags.len and pos < limit and !flags[pos] { pos += 1 }
    return pos
}

fn below(values: []f64, limit: f64) -> usize {
    mut pos: usize = 0
    while pos < values.len and values[pos] < limit { pos += 1 }
    return pos
}

// The second term reads one element ahead, so the last step is out of bounds.
fn ahead(data: []u8) -> usize {
    mut pos: usize = 0
    while pos < data.len and data[pos + 1] != 0 { pos += 1 }
    return pos
}

fn main() -> i32 {
    let flags = [2]bool { false, true }
    let values = [2]f64 { 1.0, 9.0 }
    if digits(view("12a")) + unset(view(flags), 2) + below(view(values), 5.0) != 4 { return 1 }
    return 0
}

test "the loop leaves at each term" {
    assert_equal(digits(view("123x")), 3)
    assert_equal(digits(view("123")), 3)
    assert_equal(digits(view("")), 0)
    assert_equal(digits(view("/1")), 0)
    assert_equal(digits(view(":1")), 0)
    assert_equal(digits(view("09:")), 2)
    let flags = [4]bool { false, false, true, false }
    assert_equal(unset(view(flags), 4), 2)
    assert_equal(unset(view(flags), 1), 1)
    assert_equal(unset(view(flags)[3..4], 9), 1)
}

test "a NaN ends a float comparison" {
    let zero = 0.0
    let values = [4]f64 { 1.0, 2.0, zero / zero, 3.0 }
    assert_equal(below(view(values), 5.0), 2)
    assert_equal(below(view(values), 2.0), 1)
    assert_equal(below(view(values)[0..2], 5.0), 2)
}

test "a later term still traps" traps index_out_of_bounds {
    print(ahead(view("abc")))
}
"""


class EveryBackendAgrees(unittest.TestCase):
    def test_exits_and_traps_match_the_other_backends(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "and_exits.crk"
            source.write_text(SOURCE)
            run = subprocess.run([sys.executable, str(ROOT / "crank"), "test", str(source), "--backend", "all"],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            built = Path(folder) / "out"
            build = subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "--target", "wasm",
                                    "--wasm-backend", "direct", "--verify-ir", "-o", str(built)],
                                   capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            # main reaches three loops on an `and`: none keeps `else i32.const 0 end i32.eqz br_if`.
            module = (built / "module.wasm").read_bytes()
            self.assertGreaterEqual(module.count(b"\x03\x40"), 3)
            self.assertNotIn(ELSE + ZERO + END + EQZ + b"\x0d", module)


if __name__ == "__main__":
    unittest.main()
