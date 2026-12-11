"""Resource profile diagnostics."""
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

from backend import build as clang_build
from direct_wasm import build as direct_build
from frontend import Fault
from ir import lower
from modules import compile_path

PROFILES = ROOT / "tests" / "fixtures" / "profiles"
CLANG = shutil.which("clang")


def checked(path):
    _, checker, diagnostics, _ = compile_path(str(path))
    assert diagnostics == [], diagnostics
    return lower(checker)


class ResourceProfiles(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def test_freestanding_rejection_names_the_call_chain(self):
        ir = checked(PROFILES / "freestanding-chain.crk")
        builds = {"direct": lambda out: direct_build(ir, out, profile="freestanding")}
        if CLANG:
            builds["clang"] = lambda out: clang_build(ir, out, target="wasm", profile="freestanding")
        for engine, build in builds.items():
            with self.subTest(engine=engine), self.assertRaises(Fault) as caught:
                build(self.directory / engine)
            diagnostic = caught.exception.diagnostic
            self.assertEqual(diagnostic.code, "P001")
            self.assertIn("call chain: main -> middle -> leaf -> print", diagnostic.message)
            self.assertEqual(diagnostic.token.line, 2)

if __name__ == "__main__":
    unittest.main()
