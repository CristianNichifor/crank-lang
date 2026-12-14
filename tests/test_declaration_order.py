"""The order of the declarations in a file changes no verdict and no fact about a function."""
from itertools import permutations
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Fault  # noqa: E402
from crank_lang.tooling.module_api import _Declarations  # noqa: E402
from tools.checks.conformance import checked  # noqa: E402

# Both orders refuse it, but two rules are broken and the first one found is reported.
TWO_FAULTS = {"view-assign-slice-owning.crk": "E110"}

TEXT = ["type Text { data: Buffer(u8) }", "type Window { bytes: []u8 }"]
BYTES_OF = "fn bytes_of(path: ref Text) -> []u8 { return view(path.data) }"
MAIN = "fn main() -> i32 { return 0 }"
# Name -> (types, functions, the origins of each function that returns a view).
ACCEPTED = {
    "a view through a local": (TEXT, [
        "fn outer(path: ref Text) -> Window { return window(path) }",
        "fn window(path: ref Text) -> Window { let bytes = bytes_of(path) return Window { bytes } }",
        BYTES_OF], {"outer": [0], "window": [0], "bytes_of": [0]}),
    "a function that calls itself": (TEXT, [
        "fn pick(path: ref Text, n: i32) -> []u8 { if n > 0 { let rest = pick(path, n - 1) return rest } return bytes_of(path) }",
        "fn outer(path: ref Text) -> Window { let bytes = pick(path, 3) return Window { bytes } }",
        BYTES_OF], {"pick": [0], "outer": [0], "bytes_of": [0]}),
    "functions that call each other": (TEXT, [
        "fn even(path: ref Text, n: i32) -> []u8 { if n > 0 { let rest = odd(path, n - 1) return rest } return bytes_of(path) }",
        "fn odd(path: ref Text, n: i32) -> []u8 { if n > 0 { let rest = even(path, n - 1) return rest } let all = even(path, 0) return all }",
        "fn outer(path: ref Text) -> Window { let bytes = odd(path, 3) return Window { bytes } }",
        BYTES_OF], {"even": [0], "odd": [0], "outer": [0], "bytes_of": [0]}),
    "parameters that change places": ([], [
        "fn left(a: []u8, b: []u8, n: i32) -> []u8 { if n > 0 { let rest = right(b, a, n - 1) return rest } return a }",
        "fn right(a: []u8, b: []u8, n: i32) -> []u8 { let rest = left(a, b, n) return rest }",
        "fn outer(a: []u8, b: []u8) -> []u8 { let found = right(a, b, 3) return found }"],
        {"left": [0, 1], "right": [0, 1], "outer": [0, 1]}),
    "a descriptor pointed at the result in a block": ([], [
        "fn last(space: mut []u8, a: []u8, n: i32) -> []u8 { let part = next(mut space, a, n) if n > 0 { space = part } else { space = a } return space }",
        "fn next(space: mut []u8, a: []u8, n: i32) -> []u8 { if n == 0 { return a } let rest = last(mut space, a, n - 1) return rest }"],
        {"last": [1], "next": [1]}),
}
REFUSED = {
    "a local behind two calls": ([], [
        "fn outer() -> []u8 { let bytes = [2]u8 { 1, 2 } let found = middle(bytes[0..]) return found }",
        "fn middle(a: []u8) -> []u8 { let found = inner(a) return found }",
        "fn inner(a: []u8) -> []u8 { return a }"], "E171"),
    "a local in one of two that call each other": ([], [
        "fn even(a: []u8, n: i32) -> []u8 { if n > 0 { let rest = odd(a, n - 1) return rest } return a }",
        "fn odd(a: []u8, n: i32) -> []u8 { let bytes = [2]u8 { 1, 2 } let rest = even(bytes[0..], n) return rest }",
        "fn outer(a: []u8) -> []u8 { let found = even(a, 1) return found }"], "E171"),
    "a local passed for the second parameter": ([], [
        "fn left(a: []u8, b: []u8, n: i32) -> []u8 { if n > 0 { let rest = right(b, a, n - 1) return rest } return a }",
        "fn right(a: []u8, b: []u8, n: i32) -> []u8 { let rest = left(a, b, n) return rest }",
        "fn outer(a: []u8) -> []u8 { let bytes = [2]u8 { 1, 2 } let found = right(a, bytes[0..], 3) return found }"], "E171"),
    "a function that never returns": ([], [
        "fn outer(a: []u8) -> []u8 { let found = wait(a, 1) return found }",
        "fn wait(a: []u8, n: i32) -> []u8 { if n > 0 { let rest = again(a, n) return rest } while true { } }",
        "fn again(a: []u8, n: i32) -> []u8 { let rest = wait(a, n) return rest }"], "E171"),
}


def backwards(source):
    """The source with its declarations in the opposite order, or None when it has fewer than two or does not parse."""
    parser = _Declarations(source)
    try: parser.program()
    except Fault: return None
    heads, others = [], []
    for node, tokens in parser.spans:
        (heads if node.kind in {"module", "import"} else others).append(source[tokens[0].start:tokens[-1].end])
    return None if parser.diagnostics or len(others) < 2 else "\n".join(heads + others[::-1]) + "\n"


class DeclarationOrderTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def verdict(self, source):
        path = self.folder / "main.crk"
        path.write_text(source)
        try: functions = checked(path).functions
        except Fault as fault: return fault.diagnostic.code
        return {name: function.attrs["return_origins"] for name, function in functions.items() if "return_origins" in function.attrs}

    def test_every_order_of_the_functions_gives_one_verdict(self):
        for name, (types, functions, expected) in {**ACCEPTED, **REFUSED}.items():
            for order in permutations(functions):
                with self.subTest(name, order=[text[3:text.index("(")] for text in order]):
                    self.assertEqual(self.verdict("\n".join([*types, MAIN, *order])), expected)

    def test_reject_fixtures_backwards(self):
        shutil.copytree(ROOT / "tests/reject", self.folder / "reject")
        seen = 0
        for path in sorted((self.folder / "reject").glob("*.crk")):
            source = path.read_text()
            moved = backwards(source)
            if moved is None: continue
            seen += 1
            path.write_text(moved)
            expected = TWO_FAULTS.get(path.name) or source.splitlines()[0].removeprefix("// expect: ").strip()
            with self.subTest(path.name), self.assertRaises(Fault) as caught:
                checked(path)
            with self.subTest(path.name): self.assertEqual(caught.exception.diagnostic.code, expected)
            path.write_text(source)
        self.assertGreater(seen, 800)

    def test_library_interfaces_backwards(self):
        # The compiler knows its own modules by their path, so a copy of it reads a copy of them.
        for name in ("crank_lang", "base", "core"):
            shutil.copytree(ROOT / name, self.folder / name, ignore=shutil.ignore_patterns("__pycache__"))
        hashes = ("import json, sys\nfrom crank_lang.semantics.module_interface import Interface\n"
                  "print(json.dumps({path: Interface(path).document() for path in sys.argv[1:]}))")

        def documents(paths):
            result = subprocess.run([sys.executable, "-c", hashes, *map(str, paths)], cwd=self.folder, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        sources = {path: path.read_text() for name in ("base", "core") for path in sorted((self.folder / name).rglob("*.crk"))}
        before = documents(sources)
        for path, source in sources.items(): path.write_text(backwards(source) or source)
        after = documents(sources)
        for path in sources:
            with self.subTest(path.relative_to(self.folder)): self.assertEqual(before[str(path)], after[str(path)])


if __name__ == "__main__":
    unittest.main()
