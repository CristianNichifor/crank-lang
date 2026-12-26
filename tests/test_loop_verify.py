"""Reject forged range-loop metadata and invalid unchecked additions."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm import direct_wasm_memory
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.ir import bounds_facts, pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from tools.checks.conformance import checked


RANGE = """export extern "C" fn probe(n: u32) -> u32 {
    mut sum: u32 = 0
    for i in 3..n {
        if i == 5 { continue }
        sum += i
    }
    return sum
}
"""
INCLUSIVE = """export extern "C" fn probe(n: u32) -> u32 {
    mut sum: u32 = 0
    for i in 3..=n {
        if i == 5 { continue }
        sum += i
    }
    return sum
}
"""
WHILE = """export extern "C" fn probe(n: usize) -> usize {
    let slots = [2]usize { 0, n }
    mut i: usize = slots[0]
    while i < 10 {
        i = n
        i += 1
    }
    return i
}
"""
BACKENDS = ((CBackend, "native", bounds_facts), (DirectWasmBackend, "direct-wasm", direct_wasm_memory))


def program(source):
    with TemporaryDirectory() as directory:
        path = Path(directory, "loop.crk")
        path.write_text(source)
        return checked(path)


class LoopVerificationTests(unittest.TestCase):
    def test_range_replay_requires_an_unmodified_induction_and_strict_guard(self):
        for backend, target, _ in BACKENDS:
            for change in ("step", "limit", "different binding", "floor", "write", "outside"):
                with self.subTest(target=target, change=change):
                    ir = program(RANGE)
                    body = ir.functions["probe"].children
                    loop = next(n for n in pass_verify.nodes(body) if n.kind == "while")
                    guard, step = loop.children[0], loop.attrs["body"][-1]
                    if change == "step":
                        step.children[1].value = 2
                    elif change == "limit":
                        guard.value = "<="
                    elif change == "different binding":
                        guard.children[0] = deepcopy(guard.children[1])
                    elif change == "floor":
                        guard.attrs["index_floor"] = 4
                    elif change == "write":
                        write = deepcopy(step)
                        write.attrs.pop("step_proof")
                        write.attrs.pop("range_step")
                        loop.attrs["body"].insert(0, write)
                    else:
                        body[0].attrs["range_step"] = True
                    with pass_verify.verification(target), self.assertRaisesRegex(IRInvariantError, "range induction"):
                        backend(ir).generate()

    def test_inclusive_range_replay_requires_the_exit_before_the_step(self):
        changes = ("no exit", "strict guard", "other limit", "unmarked exit", "exit falls through",
                   "labelled exit", "half-open marked", "exit elsewhere")
        for backend, target, _ in BACKENDS:
            for change in changes:
                with self.subTest(target=target, change=change):
                    ir = program(RANGE if change == "half-open marked" else INCLUSIVE)
                    body = ir.functions["probe"].children
                    loop = next(n for n in pass_verify.nodes(body) if n.kind == "while")
                    guard, steps = loop.children[0], loop.attrs["body"]
                    if change == "half-open marked":
                        guard.attrs["range_inclusive"] = True
                    else:
                        leave = steps[-2]
                        self.assertEqual((guard.value, leave.kind, leave.attrs.get("range_exit")), ("<=", "if", True))
                        if change == "no exit":
                            del steps[-2]
                        elif change == "strict guard":
                            guard.value = "<"
                        elif change == "other limit":
                            leave.children[0].children[1] = deepcopy(leave.children[0].children[0])
                        elif change == "unmarked exit":
                            leave.attrs.pop("range_exit")
                        elif change == "exit falls through":
                            leave.attrs["body"] = []
                        elif change == "labelled exit":
                            leave.attrs["body"][0].value = "outer"
                        else:
                            body[0].attrs["range_exit"] = True
                    with pass_verify.verification(target), self.assertRaisesRegex(IRInvariantError, "range induction"):
                        backend(ir).generate()

    def test_negative_range_limits_verify_after_lowering(self):
        for op in ("..", "..="):
            for end in ("-2", "(1 - 3)", "-128"):
                with self.subTest(op=op, end=end), pass_verify.verification("both"):
                    program("fn main() { for i in -3 as i8" + op + end + " { print(i) } }")

    def test_a_continue_of_an_inner_loop_is_not_one_of_the_range(self):
        inner = """export extern "C" fn probe(n: u32) -> u32 {
    let a = [3]u32 { 1, 2, 3 }
    mut sum: u32 = 0
    for i in 0..n {
        for x in a {
            if x == 2 { continue }
            sum += x
        }
    }
    return sum
}
"""
        # What the inner loop walks is read before its first round: this continue is one of the range.
        walked = """error Error { Odd }
fn some(a: []u32, i: usize) -> Error![]u32 {
    if i == 1 { fail Error.Odd }
    return a
}
fn main() {
    let a = [3]u32 { 1, 2, 3 }
    mut sum: u32 = 0
    for i in 0..a.len {
        for x in some(a[0..], i) catch { continue } { sum += x }
    }
    print(sum)
}
"""
        for source in (inner, inner.replace("0..n", "0..=n"), inner.replace("continue", "break"), walked):
            for backend, target, _ in BACKENDS:
                with self.subTest(source=source, target=target):
                    ir = program(source)
                    with pass_verify.verification(target):
                        backend(ir).generate()
        ir = program(walked)
        latch = next(n for n in pass_verify.nodes(ir.functions["main"].children) if n.attrs.get("latched"))
        del latch.attrs["latched"]
        step = next(n for n in pass_verify.nodes(ir.functions["main"].children) if "range_step" in n.attrs)
        del step.attrs["range_step"]
        with pass_verify.verification("native"), self.assertRaisesRegex(IRInvariantError, "continue bypasses"):
            CBackend(ir).generate()

    def test_inclusive_range_keeps_its_own_condition_in_c(self):
        counting = INCLUSIVE.replace("if i == 5 { continue }", "").replace("sum += i", "sum += 2")
        for source in (INCLUSIVE, counting):
            with self.subTest(source=source):
                emitted = CBackend(program(source)).generate()[0]
                self.assertNotIn("; UNI_LOOP_END(", emitted)
        self.assertIn("; UNI_LOOP_END(", CBackend(program(counting.replace("..=", ".."))).generate()[0])

    def test_while_write_invalidates_the_guard_before_the_increment(self):
        for backend, target, producer in BACKENDS:
            with self.subTest(target=target):
                ir = program(WHILE)
                with patch.object(producer, "exact_step", lambda n, facts: n.kind == "assign" and n.value == "+="):
                    with pass_verify.verification(target), self.assertRaisesRegex(IRInvariantError, "live upper bound"):
                        backend(ir).generate()

    def test_valid_step_checks_preserve_generated_bytes(self):
        for source in (RANGE, RANGE.replace("if i == 5 { continue }", ""), INCLUSIVE,
                       INCLUSIVE.replace("if i == 5 { continue }", ""), WHILE,
                       WHILE.replace("i = n", "if n == 0 { break }")):
            for backend, target, _ in BACKENDS:
                with self.subTest(source=source, target=target):
                    ir = program(source)
                    expected = backend(ir).generate()[0]
                    with pass_verify.verification(target):
                        self.assertEqual(backend(ir).generate()[0], expected)
