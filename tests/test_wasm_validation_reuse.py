"""Direct Wasm body validation accepts and rejects what it did before it was made faster."""
import random
from types import SimpleNamespace
import unittest

from crank_lang.backends.direct_wasm import body_verify, output_verify
from crank_lang.backends.direct_wasm.wasm_code import (
    BLOCK, BR, BR_IF, BR_TABLE, CALL, ELSE, END, GLOBAL_GET, GLOBAL_SET, IF,
    LOCAL_GET, LOCAL_SET, LOCAL_TEE, LOOP, Unsupported, decode_structure,
)
from crank_lang.backends.shared.wasm_reader import WasmReader
from crank_lang.ir.pass_verify import failure

MODULE = SimpleNamespace(_globals=[0, 0], _functions=[0, 0, 0], _signatures=[0, 0])
LOCALS = 3


def reference_body(stage, function, node, code, locals_count, module, *, dead=(), lines=()):
    """The walk as it was: every check on every instruction, every offset kept."""
    def invalid(reason):
        failure(stage, function, node, reason, target="direct-wasm")

    try:
        instructions = decode_structure(code)
    except Unsupported as error:
        invalid(f"missing instruction validation evidence ({error})")
    depth, pc = [], 0
    boundaries = set()
    for op, index, raw in instructions:
        boundaries.add(pc)
        pc += len(raw)
        if op in (LOCAL_GET, LOCAL_SET, LOCAL_TEE) and index >= locals_count:
            invalid(f"Wasm local {index} is outside the {locals_count} declared slots")
        if op in (GLOBAL_GET, GLOBAL_SET) and index >= len(module._globals):
            invalid(f"Wasm global {index} is not declared")
        if op == CALL and (index >= len(module._functions) or index in dead):
            invalid(f"Wasm call names missing function {index}")
        if op == 0x11:
            operand = WasmReader(raw[1:])
            if operand.leb() >= len(module._signatures) or operand.leb() != 0:
                invalid("Wasm indirect call has an invalid signature or table index")
        if op in (BR, BR_IF) and index > len(depth):
            invalid(f"Wasm branch depth {index} has no enclosing target")
        if op == BR_TABLE:
            operand = WasmReader(raw[1:])
            if any(operand.leb() > len(depth) for _ in range(operand.leb() + 1)):
                invalid("Wasm branch table has a missing target")
        if op in (BLOCK, LOOP, IF):
            depth.append(op)
        elif op == ELSE:
            if not depth or depth[-1] != IF:
                invalid("Wasm else has no unmatched if")
            depth[-1] = ELSE
        elif op == END:
            if not depth:
                invalid("Wasm body has an unmatched end")
            depth.pop()
    if depth:
        invalid("Wasm body has an unclosed control block")
    for offset, file, line in lines:
        if offset not in boundaries or not file or line < 1:
            invalid("Wasm statement source range does not start on an instruction")


def reference_sites(code, lines):
    if not lines:
        return []
    positions, pc = {}, 0
    for ordinal, (_, _, raw) in enumerate(decode_structure(code)):
        positions[pc] = ordinal
        pc += len(raw)
    return [(positions[offset], file, line) for offset, file, line in lines]


def outcome(check, *args, **kwargs):
    try:
        return "accepted", check(*args, **kwargs)
    except Exception as error:  # the kind and wording of a rejection must match too
        diagnostic = getattr(error, "diagnostic", None)
        return type(error).__name__, getattr(diagnostic, "message", str(error))


BODIES = {
    "empty": b"",
    "locals": b"\x20\x00\x21\x01\x22\x02\x1a",
    "local outside slots": b"\x20\x00\x20\x05\x1a\x1a",
    "local set outside slots": b"\x41\x01\x21\x03",
    "wide local index": b"\x20\x80\x01\x1a",
    "globals": b"\x23\x00\x24\x01",
    "undeclared global": b"\x23\x02\x1a",
    "undeclared global set": b"\x41\x00\x24\x07",
    "call": b"\x10\x00\x10\x02",
    "missing callee": b"\x10\x03",
    "dead callee": b"\x10\x01",
    "indirect call": b"\x41\x00\x11\x01\x00",
    "indirect signature": b"\x41\x00\x11\x02\x00",
    "indirect table": b"\x41\x00\x11\x00\x01",
    "block": b"\x02\x40\x0b",
    "loop with branch": b"\x03\x40\x0c\x00\x0b",
    "branch at function depth": b"\x0c\x00",
    "branch too deep": b"\x02\x40\x0c\x02\x0b",
    "conditional branch too deep": b"\x41\x01\x0d\x01",
    "branch table": b"\x02\x40\x41\x00\x0e\x01\x00\x01\x0b",
    "branch table target": b"\x02\x40\x41\x00\x0e\x01\x00\x02\x0b",
    "branch table default": b"\x41\x00\x0e\x00\x01",
    "if else": b"\x41\x01\x04\x7f\x41\x02\x05\x41\x03\x0b\x1a",
    "else outside if": b"\x05",
    "else in block": b"\x02\x40\x05\x0b",
    "second else": b"\x41\x01\x04\x40\x05\x05\x0b",
    "unmatched end": b"\x02\x40\x0b\x0b",
    "unclosed block": b"\x02\x40\x02\x40\x0b",
    "unclosed after else": b"\x41\x01\x04\x40\x05",
    "first of two faults": b"\x20\x09\x23\x09\x0b",
    "fault before unclosed": b"\x02\x40\x10\x09",
    "memory and constants": b"\x41\x80\x01\x28\x02\x00\x42\x7f\x1a\x1a",
    "undecodable": b"\xff\x00",
    "truncated": b"\x20",
}


class BodyValidationTests(unittest.TestCase):
    def assert_same(self, code, **options):
        expected = outcome(reference_body, "stage", "f", None, code, LOCALS, MODULE, **options)
        actual = outcome(body_verify.wasm_body, "stage", "f", None, code, LOCALS, MODULE, **options)
        self.assertEqual(actual, expected, (code.hex(), options))
        return actual

    def test_fixed_bodies_keep_their_verdict(self):
        verdicts = {}
        for name, code in BODIES.items():
            with self.subTest(name):
                verdicts[name] = self.assert_same(code, dead={1})[0]
        # The table must exercise both verdicts for the comparison to mean anything.
        self.assertEqual(verdicts["locals"], "accepted")
        self.assertEqual(verdicts["if else"], "accepted")
        for name in ("local outside slots", "dead callee", "else in block", "unclosed block", "unmatched end"):
            self.assertEqual(verdicts[name], "IRInvariantError", name)

    def test_source_ranges_keep_their_verdict(self):
        code = BODIES["if else"]
        for lines in ([(0, "a.crk", 1)], [(2, "a.crk", 1), (7, "a.crk", 2), (10, "a.crk", 3)],
                      [(1, "a.crk", 1)], [(len(code), "a.crk", 1)], [(0, "", 1)], [(0, "a.crk", 0)],
                      [(-1, "a.crk", 1)], [(0, "a.crk", 1), (3, "a.crk", 2)], ((4, "a.crk", 9),)):
            with self.subTest(lines=lines):
                self.assert_same(code, lines=lines)
        self.assertEqual(self.assert_same(code, lines=[(2, "a.crk", 1)])[0], "accepted")
        self.assertEqual(self.assert_same(code, lines=[(len(code), "a.crk", 1)])[0], "IRInvariantError")
        self.assertEqual(self.assert_same(b"", lines=[(0, "a.crk", 1)])[0], "IRInvariantError")
        # A structural fault is reported before a misplaced source range.
        self.assertIn("unclosed", self.assert_same(b"\x02\x40", lines=[(1, "a.crk", 1)])[1])

    def test_random_bodies_keep_their_verdict(self):
        pieces = [b"\x20\x00", b"\x21\x02", b"\x22\x03", b"\x23\x01", b"\x24\x02", b"\x10\x00", b"\x10\x01",
                  b"\x10\x05", b"\x11\x00\x00", b"\x11\x03\x00", b"\x02\x40", b"\x03\x7f", b"\x04\x40",
                  b"\x05", b"\x0b", b"\x0c\x00", b"\x0d\x01", b"\x0c\x03", b"\x0e\x01\x00\x01",
                  b"\x41\x80\x7f", b"\x1a", b"\x6a", b"\x28\x02\x10"]
        rng = random.Random(489)
        verdicts = set()
        for _ in range(600):
            code = b"".join(rng.choice(pieces) for _ in range(rng.randrange(0, 12)))
            lines = [(rng.randrange(0, len(code) + 2), rng.choice(("a.crk", "a.crk", "")), rng.randrange(0, 4))
                     for _ in range(rng.randrange(0, 3))]
            verdicts.add(self.assert_same(code, dead=rng.choice(((), {1})), lines=lines)[0])
        self.assertLessEqual({"accepted", "IRInvariantError"}, verdicts)


class SiteTests(unittest.TestCase):
    def test_sites_keep_their_instruction_numbers(self):
        code = BODIES["if else"]
        self.assertEqual(output_verify.sites(code, [(2, "a.crk", 1), (0, "a.crk", 2), (10, "b.crk", 3)]),
                         [(1, "a.crk", 1), (0, "a.crk", 2), (6, "b.crk", 3)])
        rng = random.Random(4890)
        for name, body in BODIES.items():
            for _ in range(8):
                lines = [(rng.randrange(-1, len(body) + 2), "a.crk", 1) for _ in range(rng.randrange(0, 4))]
                with self.subTest(name, lines=lines):
                    self.assertEqual(outcome(output_verify.sites, body, lines), outcome(reference_sites, body, lines))

    def test_offset_inside_an_instruction_is_not_a_site(self):
        with self.assertRaises(KeyError):
            output_verify.sites(BODIES["locals"], [(1, "a.crk", 1)])
        with self.assertRaises(KeyError):
            output_verify.sites(BODIES["locals"], [(len(BODIES["locals"]), "a.crk", 1)])


if __name__ == "__main__":
    unittest.main()
