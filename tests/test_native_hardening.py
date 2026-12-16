"""Hosted native builds are hardened by default, in debug and in release."""
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import Hardening

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = "fn main() -> i32 { return 7 }"


def readelf(*arguments):
    return subprocess.run(["readelf", "-W", *arguments], check=True, capture_output=True, text=True, timeout=30).stdout


class HardeningRecordTests(unittest.TestCase):
    def test_defaults_turn_every_mitigation_on(self):
        self.assertEqual(Hardening(), Hardening(stack_protector=True, position_independent=True,
                                                read_only_relocations=True, non_executable_stack=True,
                                                branch_protection=True))

    def test_objects_shared_with_a_library_stay_pic(self):
        self.assertIn("-fPIC", Hardening().compile_options(program_only=False))
        self.assertIn("-fPIE", Hardening().compile_options(program_only=True))
        self.assertIn("-fstack-protector-strong", Hardening().compile_options(program_only=True))

    def test_a_field_turned_off_is_passed_explicitly(self):
        self.assertIn("-fno-stack-protector", Hardening(stack_protector=False).compile_options(program_only=True))
        self.assertNotIn("-fPIE", Hardening(position_independent=False).compile_options(program_only=True))


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("clang") and shutil.which("readelf"),
                     "Linux, Clang and readelf required")
class HardenedBinaryTests(unittest.TestCase):
    def build(self, *options):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "main.crk"
        source.write_text(PROGRAM)
        output = Path(folder.name) / "out"
        subprocess.run([sys.executable, str(ROOT / "crank"), "build", "--target", "native", *options, str(source),
                        "-o", str(output)], check=True, capture_output=True, text=True, timeout=120)
        return output

    def assert_hardened(self, binary):
        segments = readelf("-l", str(binary))
        self.assertIn("GNU_RELRO", segments)
        [stack] = [line for line in segments.splitlines() if "GNU_STACK" in line]
        self.assertEqual(stack.split()[-2], "RW", stack)
        self.assertRegex(readelf("-d", str(binary)), r"BIND_NOW|FLAGS_1.*NOW")

    def assert_program(self, output):
        program = output / "program"
        self.assert_hardened(program)
        self.assertIn("DYN (Position-Independent Executable file)", readelf("-h", str(program)))
        self.assertRegex(readelf("-d", str(program)), r"FLAGS_1.*PIE")
        self.assertEqual(subprocess.run([str(program)], timeout=10).returncode, 7)

    def test_debug_program_and_library(self):
        output = self.build()
        self.assert_program(output)
        # The runtime of a debug build keeps frames with buffers; a release build may drop them all.
        self.assertIn("__stack_chk_fail", readelf("--dyn-syms", str(output / "program")))
        self.assert_hardened(output / "module.so")

    def test_release_program(self):
        self.assert_program(self.build("--release", "--native-artifact", "exe"))

    @unittest.skipUnless(platform.machine().lower() in {"aarch64", "arm64"}, "aarch64 only")
    def test_aarch64_program_is_marked_for_branch_protection(self):
        output = self.build()
        objects = sorted(output.rglob("*.o"))
        self.assertTrue(objects, "the build kept no objects to inspect")
        for item in objects:
            notes = readelf("-n", str(item))
            self.assertIn("BTI", notes, item.name)
            self.assertIn("PAC", notes, item.name)
        # The linker marks the program only when every input is marked, and the
        # C library's start files on some systems (Ubuntu 24.04 arm64) are not.
        start_files = [subprocess.run(["clang", f"-print-file-name={name}"], check=True, capture_output=True,
                                      text=True, timeout=30).stdout.strip() for name in ("Scrt1.o", "crti.o", "crtn.o")]
        if all(Path(item).is_file() and "BTI" in readelf("-n", item) for item in start_files):
            notes = readelf("-n", str(output / "program"))
            self.assertIn("BTI", notes)
            self.assertIn("PAC", notes)


if __name__ == "__main__":
    unittest.main()
