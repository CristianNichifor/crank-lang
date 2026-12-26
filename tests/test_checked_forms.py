"""Checks that native code tests in a cheaper form give the result, or the trap, of the plain checked operations."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend, checked_forms
from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir import pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from tools.checks.conformance import checked
from tools.checks.fuzz_differential import native_status

TOP = {"u32": 2**32 - 1, "u64": 2**64 - 1, "usize": 2**64 - 1}
COMPARE = {"<": int.__lt__, "<=": int.__le__, ">": int.__gt__, ">=": int.__ge__}


def compile_text(text, directory):
    path = Path(directory, "forms.crk")
    path.write_text(text, encoding="utf-8")
    return checked(path)


def emitted(text):
    with TemporaryDirectory() as directory:
        return backend.CBackend(compile_text(text, directory)).generate()[0]


def interpreted(typed, choice):
    """(output, None) or (output, (code, line)) of one run."""
    lines = []
    try:
        Interpreter(typed, lines.append, input_reader=_reader(choice)).run()
    except Fault as fault:
        return lines, (fault.diagnostic.code, fault.diagnostic.token.line)
    return lines, None


def trapped(program, choice):
    """One run that ends in a trap. A core limit of one byte keeps Linux from starting its slow crash reporter."""
    def limit():
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (1, 1))
    return subprocess.run([program], input=choice, capture_output=True, timeout=60, preexec_fn=limit if sys.platform == "linux" else None)


def _reader(data):
    left = [data]

    def read(size):
        taken, left[0] = left[0][:size], left[0][size:]
        return taken
    return read


MAIN = """import "core:host" as core_host
import "core:io"

error Error { include io.Error }

fn part(data: []u8, from: usize, size: usize) -> usize { return data[from..from + size].len }
"""


def cases():
    """(function text, call, value or trap code, how far past the limit) at each edge of each form."""
    found = []
    for ty, top in TOP.items():
        for number, offset in enumerate((1, 16, top)):
            for sign, relation in COMPARE.items():
                for shape, form in enumerate((f"x + {offset} {sign} y", f"y {sign} x + {offset}", f"{offset} + x {sign} y")):
                    name = f"f_{ty}_{number}_{['lt', 'le', 'gt', 'ge'][list(COMPARE).index(sign)]}_{shape}"
                    text = f"fn {name}(x: {ty}, y: {ty}) -> bool {{ while {form} {{ return true }} return false }}"
                    for x in {0, 1, top - offset, min(top, top - offset + 1), top}:
                        for y in {0, offset - 1, offset, min(top, offset + 1), min(top, x + offset), top}:
                            total = x + offset
                            value = "R002" if total > top else str(relation(*((y, total) if shape == 1 else (total, y)))).lower()
                            found.append((text, f"{name}({x}, {y})", value, total - top))
        bits = top.bit_length()
        for label, spelled, most in (("byte", "x as u8", 255), ("mask", f"(x & 4095)", 4095), ("part", f"(x >> {bits - 9})", 511),
                                     ("bit", "1", 1), ("all", "x", top)):
            name = f"s_{ty}_{label}"
            value_type = "" if label in {"mask", "part", "all"} else f" as {ty}"
            text = f"fn {name}(x: {ty}, count: {ty}) -> {ty} {{ return {spelled}{value_type} << count }}"
            for value in {0, 1, most // 2 + 1, most}:
                x = value << (bits - 9) if label == "part" else value
                if label == "bit": value = 1
                room = bits - value.bit_length()
                for count in {0, 1, bits - most.bit_length(), min(top, bits - most.bit_length() + 1), room, room + 1, bits - 1, bits, top}:
                    result = "R007" if count >= bits else "R002" if value << count > top else str(value << count)
                    found.append((text, f"{name}({x}, {count})", result, count - min(room, bits - 1)))
    # data[at..at + size]: with u16 operands Clang knows that the sum fits, with usize ones it does not.
    for ty in ("u16", "usize"):
        text = (f"fn cut_{ty}(at: {ty}, size: {ty}) -> usize {{ let data = [300]u8 {{ repeat 1 }} let from = at as usize "
                "return part(data, from, size as usize) }")
        for at in (0, 1, 299, 300, 301, 65535) + ((TOP[ty] - 1, TOP[ty]) if ty == "usize" else ()):
            for size in {0, 1, max(0, 300 - at), max(0, 301 - at), 300, 301, 65535, TOP.get(ty, 65535)}:
                value = "R002" if at + size > TOP["usize"] else "R004" if at + size > 300 else str(size)
                found.append((text, f"cut_{ty}({at}, {size})", value, at + size - (TOP["usize"] if value == "R002" else 300)))
    return found


@unittest.skipUnless(shutil.which("clang"), "Clang is not installed")
class CheckedFormRunTests(unittest.TestCase):
    def test_every_edge_gives_the_same_value_or_the_same_trap(self):
        rows = cases()
        safe = [row for row in rows if not row[2].startswith("R0")]
        # A call that traps needs a run of its own, which two input bytes choose. Each function gets the one just
        # past its limit, where a wrong bound shows, and the farthest one, for each trap code.
        ways = {}
        for row in rows:
            if row[2].startswith("R0"): ways.setdefault((row[0], row[2]), []).append(row)
        risky = [row for found in ways.values() for row in dict.fromkeys((min(found, key=lambda row: row[3]), max(found, key=lambda row: row[3])))]
        texts = list(dict.fromkeys(row[0] for row in rows))
        source = MAIN + "\n".join(texts) + "\nfn all() {\n" + "\n".join(f"    print({call})" for _, call, _, _ in safe) + "\n}\n"
        source += ("fn main(host: core_host.Host) -> Error!void {\n    mut heap = system_allocator()\n    mut choice: usize = 0\n"
                   "    with IO = core_host.stdio(host) {\n        let input = try io.read_all(mut heap)\n"
                   "        choice = input[0] as usize * 256 + input[1] as usize\n    }\n    if choice == 0 { all() }\n")
        first = source.count("\n") + 1
        source += "\n".join(f"    if choice == {n} {{ print({call}) }}" for n, (_, call, _, _) in enumerate(risky, 1)) + "\n    return\n}\n"
        self.assertGreater(len(risky), 60)
        self.assertGreater(first, len(texts))
        with TemporaryDirectory() as directory:
            typed = compile_text(source, directory)
            programs = {}
            for release in (False, True):
                out = Path(directory, "release" if release else "debug")
                backend.build(typed, out, target="native", optimize=release, native_artifact="exe")
                programs[release] = out / host_target().program_name
            expected = "".join(value + "\n" for _, _, value, _ in safe).encode()
            for release, program in programs.items():
                run = subprocess.run([program], input=bytes(2), capture_output=True, timeout=60)
                self.assertEqual((run.returncode, run.stdout.replace(b"\r\n", b"\n")), (0, expected), release)
            lines = source.split("\n")
            for n, (text, call, code, _) in enumerate(risky, 1):
                line = lines.index(text) + 1
                if call.startswith("cut_"): line = next(n for n, text in enumerate(lines, 1) if text.startswith("fn part("))
                choice = bytes(divmod(n, 256))
                with self.subTest(call=call):
                    self.assertEqual(interpreted(typed, choice), ([], (code, line)))
                    debug = trapped(programs[False], choice)
                    self.assertEqual(native_status(debug.returncode, debug.stderr, False), "trap")
                    self.assertIn(f"forms.crk:{line}:", debug.stderr.decode())
                    self.assertIn(f"error[{code}]", debug.stderr.decode())
                    fast = trapped(programs[True], choice)
                    self.assertEqual((native_status(fast.returncode, fast.stderr, True), fast.stdout), ("trap", b""))


@unittest.skipUnless(shutil.which("clang"), "Clang is not installed")
class CheckedFormPlaceTests(unittest.TestCase):
    def test_a_trap_names_the_place_of_the_operation_that_fails(self):
        """Expressions over several lines: the sum, the shift and the range report their own line and column, not those around them."""
        top = TOP["u64"]
        source = MAIN + f"""fn right(x: u64, y: u64) -> bool {{
    while y <
        x + 1 {{ return true }}
    return false
}}
fn left(x: u64, y: u64) -> bool {{
    while x
        + 7
        >= y {{ return true }}
    return false
}}
fn literal_first(x: u64, y: u64) -> bool {{
    while y
        >= 7
        + x {{ return true }}
    return false
}}
fn joined(x: u64, y: u64) -> bool {{
    while y == 3 and
        y <=
        x + 1 {{ return true }}
    return false
}}
fn base(data: []u8, at: usize, y: usize) -> bool {{
    while y <
        data[at] as usize
        + 1 {{ return true }}
    return false
}}
fn shifted(x: u64, count: u64) -> u64 {{
    return 1 |
        (x & 255)
        << count
}}
fn ranged(data: []u8, at: usize, size: usize) -> usize {{
    return data[
        at..
        at
        + size].len
}}
fn main(host: core_host.Host) -> Error!void {{
    mut heap = system_allocator()
    mut choice: usize = 0
    with IO = core_host.stdio(host) {{
        let input = try io.read_all(mut heap)
        choice = input[0] as usize
    }}
    let data = [3]u8 {{ repeat 1 }}
    if choice == 0 {{ print(right({top}, 1)) }}
    if choice == 1 {{ print(left({top}, 1)) }}
    if choice == 2 {{ print(literal_first({top}, 1)) }}
    if choice == 3 {{ print(joined({top}, 3)) }}
    if choice == 4 {{ print(base(data, 3, 1)) }}
    if choice == 5 {{ print(shifted(255, 57)) }}
    if choice == 6 {{ print(shifted(255, 64)) }}
    if choice == 7 {{ print(ranged(data, 1, {TOP["usize"]})) }}
    if choice == 8 {{ print(ranged(data, 1, 3)) }}
    return
}}
"""
        codes = ("R002", "R002", "R002", "R002", "R004", "R002", "R007", "R002", "R004")
        with TemporaryDirectory() as directory:
            typed = compile_text(source, directory)
            backend.build(typed, Path(directory, "debug"), target="native", optimize=False, native_artifact="exe")
            for choice, code in enumerate(codes):
                with self.subTest(choice=choice):
                    with self.assertRaises(Fault) as raised:
                        Interpreter(typed, lambda text: None, input_reader=_reader(bytes([choice]))).run()
                    found = raised.exception.diagnostic
                    run = trapped(Path(directory, "debug", host_target().program_name), bytes([choice]))
                    self.assertEqual(found.code, code)
                    self.assertIn(f"forms.crk:{found.token.line}:{found.token.col}: error[{code}]", run.stderr.decode())


class CheckedFormShapeTests(unittest.TestCase):
    def test_a_limit_with_an_effect_or_a_trap_keeps_the_order_of_the_sum(self):
        for body in ("x + 4 < next(mut y)", "next(mut y) > x + 4", "x + 4 < data[y]", "x + 4 < y + 1", "x + 4 < y - 1", "x - 4 < y", "x + y < y"):
            text = ("module shapes\nfn next(y: mut u64) -> u64 { y += 1  return y }\n"
                    f"export fn probe(data: []u64, x: u64, start: usize) -> bool {{ mut y: u64 = 7  let _s = start  while {body} {{ return true }} return false }}\n")
            if "data[y]" in body: text = text.replace("data[y]", "data[start]")
            with self.subTest(body=body):
                self.assertNotIn("uni_sum_", emitted(text))

    def test_narrow_and_signed_sums_stay_plain(self):
        for ty in ("u8", "u16", "i32", "i64"):
            with self.subTest(ty=ty):
                self.assertNotIn("uni_sum_", emitted(f"module shapes\nexport fn probe(x: {ty}, y: {ty}) -> bool {{ while x + 1 < y {{ return true }} return false }}\n"))

    def test_a_sum_that_is_tested_once_stays_plain(self):
        # examples/packet-report.crk tests one sum for each packet, and took 0.5% more instructions.
        for body in ("return x + 4 < y", "if x + 4 < y { return true } return false", "while y > 0 { if x + 4 < y { return true } } return false"):
            with self.subTest(body=body):
                self.assertNotIn("uni_sum_", emitted(f"module shapes\nexport fn probe(x: u64, y: u64) -> bool {{ {body} }}\n"))

    def test_a_sum_that_a_loop_leaves_alone_stays_for_clang_to_hoist(self):
        def probe(step):
            return emitted("module shapes\nexport fn probe(from: usize, to: usize) -> usize {\n    mut low = from\n    mut high = to\n"
                           f"    while low + 1 < high {{ {step} }}\n    return low\n}}\n")
        self.assertNotIn("uni_sum_", probe("high -= 2"))
        self.assertIn("uni_sum_below_usize(", probe("low += 2"))
        self.assertIn("uni_sum_below_usize(", probe("low += 2  high -= 2"))

    def test_shift_room(self):
        def probe(value, ty="u64"):
            text = emitted(f"module shapes\nexport fn probe(x: u64, y: u32, b: u8, count: {ty}) -> {ty} {{ return {value} << count }}\n")
            return "uni_short_shl_" in text
        self.assertTrue(probe("b as u64"))
        self.assertTrue(probe("y as u64"))
        self.assertTrue(probe("(x & 7)"))
        self.assertTrue(probe("(y & 7)", "u32"))
        self.assertFalse(probe("x"))
        self.assertFalse(probe("y", "u32"))

    def test_a_wrong_claim_about_a_comparison_is_refused(self):
        original = checked_forms.compared_sum

        def strict(node):
            found = original(node)
            return found and found._replace(strict=not found.strict)

        def negated(node):
            found = original(node)
            return found and found._replace(negated=not found.negated)

        text = "module shapes\nexport fn probe(x: usize, y: usize) -> bool { while y >= x + 3 { return true } return false }\n"
        with pass_verify.verification("native"):
            self.assertIn("uni_sum_at_most_usize(", emitted(text))
            for forged in (strict, negated):
                with self.subTest(forged=forged.__name__), patch.object(checked_forms, "compared_sum", forged):
                    with self.assertRaisesRegex(IRInvariantError, "integer arithmetic validation"):
                        emitted(text)


if __name__ == "__main__":
    unittest.main()
