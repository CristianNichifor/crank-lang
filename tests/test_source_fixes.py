"""crank fix RULE: each rewrite keeps the emitted C and Direct Wasm, or the place stays as it was."""
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from crank_lang.tooling import source_fixes  # noqa: E402
from crank_lang.tooling.fix_rules import Refusal  # noqa: E402
from crank_lang.tooling.fix_rules import Place  # noqa: E402
from crank_lang.tooling.source_formatter import format_source  # noqa: E402


class FixCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def run_rule(self, rule, text, name="program.crk"):
        path = self.root / name
        path.write_text(text)
        return source_fixes.FileFix(path, source_fixes.chosen_rules(rule)).run()

    def rewrites(self, rule, before, after):
        result = self.run_rule(rule, before)
        self.assertEqual(result.text, after)
        self.assertEqual(result.refused, [])
        again = self.run_rule(rule, after)
        self.assertEqual((again.text, again.done), (after, []))

    def keeps(self, rule, text, reason):
        result = self.run_rule(rule, text)
        self.assertEqual(result.text, text)
        self.assertEqual(result.done, [])
        self.assertEqual(len(result.refused), 1, result.refused)
        self.assertIn(reason, result.refused[0].refused)

    def crank(self, *arguments):
        return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], capture_output=True, text=True)


class StatementRules(FixCase):
    def test_catch_exit(self):
        self.rewrites("catch-exit", """error Error { Odd = "odd" }
fn half(n: i32) -> Error!i32 {
    if n % 2 == 1 { fail Error.Odd }
    return n / 2
}

fn quarter(n: i32) -> i32 {
    let first = half(n) catch |_e| {
        return 0
    }
    let second = half(first) catch |_e| { return -1 }
    return second
}
""", """error Error { Odd = "odd" }
fn half(n: i32) -> Error!i32 {
    if n % 2 == 1 { fail Error.Odd }
    return n / 2
}

fn quarter(n: i32) -> i32 {
    let first = half(n) catch return 0
    let second = half(first) catch return -1
    return second
}
""")

    def test_catch_exit_leaves_handlers_that_do_more(self):
        text = """error Error { Odd = "odd" }
fn half(n: i32) -> Error!i32 {
    if n % 2 == 1 { fail Error.Odd }
    return n / 2
}

fn show(n: i32) {
    let a = half(n) catch |e| { print(e); return }
    let b = half(n) catch |e| {
        // Nothing to do.
        return
    }
    print(a + b)
}
"""
        self.keeps("catch-exit", text, "a comment would be lost")

    def test_field_shorthand(self):
        self.rewrites("field-shorthand", """type Point {
    x: i32
    y: i32
}

fn point(x: i32, y: i32) -> Point { return Point { x: x, y: y } }

fn turned(x: i32, y: i32) -> Point { return Point { x: y, y: x } }
""", """type Point {
    x: i32
    y: i32
}

fn point(x: i32, y: i32) -> Point { return Point { x, y } }

fn turned(x: i32, y: i32) -> Point { return Point { x: y, y: x } }
""")

    def test_grouped_field_shorthand(self):
        before = "type Row { x: i32 }\n\nfn row(x: i32) -> Row { return Row { x: ((x)) } }\n"
        self.rewrites("field-shorthand", before, before.replace("x: ((x))", "x"))

    def test_final_return(self):
        self.rewrites("final-return", """error Error { Negative = "negative" }
fn check(n: i32) -> Error!void {
    if n < 0 { fail Error.Negative }
    if n == 0 { return }
    print(n)

    return
}

fn noted() -> Error!void {
    print(1)
    return // done
}

fn empty() -> Error!void { return }

fn plain() { return }
""", """error Error { Negative = "negative" }
fn check(n: i32) -> Error!void {
    if n < 0 { fail Error.Negative }
    if n == 0 { return }
    print(n)
}

fn noted() -> Error!void {
    print(1)
    // done
}

fn empty() -> Error!void { }

fn plain() { return }
""")


class CommandTests(FixCase):
    BEFORE = """error Error { Negative = "negative" }
enum Level {
    Info
}

fn check(n: i32) -> Error!void {
    if n < 0 { fail Error.Negative }
    print(Level.Info)
    return
}

fn show(n: i32) {
    check(n) catch |_e| { return }
}

test "check" { check(1) catch assert(false) }
"""
    AFTER = """error Error { Negative = "negative" }
enum Level {
    Info
}

fn check(n: i32) -> Error!void {
    if n < 0 { fail Error.Negative }
    print(Level.Info)
}

fn show(n: i32) {
    check(n) catch return
}

test "check" { check(1) catch assert(false) }
"""

    def test_syntax_runs_the_rules_in_order(self):
        self.rewrites("syntax", self.BEFORE, self.AFTER)
        self.assertEqual(format_source(self.AFTER), self.AFTER)

    def test_check_and_diff_write_nothing(self):
        path = self.root / "program.crk"
        path.write_text(self.BEFORE)
        found = self.crank("fix", "syntax", self.root, "--check")
        self.assertEqual(found.returncode, 1, found.stderr)
        self.assertEqual(found.stdout.splitlines()[:2], [f"{path}:9: final-return", f"{path}:13: catch-exit"])
        shown = self.crank("fix", "catch-exit", path, "--diff")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn('+    check(n) catch return\n', shown.stdout)
        self.assertEqual(path.read_text(), self.BEFORE)
        written = self.crank("fix", "syntax", path)
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertEqual(path.read_text(), self.AFTER)
        self.assertEqual(self.crank("fix", "syntax", path, "--check").returncode, 0)

    def test_every_backend_runs_the_result(self):
        path = self.root / "program.crk"
        path.write_text(self.AFTER)
        tested = self.crank("test", "--backend", "all", path)
        self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)
        for backend in ("native", "wasm", "direct-wasm"): self.assertIn(backend, tested.stdout)

    def test_a_file_that_does_not_compile_is_left_alone(self):
        text = "error Error { Failed }\nfn main() {\n    missing()\n}\n\nfn f() -> Error!void {\n    return\n}\n"
        path = self.root / "broken.crk"
        path.write_text(text)
        found = self.crank("fix", "syntax", path)
        self.assertEqual(found.returncode, 2)
        self.assertIn("does not compile", found.stdout)
        self.assertEqual(path.read_text(), text)
        with self.assertRaises(Refusal): self.run_rule("repeat", "fn main( {\n")

    def test_list_and_an_unknown_rule(self):
        listed = self.crank("fix", "--list").stdout
        for rule in ("permissions", "syntax", *source_fixes.RULES): self.assertIn(f"{rule} ", listed)
        self.assertEqual(self.crank("fix", "unknown", self.root).returncode, 1)


class ProofTests(FixCase):
    def test_a_place_that_changes_the_code_is_found_and_kept(self):
        def swapped(parser):
            """For this test: also turns 1 + into 2 +"""
            for t in parser.tokens:
                if t.text == "1": yield Place("swap", t.line, [(t.start, t.end, "2")])
                if t.text == "+": yield Place("swap", t.line, [(t.start, t.end, " +")])
        source_fixes.RULES["swap"] = swapped
        self.addCleanup(source_fixes.RULES.pop, "swap")
        text = "fn main() {\n    let a = 3 + 4\n    print(a + 1)\n    print(a + 5)\n}\n"
        result = self.run_rule("swap", text)
        self.assertEqual(result.text, text)
        self.assertEqual([(p.line, p.refused) for p in result.refused], [(3, "the emitted C would change")])
        self.assertEqual(len(result.done), 3)
        self.assertTrue(result.differed)

    def test_a_function_without_code_needs_an_equal_tree(self):
        self.rewrites("field-shorthand", """type Pair(comptime T: Type) {
    left: T
    right: T
}

fn twice(comptime T: Type, left: T) -> Pair(T) { return Pair(T) { left: left, right: left } }
""", """type Pair(comptime T: Type) {
    left: T
    right: T
}

fn twice(comptime T: Type, left: T) -> Pair(T) { return Pair(T) { left, right: left } }
""")

    def test_direct_wasm_of_a_function_that_nothing_calls_is_compared(self):
        path = self.root / "library.crk"
        path.write_text("fn one() -> i32 { return 1 }\n")
        one = source_fixes.compile_text(path, path.read_text())
        two = source_fixes.compile_text(path, path.read_text().replace("1", "2"))
        self.assertNotEqual(one.direct, two.direct)

    def test_a_function_left_out_of_the_program_is_compared(self):
        # io.Error loads functions that use an arena, and nothing else here does.
        path = self.root / "program.crk"
        path.write_text('import "core:io"\nerror Error { include io.Error }\nfn one() -> i32 { return 1 }\nfn main() {}\n')
        one = source_fixes.compile_text(path, path.read_text())
        two = source_fixes.compile_text(path, path.read_text().replace("1", "2"))
        self.assertNotEqual(one.c, two.c)
        self.assertNotEqual(one.direct, two.direct)

    def test_a_module_that_cannot_be_a_root_file(self):
        result = source_fixes.FileFix(ROOT / "core/io.crk", ["final-return"]).run()
        self.assertEqual(result.refused, [])


class ValueAndLoopRules(FixCase):
    def test_grouped_byte_string_with_trailing_comma(self):
        before = 'fn main() {\n    let name: []u8 = view(("WARN"),)\n    print(name.len)\n}\n'
        self.rewrites("byte-strings", before, before.replace('view(("WARN"),)', '"WARN"'))

    def test_byte_strings(self):
        self.rewrites("byte-strings", """fn known(level: []u8) -> bool { return level == view("INFO") or level == view("WARN") }

fn main() {
    let name: []u8 = view("WARN")
    print(known(name), known(view("x")), view("text").len)
}
""", """fn known(level: []u8) -> bool { return level == "INFO" or level == "WARN" }

fn main() {
    let name: []u8 = "WARN"
    print(known(name), known("x"), view("text").len)
}
""")

    def test_repeat(self):
        self.rewrites("repeat", """fn main() {
    let zeros = [4]u8 {
        0, 0,
        0, 0,
    }
    let low = [3]i32 {-1, -1, -1}
    let two = [2]i32 {0, 0}
    let mixed = [3]i32 {0, 0, 1}
    print(zeros, low, two, mixed)
}
""", """fn main() {
    let zeros = [4]u8 { repeat 0 }
    let low = [3]i32 { repeat -1 }
    let two = [2]i32 {0, 0}
    let mixed = [3]i32 {0, 0, 1}
    print(zeros, low, two, mixed)
}
""")

    def test_range_loops(self):
        self.rewrites("range-loops", """fn total(values: []i32, from: usize) -> i32 {
    mut sum = 0
    // Every value.
    mut i: usize = from
    while i < values.len {
        sum += values[i] // one
        i += 1
    }
    mut row: usize = 0
    rows: while row < 3 {
        mut column: usize = 0
        while column < 2 {
            if sum > 100 { break rows }
            sum += 1
            column += 1
        }
        row += 1
    }
    return sum
}

fn main() { print(total([3]i32 {1, 2, 3}, 1)) }
""", """fn total(values: []i32, from: usize) -> i32 {
    mut sum = 0
    // Every value.
    for i in from..values.len {
        sum += values[i] // one
    }
    rows: for row in 0..3 {
        for column in 0..2 {
            if sum > 100 { break rows }
            sum += 1
        }
    }
    return sum
}

fn main() { print(total([3]i32 {1, 2, 3}, 1)) }
""")

    def loop(self, body, after="", start="mut i: usize = 0", end="n"):
        return f"fn run(size: usize) {{\n    mut n = size\n    {start}\n    while i < {end} {{\n        {body}\n        i += 1\n    }}\n{after}    print(n)\n}}\n\nfn main() {{ run(3) }}\n"

    def test_loops_that_are_not_ranges(self):
        for text, reason in (
                (self.loop("print(i)", after="    print(i)\n"), "i is used after the loop"),
                (self.loop("if i == 1 { i += 1 }"), "i changes in the body"),
                (self.loop("n -= 1"), "the end changes in the body"),
                (self.loop("if i == 1 { i += 1; continue }"), "continue skips the step"),
                (self.loop("print(i)", start="mut i: i32 = 0", end="3"), "two literals count in usize"),
                (self.loop("print(i)", start="mut i: usize = // first\n        0"), "a comment would be lost")):
            with self.subTest(reason): self.keeps("range-loops", text, reason)
        # The end is read every round today and once by a range.
        self.keeps("range-loops", self.loop("print(i)", end="n / 2"), "the emitted C would change")
        self.keeps("range-loops", """fn count(comptime T: Type, items: []T) {
    mut i: usize = 0
    while i < items.len {
        print(i)
        i += 1
    }
}
""", "nothing here instantiates this function")

    def test_a_loop_without_code_does_not_hold_back_its_neighbours(self):
        text = """error Error { Empty = "empty" }
fn count(comptime T: Type, items: []T) -> Error!void {
    if items.len == 0 { fail Error.Empty }
    mut i: usize = 0
    while i < items.len {
        print(i)
        i += 1
    }
}
"""
        result = self.run_rule("syntax", text)
        self.assertEqual(result.text, text)
        self.assertEqual([p.rule for p in result.refused], ["range-loops"])

    def test_functions_are_searched_in_the_same_compilations(self):
        both = """fn f{0}(n: usize) {{
    mut i: usize = 0
    while i < n / 2 {{
        print(i)
        i += 1
    }}
    mut j: usize = 0
    while j < n {{
        print(j)
        j += 1
    }}
}}

"""
        half = """fn f{0}(n: usize) {{
    mut i: usize = 0
    while i < n / 2 {{
        print(i)
        i += 1
    }}
    for j in 0..n {{
        print(j)
    }}
}}

"""
        main = "fn main() {\n    f0(3)\n}\n"
        compiled = []
        with unittest.mock.patch.object(source_fixes, "compile_text", side_effect=lambda *a, real=source_fixes.compile_text, **o: compiled.append(1) or real(*a, **o)):
            result = self.run_rule("range-loops", "".join(both.format(i) for i in range(8)) + main)
        self.assertEqual(result.text, "".join(half.format(i) for i in range(8)) + main)
        self.assertEqual({p.refused for p in result.refused}, {"the emitted C would change"})
        self.assertLessEqual(len(compiled), 5)


class TypeArgumentRule(FixCase):
    def test_type_arguments(self):
        self.rewrites("type-arguments", """import "core:map"

fn pick(comptime T: Type, a: T, b: T) -> T {
    if 1 < 2 { return a }
    return b
}

fn none(comptime T: Type, n: i32) -> i32 { return n }

fn main() {
    let wide: i64 = 7
    print(pick(i64, wide, wide), pick(i64, 1, 2), none(i32, 3))
}
""", """import "core:map"

fn pick(comptime T: Type, a: T, b: T) -> T {
    if 1 < 2 { return a }
    return b
}

fn none(comptime T: Type, n: i32) -> i32 { return n }

fn main() {
    let wide: i64 = 7
    print(pick(wide, wide), pick(i64, 1, 2), none(i32, 3))
}
""")


class ClosureTypeRule(FixCase):
    HEAD = """fn run(comptime T: Type, f: ref fn(T, T) -> T, value: T) -> T { return f(value, value) }

fn call(f: ref fn()) { f() }

"""

    def test_closure_types(self):
        self.rewrites("closure-types", self.HEAD + """fn main() {
    let wide: i64 = 7
    print(run(fn [](a: i64, b: i64) -> i64 { return a * b }, wide))
    print(run(fn [copy wide](a: i64, b: i64) -> i64 {
        return run(fn [](c: i64, d: i64) -> i64 { return c + d }, a) + b + wide
    }, wide))
    call(fn []() { print(1) })
}
""", self.HEAD + """fn main() {
    let wide: i64 = 7
    print(run(fn (a, b) { return a * b }, wide))
    print(run(fn [copy wide](a, b) {
                return run(fn (c, d) { return c + d }, a) + b + wide
            }, wide))
    call(fn () { print(1) })
}
""")

    def test_types_that_only_the_literal_gives_stay(self):
        text = self.HEAD + "fn main() { print(run(fn [](a: i64, b: i64) -> i64 { return a * b }, 7)) }\n"
        result = self.run_rule("closure-types", text)
        self.assertEqual((result.text, result.done, result.refused), (text, [], []))

    def test_a_comment_stays(self):
        self.keeps("closure-types", self.HEAD + """fn main() {
    let wide: i64 = 7
    print(run(fn [](a: // left
            i64, b: i64) -> i64 { return a * b }, wide))
}
""", "a comment would be lost")


if __name__ == "__main__":
    unittest.main()
