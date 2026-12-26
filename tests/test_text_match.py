"""match with strings as arms: what is refused, one body for each arm, the same result everywhere."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path: sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.backends.c.native_build import host_target  # noqa: E402
from crank_lang.frontend.frontend import compile_source  # noqa: E402
from crank_lang.tooling.source_formatter import format_source  # noqa: E402

FIXTURE = ROOT / "tests/pass/match-text.crk"
MAIN = "\nfn main() {}\n"
# Words of one length and arms that go on, so the search with numbered arms; arms that leave; a chain.
SHAPES = '''fn numbered(t: str) -> i32 {
    mut n: i32 = 0
    match t {
        "aaa", "bb" { n = 98711 }
        "abb" { n = 98722 }
        "acc" { n = 98733 }
        _ { n = 98744 }
    }
    return n
}
fn leaving(t: []u8) -> i32 {
    match t {
        "aaa" { return 98755 }
        "abb" { return 98766 }
        "x" { return 98777 }
        _ { return 98788 }
    }
}
fn chain(t: str) -> i32 {
    mut n: i32 = 0
    match t {
        "a", "bb" { n = 98799 }
        _ {}
    }
    return n
}
'''
CALLS = 'fn main() { print(numbered("acc"), leaving(view("abb")), chain("bb"), chain("")) }\n'


def crank(*args, **options):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, args)], capture_output=True, text=True, encoding="utf-8",
                          timeout=300, cwd=ROOT, **options)


def refusal(source):
    return compile_source(source + MAIN)[3][0]


class TextMatchTests(unittest.TestCase):
    def test_every_reject_fixture_has_its_code(self):
        fixtures = sorted((ROOT / "tests/reject").glob("match-text-*.crk"))
        self.assertGreater(len(fixtures), 15)
        for path in fixtures:
            with self.subTest(path.name):
                source = path.read_text(encoding="utf-8")
                wanted = source.split("\n", 1)[0].removeprefix("// expect: ")
                done = crank("check", path)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(f"error[{wanted}]", (done.stdout + done.stderr).split("\n")[0])

    def test_a_repeated_text_names_the_first_one(self):
        found = refusal('fn f(t: str) {\n    match t {\n        "a" {}\n        "b", "\\x61" {}\n        _ {}\n    }\n}')
        self.assertEqual((found.code, found.token.line, found.token.col), ("E701", 4, 14))
        self.assertIn('"\\x61" already has an arm', found.message)
        self.assertIn('"a" on line 3', found.hint)

    def test_an_owner_of_text_names_the_call(self):
        for parameter, value, call in (
                ("b: ref Buffer(u8)", "b", "match view(b) {"), ("b: Buffer(u8)", "move b", "match view(b) {"),
                ("b: [2]u8", "b", "match view(b) {"), ("b: ref R", "b.name", "match view(b.name) {"),
                ("b: ref words.Text", "b", "match words.as_bytes(b) {"), ("b: words.Text", "b", "match words.as_bytes(b) {")):
            with self.subTest(parameter=parameter), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "main.crk"
                path.write_text(f'import "core:text" as words\ntype R {{ name: Buffer(u8) }}\n'
                                f'fn f({parameter}) {{ match {value} {{ "a" {{}} _ {{}} }} }}{MAIN}', encoding="utf-8")
                done = crank("check", path)
                self.assertIn("error[E704]", done.stdout + done.stderr)
                self.assertIn(call, done.stdout + done.stderr)

    def test_each_body_is_emitted_once(self):
        from crank_lang.backends.c.backend import CBackend
        from tools.checks.conformance import checked
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(SHAPES + CALLS, encoding="utf-8")
            code = CBackend(checked(path)).generate()[0]
        for number in range(11, 100, 11): self.assertEqual(len(re.findall(rf"\b987{number}(?!\d)", code)), 1, number)

    def test_a_check_of_the_same_body_twice_changes_nothing(self):
        # The body of a closure without types is checked again once they are known.
        source = ('fn twice(f: ref fn(i32) -> i32) -> i32 { return f(1) + f(2) }\n'
                  'fn main() {\n    let name = "bb"\n    print(twice(fn [copy name](n) {\n'
                  '        match name {\n            "aaa", "bb" { return n }\n            "abb" { return 5 }\n            "acc" { return 6 }\n'
                  '            _ { return 0 }\n        }\n    }))\n}\n')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(source, encoding="utf-8")
            done = crank("run", path)
            self.assertEqual((done.returncode, done.stdout.splitlines()[:1]), (0, ["3"]), done.stderr)

    def test_no_bounds_check_stays(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(SHAPES + CALLS, encoding="utf-8")
            done = crank("bounds", path)
            self.assertIn("0 bounds checks kept", done.stdout, done.stderr)

    def test_the_formatter_spaces_text_arms(self):
        fixture = FIXTURE.read_text(encoding="utf-8")
        self.assertEqual(format_source(fixture), fixture)
        self.assertEqual(format_source('fn f(x: str) {\n    match x {\n        "a","b"{ }\n        _ { }\n    }\n}\n'),
                         'fn f(x: str) {\n    match x {\n        "a", "b" { }\n        _ { }\n    }\n}\n')

    def test_coverage_counts_arms_as_for_numbers(self):
        import json
        def program(ty, value, words, given):
            arms = "".join(f"        {', '.join(held)} {{ {body} }}\n" for held, body in zip(words, ("return 1", "return 2", "n = 3")))
            return (f"fn f(x: {ty}) -> i32 {{\n    mut n: i32 = 0\n    match x {{\n{arms}        _ {{ n = 4 }}\n    }}\n    return n\n}}\n"
                    f'test "f" {{\n    assert_equal(f({given[0]}), 1)\n    assert_equal(f({given[1]}), 4)\n}}\n')
        reports = []
        for source in (program("i32", "x", (("1", "2", "3"), ("4",), ("5",)), ("2", "9")),
                       program("str", "x", (('"a"', '"bb"', '"ccc"'), ('"ddd"',), ('"eee"',)), ('"bb"', '"x"')),
                       program("str", "x", (('"a"', '"bb"', '"ccc"'), ('"dddd"',), ('"eeeee"',)), ('"bb"', '"x"'))):
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder).resolve() / "main.crk"
                path.write_text(source, encoding="utf-8")
                done = crank("test", path, "--coverage", "--json")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                report = json.loads(done.stdout)["coverage"]
                reports.append(json.loads(json.dumps(report).replace(json.dumps(str(path))[1:-1], "main.crk")))
        self.assertEqual(reports[1], reports[0])
        self.assertEqual(reports[2], reports[0])

    def test_imported_modules_with_the_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / "words.crk").write_text(
                'pub fn plain(t: []u8) -> i32 {\n    match t { "aaa", "x" { return 1 } "abb" { return 2 } "acc" { return 3 } _ { return 0 } }\n}\n'
                'pub fn pick(comptime T: Type, t: str, a: T, b: T) -> T {\n    match t { "a" { return a } _ { return b } }\n}\n', encoding="utf-8")
            main = folder / "main.crk"
            main.write_text('import words.{plain, pick}\nfn main() { print(plain(view("abb")), pick(i32, "a", 7, 8), pick(str, "b", "c", "d")) }\n',
                            encoding="utf-8")
            for _ in range(2):
                done = crank("check", main, "--cache", "on")
                self.assertEqual(done.returncode, 0, done.stderr)
            done = crank("run", main)
            self.assertEqual(done.stdout.splitlines()[0], "2 7 d", done.stderr)
            # An error that an edit adds is found with a warm cache too.
            words = folder / "words.crk"
            words.write_text(words.read_text(encoding="utf-8").replace('"acc"', '"abb"'), encoding="utf-8")
            done = crank("check", main, "--cache", "on")
            self.assertIn("error[E701]", done.stdout + done.stderr)

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_every_backend_prints_the_same(self):
        from tools.checks.number_programs import run_all
        with tempfile.TemporaryDirectory() as folder:
            interpreter = crank("run", FIXTURE)
            self.assertEqual(interpreter.returncode, 0, interpreter.stderr)
            self.assertEqual(interpreter.stdout.splitlines()[5:9], ["Word.Other", "Word.Other", "true true 2", "10"])
            backends = ("release", "clang-wasm", "direct-wasm") + (("native",) if sys.platform == "linux" else ())
            results = run_all(FIXTURE.read_text(encoding="utf-8"), 1, folder, backends)
            for name, found in results.items():
                with self.subTest(name): self.assertEqual(found, results["interpreter"])

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_the_words_of_the_formatter_cost_less_than_grouped_by_hand(self):
        from tools.profiling import wasm_instruction_profile as profile
        words = re.findall(r'^ +"(\w+)" \{ return Word', (ROOT / "applications/formatter/syntax/words.crk").read_text(encoding="utf-8"), re.M)
        self.assertEqual(len(words), 60)
        lengths = sorted({len(word) for word in words})
        by_hand = "    match t.len {\n" + "".join(
            f"        {length} {{\n" + "".join(f'            if t == "{word}" {{ return {number} }}\n' for number, word in enumerate(words, 1)
                                               if len(word) == length) + "        }\n" for length in lengths) + "        _ {}\n    }\n    return 0\n"
        by_text = "    match t {\n" + "".join(f'        "{word}" {{ return {number} }}\n' for number, word in enumerate(words, 1)) + "        _ { return 0 }\n    }\n"
        looked = [*words, "names", "x", "index", "other", "", "a_longer_name"]
        ends = [sum(map(len, looked[:count])) for count in range(len(looked) + 1)]
        for backend in ("direct", "clang"):
            counts, printed = [], set()
            for body in (by_hand, by_text):
                with self.subTest(backend), tempfile.TemporaryDirectory() as folder:
                    path = Path(folder) / "main.crk"
                    path.write_text(f'const TEXT: str = "{"".join(looked)}"\n'
                                    f"const AT: [{len(ends)}]u32 = [{len(ends)}]u32 {{ {', '.join(map(str, ends))} }}\n"
                                    f"fn find(t: []u8) -> i32 {{\n{body}}}\n"
                                    "fn main() {\n    let text = view(TEXT)\n    mut sum: i32 = 0\n"
                                    f"    for turn in 0..200 {{ for i in 0..{len(looked)} {{ sum += find(text[AT[i] as usize..AT[i + 1] as usize]) }} }}\n"
                                    "    print(sum)\n}\n", encoding="utf-8")
                    done = crank("build", path, "--target", "wasm", "--wasm-backend", backend, "-o", Path(folder) / "out")
                    self.assertEqual(done.returncode, 0, done.stderr)
                    ran = profile.run_main((Path(folder) / "out/module.wasm").read_bytes())
                    counts.append(profile.totals(profile.whole_run(ran))["total"])
                    printed.add(ran["stdout"])
            self.assertEqual(printed, {b"366000\n"})
            self.assertLess(counts[1], counts[0], backend)

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_a_build_without_traps(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(SHAPES + CALLS, encoding="utf-8")
            done = crank("build", path, "--target", "native", "--release", "--no-trap", "-o", Path(folder) / "out")
            self.assertEqual(done.returncode, 0, done.stderr)
            ran = subprocess.run([str(Path(folder) / "out" / host_target().program_name)], capture_output=True, text=True, timeout=60)
            self.assertEqual(ran.stdout.split(), ["98733", "98766", "98799", "0"])


if __name__ == "__main__":
    unittest.main()
