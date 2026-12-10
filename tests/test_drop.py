"""Drop (cleanup slices S2 frontend and S3): E330, E332 and E333 are frontend checks."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from frontend import Fault

ROOT = Path(__file__).resolve().parents[1]
IMPL = "impl Drop for Handle { fn drop(self: mut Handle) { print(self.fd) } }\n"


def fault(path):
    from conformance import checked
    try: checked(path)
    except Fault as error: return error.diagnostic.code
    return None


class DropTests(unittest.TestCase):
    def test_reject_fixtures_use_the_cleanup_code_block(self):
        fixtures = sorted((ROOT / "tests/reject").glob("drop-*.crk"))
        self.assertGreaterEqual(len(fixtures), 4)
        for path in fixtures:
            with self.subTest(fixture=path.name):
                expected = path.read_text().splitlines()[0].removeprefix("// expect: ").strip()
                self.assertIn(expected, {"E330", "E332", "E333"})
                self.assertEqual(fault(path), expected)

    def test_without_the_impl_the_move_fixtures_are_accepted(self):
        for name in ("drop-conditional-move", "drop-partial-move"):
            with self.subTest(fixture=name), tempfile.TemporaryDirectory() as folder:
                source = (ROOT / "tests/reject" / f"{name}.crk").read_text()
                self.assertIn(IMPL, source)
                plain = Path(folder) / "main.crk"
                plain.write_text(source.replace(IMPL, "").replace("import base.drop.{Drop}\n", ""))
                self.assertIsNone(fault(plain))

    def test_impl_outside_the_type_module_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "handle.crk").write_text("module handle\nexport type Handle { fd: i32 }\n")
            main = Path(folder) / "main.crk"
            main.write_text("import base.drop.{Drop}\nimport handle.{Handle}\n" + IMPL +
                            "fn main() { let h = Handle { fd: 3 }\n print(h.fd) }\n")
            self.assertEqual(fault(main), "E330")

    def test_a_user_trait_spelled_drop_is_not_the_cleanup_trait(self):
        """Identity is the declaring module (base.drop), never the name."""
        with tempfile.TemporaryDirectory() as folder:
            main = Path(folder) / "main.crk"
            main.write_text("trait Drop { fn drop(self: mut Self) }\ntype Handle { fd: i32 }\n" + IMPL +
                            "fn take(h: Handle) { print(h.fd) }\n"
                            "fn main() { let h = Handle { fd: 3 }\n if h.fd > 1 { take(move h) }\n mut g = Handle { fd: 4 }\n Drop.drop(mut g) }\n")
            self.assertIsNone(fault(main))

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_user_trait_spelled_drop_agrees_on_four_backends(self):
        import fuzz_differential as fuzz
        source = ("trait Drop { fn drop(self: mut Self) }\ntype Handle { fd: i32 }\n" + IMPL +
                  "fn main() { mut g = Handle { fd: 4 }\n Drop.drop(mut g)\n print(1) }\n")
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute(source, folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["output"].decode().split(), ["4", "1"])


if __name__ == "__main__":
    unittest.main()
