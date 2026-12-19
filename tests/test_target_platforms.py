"""Platforms of the native target: a host module is refused at its import (E208)."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import BUNDLED_CORE, ModuleLoader, compile_path
from crank_lang.frontend.target_files import HOST_MODULE_PLATFORMS, PLATFORMS, TARGETS

ROOT = Path(__file__).resolve().parent.parent
USES_DIR = 'import "core:dir"\n\nfn main() {\n}\n'
PLAIN = 'import "core:text"\n\nfn main() {\n}\n'


def crank(*args):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, args)], capture_output=True, text=True, timeout=180, cwd=ROOT)


class PlatformCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def source(self, text):
        path = self.root / "program.crk"
        path.write_text(text)
        return path

    def codes(self, text, **options):
        return [d.code for d in compile_path(self.source(text), **options)[2]]


class HostModuleTests(PlatformCase):
    def test_every_declaration_names_a_bundled_module_and_known_platforms(self):
        for platform, target in PLATFORMS.items():
            self.assertIn(target, TARGETS, platform)
        for module, supported in HOST_MODULE_PLATFORMS.items():
            collection, name = module.split(":")
            self.assertTrue((ROOT / collection / f"{name}.crk").is_file(), module)
            self.assertTrue(set(supported) <= {"posix", *PLATFORMS}, module)

    def test_core_dir_is_refused_at_its_import_for_windows_msvc(self):
        with self.assertRaises(Fault) as caught: compile_path(self.source(USES_DIR), platform="windows-msvc")
        self.assertEqual(caught.exception.diagnostic.code, "E208")
        self.assertIn("core:dir is not available for target windows-msvc", str(caught.exception))
        self.assertEqual((caught.exception.diagnostic.token.line, caught.exception.diagnostic.token.text), (1, "import"))

    def test_core_dir_is_checked_as_before_without_a_platform(self):
        self.assertEqual(self.codes(USES_DIR), [])
        self.assertEqual(self.codes(USES_DIR, target="native"), [])

    def test_an_indirect_import_is_refused_at_the_program_s_own_import(self):
        # Two bundled modules that exist only here: core:msvc_outer imports core:msvc_inner, which imports core:dir.
        loader = ModuleLoader(platform="windows-msvc")
        loader.inline_sources[BUNDLED_CORE / "msvc_inner.crk"] = 'module core.msvc_inner\n\nimport "core:dir"\n'
        loader.inline_sources[BUNDLED_CORE / "msvc_outer.crk"] = 'module core.msvc_outer\n\nimport "core:msvc_inner"\n'
        path = self.source('import "core:text"\nimport "core:msvc_outer"\n\nfn main() {\n}\n')
        with self.assertRaises(Fault) as caught: loader.load(path)
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic.code, "E208")
        self.assertEqual((diagnostic.token.file, diagnostic.token.line, diagnostic.token.text), (str(path), 2, "import"))
        self.assertEqual(diagnostic.message, "core:dir is not available for target windows-msvc: "
                                             "core:msvc_outer imports core:msvc_inner imports core:dir")

    def test_other_modules_are_checked_for_windows_msvc(self):
        self.assertEqual(self.codes(PLAIN, platform="windows-msvc"), [])

    def test_a_platform_selects_its_target_and_refuses_another(self):
        self.assertEqual(ModuleLoader(platform="windows-msvc").target, "native")
        with self.assertRaises(ValueError): ModuleLoader(platform="windows-msvc", target="wasm")
        with self.assertRaises(ValueError): ModuleLoader(platform="plan9")


class CommandLineTests(PlatformCase):
    def test_check_refuses_core_dir_for_windows_msvc_and_accepts_it_otherwise(self):
        path = self.source(USES_DIR)
        refused = crank("check", path, "--target", "windows-msvc")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("E208", refused.stdout + refused.stderr)
        self.assertIn("core:dir is not available for target windows-msvc", refused.stdout + refused.stderr)
        for arguments in ((), ("--target", "native")):
            accepted = crank("check", path, *arguments)
            self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)

    def test_windows_process_uses_the_hosted_launcher_and_requires_permission(self):
        path = self.source('''import "core:process"
import "core:byte_builder"

fn main(host: Host) -> process.Error!i32 {
    mut heap = system_allocator()
    let program = try process.command(mut heap, "child.exe")
    mut out = try byte_builder.new(mut heap)
    mut err = try byte_builder.new(mut heap)
    return try process.run(host.process, program, mut out, mut err)
}
''')
        output = self.root / "out"
        manifest = self.root / "crank.toml"
        manifest.write_text('[permissions]\nproject = ["process"]\n')
        for command in (("check", path), ("build", path, "--emit", "c", "-o", output)):
            with self.subTest(command=command):
                run = crank(*command, "--target", "windows-msvc")
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        source = (output / "module.c").read_text()
        self.assertIn("CreateProcessW(", source)
        self.assertIn("PROC_THREAD_ATTRIBUTE_HANDLE_LIST", source)
        manifest.write_text('[permissions]\nproject = ["output"]\n')
        refused = crank("build", path, "--emit", "c", "-o", self.root / "blocked", "--target", "windows-msvc")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("E410", refused.stdout + refused.stderr)
        self.assertFalse((self.root / "blocked/module.c").exists())

    def test_process_entry_accepts_windows_and_refuses_wasm(self):
        path = BUNDLED_CORE / "process.crk"
        accepted = crank("check", path, "--target", "windows-msvc")
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        for command, code in ((("test", path, "--backend", "wasm"), "E209"),
                              (("test", path, "--backend", "direct-wasm"), "E209")):
            with self.subTest(command=command):
                run = crank(*command)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(code, run.stdout + run.stderr)
                self.assertIn("process.crk:1:1", run.stdout + run.stderr)

    def test_check_accepts_another_program_for_windows_msvc(self):
        accepted = crank("check", self.source(PLAIN), "--target", "windows-msvc")
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)

    def test_emitted_c_is_checked_for_windows_msvc(self):
        refused = crank("build", self.source(USES_DIR), "--emit", "c", "--target", "windows-msvc", "-o", self.root / "refused")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("E208", refused.stdout + refused.stderr)
        self.assertFalse((self.root / "refused" / "module.c").exists())
        written = crank("build", self.source(PLAIN), "--emit", "c", "--target", "windows-msvc", "-o", self.root / "written")
        self.assertEqual(written.returncode, 0, written.stdout + written.stderr)
        self.assertIn("_MSC_VER", (self.root / "written" / "module.c").read_text())

    def test_a_build_for_windows_msvc_needs_emit_c(self):
        refused = crank("build", self.source(PLAIN), "--target", "windows-msvc", "-o", self.root / "out")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--target windows-msvc needs --emit c", refused.stdout + refused.stderr)


if __name__ == "__main__":
    unittest.main()
