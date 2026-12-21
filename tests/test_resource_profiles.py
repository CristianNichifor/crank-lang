"""The bounded resource profile, call-chain diagnostics and base: enforcement (E740)."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.c.backend import build as clang_build
from crank_lang.backends.direct_wasm.direct_wasm import build as direct_build
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
from crank_lang.backends.shared import resource_profile
from crank_lang.backends.shared.resource_profile import check_base_modules, validate_memory_bound

FIXTURES = ROOT / "tests" / "fixtures"
PROFILES = FIXTURES / "profiles"
NODE = shutil.which("node")
CLANG = shutil.which("clang")
# (crank build options, how to run the result) per backend that builds an artifact.
BACKENDS = {
    **({"native": ["--target", "native"], "wasm": ["--target", "wasm"]} if CLANG else {}),
    "direct-wasm": ["--target", "wasm", "--wasm-backend", "direct"],
}


def checked(path):
    _, checker, diagnostics, _ = compile_path(str(path))
    assert diagnostics == [], diagnostics
    return lower(checker)


class ResourceProfiles(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def cli(self, *args):
        return subprocess.run([sys.executable, ROOT / "crank", *map(str, args)], capture_output=True, text=True,
                              timeout=180, cwd=ROOT)

    def execute(self, backend, out):
        command = [out / host_target().program_name] if backend == "native" else [NODE, ROOT / "runtime/js/wasm-call.mjs", out, "__run"]
        ran = subprocess.run(command, capture_output=True, text=True, timeout=30)
        return ran.returncode, [line for line in ran.stdout.splitlines() if not line.startswith("[")]

    def test_bounded_is_hosted_under_the_limit_on_every_backend(self):
        if not NODE:
            self.skipTest("Node is required to run Wasm")
        source = FIXTURES / "memory-limit.crk"
        for backend, options in BACKENDS.items():
            for limit, expected in (("4095", ["allocation failed", "again -1"]), ("4096", ["sum 8", "again 8"])):
                with self.subTest(backend=backend, limit=limit):
                    bounded = self.directory / f"{backend}-{limit}"
                    run = self.cli("build", source, "-o", bounded, *options, "--profile", "bounded",
                                   "--memory-limit", limit)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(self.execute(backend, bounded), (0, expected))
                    emitted = "module.c" if backend == "native" else "module.wasm"
                    evidence = json.loads((bounded / "module.profile.json").read_text())
                    target = "native" if backend == "native" else "wasm"
                    self.assertEqual((evidence["format"], evidence["profile"], evidence["targets"],
                                      evidence["providers"]),
                                     ("unified.resource-profile.v1", "bounded", [target], ["system"]))
                    self.assertEqual(evidence["memory_bound"]["bytes"], int(limit))
                    self.assertEqual(set(evidence["memory_bound"]["covers"]), {target})
                    self.assertEqual(evidence["artifacts"][emitted],
                                     hashlib.sha256((bounded / emitted).read_bytes()).hexdigest())
                    if target == "wasm":
                        memory = json.loads((bounded / "module.memory.json").read_text())
                        self.assertEqual(evidence["memory_bound"]["wasm_pages"], memory["initial_pages"])
                        self.assertEqual(evidence["wasm_backend"], "direct" if backend == "direct-wasm" else "clang")
                    # Bounded adds evidence, never code: the same accounting is the bound.
                    # Clang Wasm output depends on its directory, so the hosted
                    # build goes in place, which also drops the stale evidence.
                    code = (bounded / emitted).read_bytes()
                    run = self.cli("build", source, "-o", bounded, *options, "--memory-limit", limit)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual((bounded / emitted).read_bytes(), code)
                    self.assertFalse((bounded / "module.profile.json").exists())

    @unittest.skipUnless(CLANG and NODE, "Clang and Node are required for --target both")
    def test_both_targets_record_both_scopes(self):
        out = self.directory / "both"
        run = self.cli("build", FIXTURES / "memory-limit.crk", "-o", out, "--profile", "bounded",
                       "--memory-limit", "4KiB")
        self.assertEqual(run.returncode, 0, run.stderr)
        evidence = json.loads((out / "module.profile.json").read_text())
        self.assertEqual(evidence["targets"], ["native", "wasm"])
        self.assertIn("outside the bound", evidence["memory_bound"]["covers"]["native"])
        self.assertIn("fixed linear memory", evidence["memory_bound"]["covers"]["wasm"])
        self.assertTrue({host_target().program_name, "module.wasm"} <= set(evidence["artifacts"]))

    def test_bounded_without_a_byte_limit_is_e810(self):
        out = self.directory / "out"
        for options in ([], ["--target", "wasm", "--wasm-memory-pages", "8"]):
            with self.subTest(options=options):
                run = self.cli("build", FIXTURES / "memory-limit.crk", "-o", out, "--profile", "bounded", *options)
                self.assertEqual(run.returncode, 1)
                self.assertIn("error: E810 the bounded profile", run.stderr)
                self.assertFalse(out.exists())
        ir = checked(FIXTURES / "memory-limit.crk")
        with self.assertRaisesRegex(ValueError, "^E810"):
            direct_build(ir, out, profile="bounded")
        with self.assertRaisesRegex(ValueError, "^E810"):
            clang_build(ir, out, target="native", profile="bounded")
        validate_memory_bound("hosted", None)
        validate_memory_bound("bounded", 4096)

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
        self.assertIn("base:leak must stay freestanding but reaches hosted intrinsic buffer.fill", diagnostic.message)
        self.assertRegex(diagnostic.message, r"call chain: main -> \S*padded -> \S*reserve -> buffer.fill$")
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
        for name, path in resource_profile.CHECKED_BASE_MODULES.items():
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
