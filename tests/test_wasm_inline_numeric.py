"""Inline numeric lowering agrees with the out-of-line checked helpers."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.shared.backend_ops import numeric_type
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
import test_direct_wasm as scalar
from crank_lang.backends.direct_wasm.wasm_binary import OP, local_get
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm import wasm_numeric as numeric


TYPES = ("i32", "u32", "u8", "i64", "u64", "usize", "f32", "f64")
INTEGERS = TYPES[:-2]
ARITHMETIC = ("+", "-", "*", "/", "%", "<<", ">>", "&", "|", "^")
COMPARISONS = ("==", "!=", "<", "<=", ">", ">=")
# SHA-256 of every helper request below. A helper body is the one source of
# its check, inline or called, so it changes only on purpose.
HELPER_DIGEST = "181995642d368d2be5e92b30aae95f2d2c4966749f03b6fdfb3922006ded19bb"


def helper_requests():
    for ty in TYPES:
        for op in ARITHMETIC:
            yield ("arithmetic", op, ty)
        for op in COMPARISONS:
            yield ("comparison", op, ty)
        for target in TYPES:
            yield ("cast", ty, target)
        yield ("sqrt", ty)
        yield ("negate", ty)


def integer_values(ty):
    t = numeric_type(ty)
    lo, hi = t.bounds.lower, t.bounds.upper - 1
    probes = {lo, lo + 1, hi - 1, hi, 0, 1, 2, 3, t.bits - 1, t.bits, t.bits + 1,
              255, 256, 1 << 31, (1 << 31) - 1, 1 << 32, 3037000499, 3037000500,
              -1, -2, -3, -(1 << 31), -(1 << 31) - 1}
    return sorted(x for x in probes if lo <= x <= hi)


FLOATS = ("0", "-0", "1.5", "-1.5", "2", "-1", "4", "0.5", "1e30", "-1e30", "1e308",
          "Infinity", "-Infinity", "NaN", "255.99", "-0.99", "2147483647.5",
          "-2147483648.9", "4294967296", "9223372036854775807", "-9223372036854775808",
          "18446744073709551615")


def values(ty):
    return FLOATS if ty.startswith("f") else tuple(str(x) for x in integer_values(ty))


@unittest.skipUnless(scalar.NODE, "Node is required for Wasm execution")
class InlineNumericTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked

    def execute(self, directory, cases):
        return scalar.DirectWasmTests.execute(self, directory, cases, timeout=120)

    def test_out_of_line_helpers_are_unchanged(self):
        digest, count = hashlib.sha256(), 0
        for key in helper_requests():
            try:
                h = getattr(numeric, key[0])(*key[1:])
            except ValueError:
                line = repr((key, "ValueError"))
            else:
                line = repr((key, h.params, h.result, h.locals, h.code.hex()))
                count += 1
            digest.update(line.encode() + b"\n")
        self.assertEqual((count, digest.hexdigest()), (184, HELPER_DIGEST))

    def test_narrow_overflow_checks_do_not_widen(self):
        requests = [(op, "u8") for op in "+-*"] + [(op, ty) for op in "+-" for ty in ("i32", "u32")]
        for op, ty in requests:
            with self.subTest(op=op, ty=ty):
                helper = numeric.arithmetic(op, ty)
                self.assertIn(helper.locals, ((), ("i32",)))
                self.assertFalse(any(instruction[0] in (0xa7, 0xac, 0xad)
                                     for instruction in decode(helper.code)))

    def test_stack_ops_are_the_whole_helper_body(self):
        for key in helper_requests():
            try:
                h = getattr(numeric, key[0])(*key[1:])
            except ValueError:
                continue
            if h.stack_ops is not None:
                with self.subTest(key=key):
                    pushes = b"".join(bytes([0x20, i]) for i in range(len(h.params)))
                    self.assertEqual(h.locals, ())
                    self.assertEqual(h.code, pushes + h.stack_ops)

    def program(self):
        """One exported function per numeric request; returns source and cases."""
        functions, cases = [], []

        def add(name, params, ret, body, args):
            signature = ", ".join(f"{p}: {t}" for p, t in params)
            functions.append(f"export extern \"C\" fn {name}({signature}) -> {ret} {{\n{body}\n}}")
            cases.extend((name, list(a)) for a in args)

        for i, ty in enumerate(TYPES):
            vs = values(ty)
            pairs = [(a, b) for a in vs for b in vs]
            ops = ("+", "-", "*", "/") if ty.startswith("f") else ARITHMETIC
            for j, op in enumerate(ops):
                add(f"a{i}_{j}", (("x", ty), ("y", ty)), ty, f"return x {op} y", pairs)
                if op not in ("+", "-", "*", "/"):
                    continue
                # Compound assignment lowers through the assignment COMBINE step.
                add(f"c{i}_{j}", (("x", ty), ("y", ty)), ty, f"mut z = x\nz {op}= y\nreturn z", pairs)
            for j, op in enumerate(COMPARISONS):
                add(f"q{i}_{j}", (("x", ty), ("y", ty)), "bool", f"return x {op} y", pairs)
            for j, target in enumerate(TYPES):
                add(f"k{i}_{j}", (("x", ty),), target, f"return x as {target}", [(v,) for v in vs])
            if ty == "f64":  # sqrt is declared for f64 only
                add(f"s{i}", (("x", ty),), ty, "return sqrt(x)", [(v,) for v in vs])
            if ty.startswith("f"):
                add(f"n{i}", (("x", ty),), ty, "return -x", [(v,) for v in vs])
            elif ty.startswith("i"):
                add(f"n{i}", (("x", ty),), ty, "return -x", [(v,) for v in vs])
        return functions, cases

    def run_backend(self, checker, inline, cases):
        backend = DirectWasmBackend(checker, inline_numeric=inline)
        data, manifest = backend.generate()
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "module.wasm").write_bytes(data)
            (directory / "module.json").write_text(json.dumps(manifest))
            return backend, self.execute(directory, cases)

    def test_inline_matches_out_of_line_at_boundaries(self):
        functions, cases = self.program()
        # The second module stores to memory, so every function is lowered by
        # MemoryEmitter instead of FunctionEmitter.
        memory = 'export extern "C" fn in_memory(x: i32, y: i32) -> i32 {\nmut a = [1]i32 {x}\na[0] += y\nreturn a[0]\n}'
        memory_cases = [("in_memory", [a, b]) for a in values("i32") for b in values("i32")]
        for label, source, run in (("scalar", functions, cases),
                                   ("memory", functions + [memory], cases + memory_cases)):
            checker = self.checked("\n".join(source))
            with self.subTest(emitter=label):
                inline_backend, inline = self.run_backend(checker, True, run)
                outline_backend, outline = self.run_backend(checker, False, run)
                self.assertEqual(inline_backend.memory, label == "memory")
                self.assertEqual(inline_backend.numeric_forms.keys(), outline_backend.numeric_forms.keys())
                self.assertEqual(len(inline), len(run))
                traps = sum("trap" in r for r in outline)
                self.assertGreater(traps, 0)
                self.assertGreater(len(run) - traps, 0)
                for case, a, b in zip(run, inline, outline, strict=True):
                    if a != b:
                        self.assertEqual(a, b, case)

    def test_literal_products_at_quotient_boundaries(self):
        functions, cases, expected = [], [], []
        for ty in ("u64", "usize", "i64"):
            bounds = numeric_type(ty).bounds
            lo, hi = bounds.lower, bounds.upper - 1
            factors = [0, 1, 2, 10, 3037000500, hi]
            factors += [lo, -10, -3, -2, -1] if lo < 0 else [1 << 63]
            for factor in factors:
                probes = {lo, hi, -1, 0, 1}
                if factor:
                    for limit in (lo, hi):
                        probes.update(limit // factor + step for step in (-1, 0, 1))
                for body in (f"return x * {factor}", f"return {factor} * x",
                             f"mut y = x y *= {factor} return y"):
                    name = f"product{len(functions)}"
                    functions.append(f'export extern "C" fn {name}(x: {ty}) -> {ty} {{ {body} }}')
                    for x in sorted(probes):
                        if bounds.contains(x):
                            cases.append((name, [str(x)]))
                            value = x * factor
                            expected.append({"value": str(value)} if bounds.contains(value) else {"trap": True})
        checker = self.checked("\n".join(functions))
        for inline in (True, False):
            _, results = self.run_backend(checker, inline, cases)
            for case, result, want in zip(cases, results, expected, strict=True):
                self.assertEqual(result, want, (inline, case))

    def test_literal_product_captures_effects_and_memory_operand_once(self):
        checker = self.checked('''
        fn bump(x: mut i64) -> i64 { x += 1 return x }
        export extern "C" fn run(x: i64) -> i64 {
            mut y = x
            mut a = [1]i64 { 10 * bump(mut y) }
            a[0] *= -2
            return a[0] + y
        }
        ''')
        cases = [("run", [str(x)]) for x in (4, (1 << 63) // 20, (1 << 63) // 10, (1 << 63) - 1)]
        _, results = self.run_backend(checker, True, cases)
        self.assertEqual(results, [{"value": "-95"}, {"trap": True}, {"trap": True}, {"trap": True}])

    def test_plain_operators_need_no_helper_or_call(self):
        parts = []
        for i, ty in enumerate(TYPES):
            ops = ("+", "-", "*") if ty.startswith("f") else ("/", "%", "&", "|", "^")
            for j, op in enumerate(ops + COMPARISONS):
                ret = "bool" if op in COMPARISONS else ty
                parts.append(f"export extern \"C\" fn f{i}_{j}(x: {ty}, y: {ty}) -> {ret} {{ return x {op} y }}")
        checker = self.checked("\n".join(parts))
        inline = DirectWasmBackend(checker)
        inline.generate()
        outline = DirectWasmBackend(checker, inline_numeric=False)
        outline.generate()
        self.assertEqual(inline.helpers, {})
        self.assertEqual(outline.helpers.keys(), inline.numeric_forms.keys())
        self.assertEqual(len(inline.module._functions), len(parts))
        for (category, *args), form in inline.numeric_forms.items():
            self.assertIsNotNone(form.stack_ops)
        for name, index in inline.functions.items():
            i, j = (int(x) for x in name[1:].split("_"))
            ty = TYPES[i]
            ops = ("+", "-", "*") if ty.startswith("f") else ("/", "%", "&", "|", "^")
            op = (ops + COMPARISONS)[j]
            category = "comparison" if op in COMPARISONS else "arithmetic"
            form = inline.numeric_forms[(category, op, ty)]
            # Operands stay on the stack, then the bare operator: no call.
            tail = local_get(0) + local_get(1) + form.stack_ops + OP["return"] + OP["unreachable"] + OP["end"]
            self.assertTrue(inline.module._bodies[index].endswith(tail), name)

    def test_checked_operators_run_in_place(self):
        functions, _ = self.program()
        memory = 'export extern "C" fn in_memory(x: i32, y: i32) -> i32 {\nmut a = [1]i32 {x}\na[0] += y\nreturn a[0]\n}'
        for label, source in (("scalar", functions), ("memory", functions + [memory])):
            with self.subTest(emitter=label):
                inline = DirectWasmBackend(self.checked("\n".join(source)))
                inline.generate()
                # No helper is declared, so no body can call one.
                self.assertEqual(inline.helpers, {})
                self.assertTrue(any(form.stack_ops is None for form in inline.numeric_forms.values()))
                if label == "scalar":
                    self.assertEqual(len(inline.module._functions), len(source))

    def test_nested_checked_operations_match_out_of_line(self):
        # Every inlined check of a function shares one set of scratch locals.
        source = [
            "export extern \"C\" fn nest32(a: i32, b: i32, c: i32) -> i32 { return (a + b) * (b - c) + (a * c - (b + a)) }",
            "export extern \"C\" fn nest64(a: i64, b: i64, c: i64) -> i64 { return -((a + b) * (b - c)) + (a * c - (b + a)) }",
            "export extern \"C\" fn nest8(a: u8, b: u8, c: u8) -> u8 { return (a + b) * (b - c) + (((a as i32) + 1) as u8) }",
            "export extern \"C\" fn steps(a: i64, b: i64, c: i64) -> i64 {\nmut z = a * b\nz += (z - c) * (b + c)\n"
            "z -= ((a as i32) + 1) as i64\nreturn z\n}",
        ]
        memory = 'export extern "C" fn in_memory(x: i32, y: i32) -> i32 {\nmut a = [1]i32 {x}\na[0] += y\nreturn a[0]\n}'
        grids = {"i32": (-(1 << 31), -1, 0, 1, 46341, (1 << 31) - 1), "u8": (0, 1, 15, 16, 255),
                 "i64": (-(1 << 63), -1, 0, 1, 3037000500, (1 << 63) - 1)}
        cases = [(name, [str(a), str(b), str(c)])
                 for name, ty in (("nest32", "i32"), ("nest64", "i64"), ("nest8", "u8"), ("steps", "i64"))
                 for a in grids[ty] for b in grids[ty] for c in grids[ty]]
        for label, functions in (("scalar", source), ("memory", source + [memory])):
            with self.subTest(emitter=label):
                checker = self.checked("\n".join(functions))
                _, inline = self.run_backend(checker, True, cases)
                _, outline = self.run_backend(checker, False, cases)
                traps = sum("trap" in r for r in outline)
                self.assertGreater(traps, 0)
                self.assertGreater(len(cases) - traps, 0)
                for case, a, b in zip(cases, inline, outline, strict=True):
                    if a != b:
                        self.assertEqual(a, b, case)

    def test_invalid_backend_option(self):
        with self.assertRaises(ValueError):
            DirectWasmBackend(self.checked("fn main() {}"), inline_numeric=1)


if __name__ == "__main__":
    unittest.main()
