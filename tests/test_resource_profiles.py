"""Resource profile diagnostics and base: enforcement (E740)."""
import json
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
import resource_profile
from resource_profile import check_base_modules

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

    def test_base_module_reaching_the_system_heap_is_e740(self):
        ir = checked(PROFILES / "base-leak-main.crk")
        check_base_modules(ir)  # Not a base: module: admitted.
        leak = {"base:leak": "tests/fixtures/profiles/base_leak.crk"}
        with self.assertRaises(Fault) as caught:
            check_base_modules(ir, leak)
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic.code, "E740")
        self.assertIn("base:leak must stay freestanding but reaches hosted intrinsic buffer_fill", diagnostic.message)
        self.assertRegex(diagnostic.message, r"call chain: main -> \S*padded -> \S*reserve -> buffer_fill$")
        self.assertEqual(Path(diagnostic.token.file).resolve(), PROFILES / "base_leak.crk")
        # Every build runs the check, under every profile.
        original = resource_profile.CHECKED_BASE_MODULES
        resource_profile.CHECKED_BASE_MODULES = leak
        self.addCleanup(setattr, resource_profile, "CHECKED_BASE_MODULES", original)
        builds = {"direct": lambda out: direct_build(ir, out)}
        if CLANG:
            builds["native"] = lambda out: clang_build(ir, out, target="native")
        for engine, build in builds.items():
            with self.subTest(engine=engine), self.assertRaises(Fault) as caught:
                build(self.directory / engine)
            self.assertEqual(caught.exception.diagnostic.code, "E740")

    def test_base_modules_build_freestanding(self):
        for name, path in {**resource_profile.CHECKED_BASE_MODULES, **resource_profile.PENDING_BASE_MODULES}.items():
            self.assertTrue((ROOT / path).is_file(), name)
        ir = checked(PROFILES / "base-views.crk")
        views = str(ROOT / resource_profile.CHECKED_BASE_MODULES["base:views"])
        self.assertTrue(any(str(Path(fn.token.file).resolve()) == views
                            for fn in ir.functions.values() if fn.token.file))
        out = self.directory / "direct"
        direct_build(ir, out, profile="freestanding")
        evidence = json.loads((out / "module.profile.json").read_text())
        self.assertEqual((evidence["profile"], evidence["wasm"]["imports"]), ("freestanding", 0))


if __name__ == "__main__":
    unittest.main()
