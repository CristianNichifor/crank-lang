"""fail X, catch followed by a leaving statement, and range loops lower to forms every backend already had."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path


def emitted(source):
    """The C source and the Direct Wasm module of a program without trap reports."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.crk"
        path.write_text(source)
        _, checker, diagnostics, _ = compile_path(path)
        assert not diagnostics, diagnostics
        # Names the compiler makes hold the source offset of their catch.
        c = re.sub(r"(_(?:catch|caught))_\d+", r"\1", CBackend(lower(checker)).generate()[0])
        return c, DirectWasmBackend(checker).generate()[0]


def faults(source):
    """The errors of a program that does not compile."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.crk"
        path.write_text(source)
        try: return compile_path(path)[2]
        except Fault as fault: return [fault.diagnostic]  # it does not parse


LEAVING = """error Fault { Bad, Worse }
fn read(n: i32) -> Fault!i32 {
    if n < 0 { FAIL_BAD }
    return n * 2
}
fn named(n: i32) -> Fault!i32 {
    let value = read(n) catch |e| FAIL_E
    return value + 1
}
export extern "C" fn total(n: i32) -> i32 {
    mut sum = 0
    mut i = -3
    rows: while i < n {
        i += 1
        let value = read(i) catch |_e| CONTINUE
        sum += named(i) catch |_e| BREAK
        sum += value + (read(i) catch |_e| RETURN)
    }
    return sum
}
fn main() {}
"""
NEW = {"FAIL_BAD": "fail Fault.Bad", "FAIL_E": "fail e", "CONTINUE": "continue rows", "BREAK": "break", "RETURN": "return -1"}
OLD = {"FAIL_BAD": "fail Fault.Bad", "FAIL_E": "{ fail e }", "CONTINUE": "{ continue rows }",
       "BREAK": "{ break }", "RETURN": "{ return -1 }"}


def spelled(source, words):
    for word, text in words.items(): source = source.replace(word, text)
    return source


class LeavingTests(unittest.TestCase):
    def test_both_spellings_emit_the_same_code(self):
        source = LEAVING.replace("sum += value + (read(i) catch |_e| RETURN)",
                                 "let again = read(i) catch |_e| RETURN\n        sum += value + again")
        self.assertEqual(emitted(spelled(source, NEW)), emitted(spelled(source, OLD)))

    def test_a_block_without_a_binding_is_the_same_code(self):
        source = LEAVING.replace("sum += value + (read(i) catch |_e| RETURN)", "sum += read(i) catch |_e| RETURN\n        sum += value")
        source = source.replace("|_e| ", "")
        self.assertIn("catch { continue rows }", spelled(source, OLD))
        self.assertEqual(emitted(spelled(source, NEW)), emitted(spelled(source, OLD)))

    def test_no_binding_costs_nothing(self):
        # catch fail X reads no error value, so it is never larger than catch |_e| fail X.
        source = LEAVING.replace("sum += value + (read(i) catch |_e| RETURN)", "sum += value")
        bound, unbound = spelled(source, NEW), spelled(source.replace("|_e| ", ""), NEW)
        self.assertLessEqual(len(emitted(unbound)[1]), len(emitted(bound)[1]))


COUNTED = """fn plain(values: []i32) -> i32 {
    mut sum = 0
    FOR i 0 values.len
        sum += values[i]
    END
    return sum
}
fn fill(out: mut []u8, count: usize) {
    FOR i 0 count
        out[i] = (i & 255) as u8
    END
}
fn tail(values: []i32, start: usize) -> i32 {
    mut sum = 0
    FOR i start values.len
        FOR j 0 4
            if j == i { break }
            sum += values[i]
        END
        if sum > 100 { return sum }
    END
    return sum
}
fn scalar(count: i32) -> i32 {
    mut sum = 0
    FOR i 0 count
        sum += i & 7
    END
    return sum
}
export extern "C" fn total(n: i32) -> i32 {
    let values = [3]i32 { n, 2, 3 }
    mut out = [4]u8 { 0, 0, 0, 0 }
    fill(mut out[0..4], 4)
    return plain(view(values)) + tail(view(values), 1) + scalar(n) + out[3] as i32
}
fn main() {}
"""
SKIPPING = """fn odd(values: []i32) -> i32 {
    mut sum = 0
    FOR i 0 values.len
        if (values[i] & 1) == 0 { SKIP }
        sum += values[i]
    END
    return sum
}
fn scalar(count: i32) -> i32 {
    mut sum = 0
    FOR i 0 count
        if (i & 3) != 0 { SKIP }
        sum += i
    END
    return sum
}
export extern "C" fn bench(rounds: i64) -> i32 {
    let values = [8]i32 { 1, 2, 3, 4, 5, 6, 7, 9 }
    mut round: i64 = 0
    mut sum = 0
    while round < rounds {
        sum = (sum + odd(view(values)) + scalar(20)) & 65535
        round += 1
    }
    return sum
}
fn main() {}
"""


def counted(source, ranges):
    """source with its FOR ... END loops as range loops, or as the while loops they stand for."""
    lines, open_loops = [], []
    for line in source.split("\n"):
        words, pad = line.split(), line[:len(line) - len(line.lstrip())]
        if words[:1] == ["FOR"]:
            _, index, start, end = words
            open_loops.append(index)
            typed = ": usize" if start == "0" and end != "count" or "fill" in lines[-1] else ""
            lines.append(f"{pad}for {index} in {start}..{end} {{" if ranges
                         else f"{pad}mut {index}{typed} = {start} while {index} < {end} {{")
        elif words == ["END"]:
            index = open_loops.pop()
            lines.append(f"{pad}}}" if ranges else f"{pad}{index} += 1 }}")
        else: lines.append(line.replace("SKIP", "continue" if ranges else f"{open_loops[-1]} += 1 continue" if open_loops else ""))
    return "\n".join(lines)


class RangeLoopTests(unittest.TestCase):
    def test_both_spellings_emit_the_same_code(self):
        # Only the names of C temporaries may differ, not their order or use.
        c, wasm = emitted(counted(COUNTED, True))
        old_c, old_wasm = emitted(counted(COUNTED, False))
        self.assertEqual(wasm, old_wasm)
        braces = re.compile(r"[{}\s]")
        self.assertEqual(braces.sub("", c), braces.sub("", old_c))

    def test_a_continue_costs_no_instruction(self):
        import json
        root = Path(__file__).resolve().parents[1]
        totals = {}
        with tempfile.TemporaryDirectory() as folder:
            for ranges in (False, True):
                path = Path(folder) / "main.crk"
                path.write_text(counted(SKIPPING, ranges))
                for engine in ("clang", "direct"):
                    run = subprocess.run([sys.executable, str(root / "tools/profiling/wasm_instruction_profile.py"), str(path), "--function", "bench",
                                          "--rounds", "2", "4", "--engine", engine, "--json"], capture_output=True, text=True,
                                         timeout=120)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    totals[engine, ranges] = json.loads(run.stdout)[engine]["totals"]["total"]
        for engine in ("clang", "direct"):
            self.assertLessEqual(totals[engine, True], totals[engine, False], engine)

    def test_the_index_proves_reads_after_a_continue(self):
        source = """fn f(values: []i32) -> i32 {
    mut sum = 0
    rows: for i in 1..values.len {
        if i == 3 { continue }
        for j in 0..i { if values[j] == 9 { continue rows } }
        sum += values[i] + values[i - 1]
    }
    return sum
}
fn g(values: []i32) -> i32 {
    mut sum = 0
    for i in 0..values.len {
        if i == 3 { continue }
        sum += values[i + 1]
    }
    return sum
}
export extern "C" fn total(n: i32) -> i32 { let values = [3]i32 { n, 2, 3 } return f(view(values)) + g(view(values)) }
fn main() {}
"""
        c = emitted(source)[0]
        checks = [line for line in c.split("\n") if "uni_index(" in line and "static" not in line]
        # values[j] is read under j < i < values.len; only values[i + 1] may end outside.
        self.assertEqual(len(checks), 1, checks)
        self.assertIn("uni_checked_usize_add", c[:c.index(checks[0])].rsplit("\n", 3)[-2], checks)

    def test_a_statement_after_a_jump_is_named_as_its_label(self):
        for jump in ("continue", "break"):
            for rest in ("n += v", "print(v)", "n = v"):
                with self.subTest(jump=jump, rest=rest):
                    source = f"error Error {{ Failed }}\nfn f() -> Error!i32 {{ return 1 }}\nfn main() {{\nmut n = 0\nrows: for i in 0..3 {{ let v = f() catch {jump}SEP {rest} }}\n}}\n"
                    first = faults(source.replace("SEP", ""))[0]
                    name = re.match(r"\w+", rest)[0]
                    self.assertEqual((first.code, first.message), ("E109", f"{jump} {name} names no enclosing loop"))
                    self.assertIn("on a new line", first.hint)
                    for separated in (";", "\n", " rows"): self.assertEqual(faults(source.replace("SEP", separated)), [])

    def test_the_hint_names_the_type_two_literals_count_in(self):
        cases = [("for i in -3..3 { print(i) }", "Write -3 as i32 to count in i32."),
                 ("for i in 0..-3 { print(i) }", "Write -3 as i32 to count in i32."),
                 ("for i in -3..5000000000 { print(i) }", "Write -3 as i64 to count in i64."),
                 ("for i in 2..5 { let n: i64 = i\nprint(n) }", "Write 2 as i64 in the range of i to count in i64."),
                 ("for i in -0..5 { let n: i32 = i\nprint(n) }", "Write 0 as i32 in the range of i to count in i32."),
                 ("for i in 2..size { let n: i32 = i\nprint(n) }", "Use an explicit 'as' conversion if appropriate.")]
        for loop, hint in cases:
            with self.subTest(loop=loop):
                first = faults(f"fn main() {{\nlet size: usize = 4\n{loop}\n}}\n")[0]
                self.assertEqual(first.code, "E103")
                self.assertTrue(first.hint.endswith(hint), first.hint)

    def test_try_and_catch_on_one_call_name_the_try(self):
        head = "error Error { Bad }\nfn f() -> Error!void { fail Error.Bad }\nfn g() -> Error!u32 { fail Error.Bad }\n"
        told = ("E151", "try hands on the error of this call, so catch has none to handle",
                "Write f(...) catch ... without try, or try f(...) without catch.")
        for body in ("try f() catch |why| { print(1) }", "try f() catch { return }", "try f() catch print(2)", "print(try g() catch 5)",
                     "let x = try g() catch |why| { fail why }\nprint(x)", "let x = try g() catch return\nprint(x)",
                     "let x: u32 = (try g()) catch 5\nprint(x)", "mut x: u32 = 1\nx = try g() catch { return }\nprint(x)"):
            with self.subTest(body):
                found = faults(f"{head}fn main() -> Error!void {{\n{body}\n}}\n")
                self.assertEqual([(d.code, d.message, d.hint) for d in found], [told])
                self.assertEqual(faults(f"{head}fn main() -> Error!void {{\n{body.replace('try ', '')}\n}}\n"), [])
                # A function that cannot fail keeps its own message.
                self.assertEqual(faults(f"{head}fn main() {{\ntry f() catch {{ return }}\n}}\n")[0].message, "try requires an error-returning function")


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "Clang and Node required")
class LevelReportTests(unittest.TestCase):
    """The example program of the syntax proposal, as printed there, beside its older spelling."""

    def test_both_versions_print_the_same_report(self):
        root = Path(__file__).resolve().parents[1]
        lines = b"INFO 12\nWARN 250\nINFO 30\nBAD 1\nERROR\nERROR x1\nERROR 7\nINFO 99999999999\nWARN 50\nWARN 1"
        expected = ("skipped: unknown level\nskipped: duration is missing\nskipped: bad character\nskipped: value out of range\n"
                    "INFO 2 mean 21\nWARN 2 mean 150\nERROR 1 mean 7\n")
        for backend in ("interpreter", "native", "wasm", "direct-wasm"):
            for program in ("tests/pass/level-report.crk", "tests/fixtures/level-report-long.crk"):
                with self.subTest(backend=backend, program=program):
                    run = subprocess.run([sys.executable, root / "crank", "run", "--backend", backend, root / program],
                                         input=lines, capture_output=True, timeout=120)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(run.stdout.decode().split("[")[0], expected)


if __name__ == "__main__":
    unittest.main()
