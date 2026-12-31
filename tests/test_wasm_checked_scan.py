"""Checked distances in forward scanners with an exiting slow path."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import wasm_tidy
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.shared.wasm_binary import OP, const, local_get, local_set, local_tee, memory_op
from test_wasm_search_descriptor import emit
from test_wasm_tidy import BLOCK, LOOP, IF, IF_I32, ELSE, END, TRAP, br, br_if, table
import test_wasm_binary


# Start 0, upper bound 1, position 2, digit 3, total 4, saved byte 5.
START = local_get(0) + local_set(2)
ZERO = const(0, "i32") + local_set(4)
LIMIT = local_get(2) + local_get(1) + OP["i64.ge_u"] + br_if(1)
MASK = const(255, "i32") + OP["i32.and"]
DIGIT = (local_get(2) + OP["i32.wrap_i64"] + memory_op("i32.load8_u") + local_tee(5)
         + const(48, "i32") + OP["i32.sub"] + MASK + local_tee(3) + const(9, "i32") + OP["i32.gt_u"])
DIFFERENCE = local_get(2) + local_get(0)
CHECK = DIFFERENCE + OP["i64.lt_u"] + IF + TRAP + END
WIDTH = DIFFERENCE + OP["i64.sub"] + const(9, "i64") + OP["i64.eq"]
EITHER = IF_I32 + const(1, "i32") + ELSE + CHECK + WIDTH + END
OVERWRITE = local_get(1) + local_set(2)
REJECT = IF + local_get(5) + IF + OVERWRITE + END + br(2) + END
USE = local_get(4) + local_get(3) + OP["i32.add"] + local_set(4)
STEP = local_get(2) + const(1, "i64") + OP["i64.add"] + local_set(2)
BODY = START + ZERO + BLOCK + LOOP + LIMIT + DIGIT + EITHER + REJECT + USE + STEP + br(0) + END + END


def folded(code):
    return b"".join(raw for _, _, raw in wasm_tidy._guarded_bytes(decode(code)))


SCAN = """
fn scan(line: []u8, from: usize) -> u32 {
    let start = from
    mut pos = start
    mut total: u32 = 0
    while pos < line.len {
        let byte = line[pos]
        let digit = int.wrapping_sub(byte, '0')
        if digit > 9 or pos - start == 9 {
            if byte != ' ' { pos = line.len }
            break
        }
        total = int.wrapping_add(int.wrapping_mul(total, 10), digit as u32)
        pos += 1
    }
    return total ^ (pos as u32)
}
export extern "C" fn entry(start: usize) -> u32 {
    return scan("1234567890 42!", start)
}
"""


class ScanDistance(unittest.TestCase):
    def test_only_the_proved_trap_and_byte_mask_disappear(self):
        for body in (BODY, BODY.replace(ZERO, b""), BODY.replace(START, local_get(1) + local_tee(0) + local_set(2)),
                     BODY.replace(OVERWRITE, BLOCK + local_get(5) + br_if(0) + END + OVERWRITE)):
            self.assertEqual(folded(body), body.replace(CHECK, b"").replace(MASK, b""))

    def test_other_writes_steps_and_bounds_keep_the_check(self):
        for change in (BODY.replace(START, OVERWRITE), BODY.replace(ZERO, OVERWRITE),
                       BODY.replace(LIMIT, LIMIT + OVERWRITE), BODY.replace(USE, USE + OVERWRITE),
                       BODY.replace(USE, USE + local_get(2) + local_set(0)),
                       BODY.replace(STEP, STEP.replace(const(1, "i64"), const(2, "i64"))),
                       BODY.replace(OP["i64.ge_u"], OP["i64.gt_u"]),
                       BODY.replace(LIMIT, LIMIT.replace(br_if(1), br_if(0))),
                       BODY.replace(WIDTH, WIDTH.replace(local_get(0), local_get(1)))):
            self.assertIn(CHECK, folded(change))

    def test_a_rejected_byte_must_never_restart_the_scan(self):
        for path in (OVERWRITE + br(1), OVERWRITE + local_get(5) + br_if(1) + br(2),
                     BLOCK + OVERWRITE + local_get(5) + br_if(2) + END + br(2),
                     OVERWRITE + local_get(5) + table(1, 2), OVERWRITE + br(0),
                     OVERWRITE + br(2) + ELSE + OVERWRITE):
            self.assertIn(CHECK, folded(BODY.replace(REJECT, IF + path + END)))

    def test_statement_lowering_reaches_the_rewrite(self):
        with patch.object(wasm_tidy, "_scan_distance", return_value=None):
            baseline = emit(SCAN).encode()
        self.assertLess(len(emit(SCAN).encode()), len(baseline))

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_first_nine_digits_delimiters_and_empty_tail(self):
        test_wasm_binary.EngineTests().run_module(emit(SCAN), """
assert.equal(e.entry(0n), 123456789 ^ 14);
assert.equal(e.entry(1n), 234567890 ^ 10);
assert.equal(e.entry(10n), 10);
assert.equal(e.entry(11n), 42 ^ 14);
assert.equal(e.entry(14n), 14);
assert.throws(() => e.entry(-1n), WebAssembly.RuntimeError);
""")
