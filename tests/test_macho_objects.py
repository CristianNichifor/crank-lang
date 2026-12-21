"""Darwin relocatable validation, archive framing and staged input identity."""
from hashlib import sha256
import json
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build


@unittest.skipUnless(shutil.which("clang"), "needs Clang for Darwin C objects")
class MachOObjects(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def compile(self, target):
        obj = self.root / (target + ".o")
        subprocess.run(["clang", "--target=" + target, "-O2", "-g", "-fPIC", "-c", "-x", "c", "-", "-o", obj],
                       input=b"int table[1024]; int sample(int i) { return table[i] + 42; }",
                       timeout=30, check=True)
        return obj

    def test_only_thin_relocatables_for_the_requested_macos_cpu(self):
        for arch, other in (("x86_64", "arm64"), ("arm64", "x86_64")):
            obj = self.compile(arch + "-apple-macos11")
            data = obj.read_bytes()
            inputs = native_build._macho_object_inputs([obj], arch)
            self.assertEqual(inputs[0]["sha256"], sha256(data).hexdigest())
            with self.assertRaisesRegex(ValueError, "target or object type"):
                native_build._macho_object_inputs([obj], other)
            with self.assertRaisesRegex(ValueError, "Unsupported Mach-O target"):
                native_build._macho_object_inputs([obj], "arm64e")
            with patch("sys.platform", "darwin"), patch("platform.machine", return_value=arch):
                self.assertEqual(native_build.foreign_object_inputs([obj]), inputs)
            with patch("sys.platform", "linux"), patch("platform.machine", return_value="x86_64"):
                with self.assertRaisesRegex(ValueError, "ELF ET_REL"):
                    native_build.foreign_object_inputs([obj])
            for bad in (b"\xca\xfe\xba\xbe" + data[4:], data[:12] + struct.pack("<I", 6) + data[16:],
                        data[:8] + struct.pack("<I", 2) + data[12:], data[:31], data[:-20]):
                with self.subTest(arch=arch, length=len(bad)), self.assertRaisesRegex(ValueError, "Mach-O"):
                    obj.write_bytes(bad)
                    native_build._macho_object_inputs([obj], arch)
        ios = self.compile("arm64-apple-ios14")
        with self.assertRaisesRegex(ValueError, "macOS platform"):
            native_build._macho_object_inputs([ios], "arm64")

    @unittest.skipUnless(shutil.which("llvm-bcanalyzer"), "requires LLVM bitcode reader")
    def test_darwin_wrapper_keeps_compiler_pin_and_staged_bytes(self):
        module = self.root / "sample.bc"
        subprocess.run(["clang", "--target=arm64-apple-macos11", "-emit-llvm", "-c",
                        "-x", "c", "-", "-o", module],
                       input=b"int value(void) { return 7; }", timeout=30, check=True)
        data = module.read_bytes()
        pin = native_build.bitcode_identity(module)
        with patch.object(native_build, "compiler_bitcode_identity", return_value=pin) as compiler_pin:
            def read():
                return native_build.foreign_bitcode_inputs([module], "clang", "full")[0]

            with patch.object(native_build, "host_target", return_value=native_build.ELF):
                with self.assertRaisesRegex(ValueError, "E321"):
                    read()
            with patch.object(native_build, "host_target", return_value=native_build.MACHO):
                inputs = read()
                self.assertEqual(inputs[0]["sha256"], sha256(data).hexdigest())
                staged, = native_build.stage_foreign_objects(inputs, self.root)
                self.assertEqual(staged.read_bytes(), data)
                compiler_pin.return_value = {**pin, "producer": "LLVM99"}
                with self.assertRaisesRegex(ValueError, "E322"):
                    read()
                for offset in (0, 4, 8, 12, 20):
                    invalid = bytearray(data)
                    invalid[offset] ^= 1
                    module.write_bytes(invalid)
                    with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, "E321"):
                        read()
                module.write_bytes(data[:-1])
                with self.assertRaisesRegex(ValueError, "E321"):
                    read()

    def test_receipt_key_uses_published_object_paths_on_cache_miss_and_hit(self):
        from crank_lang.backends.c.backend import _foreign_receipt_key
        output = self.root / "published"
        obj = output / ".native-cache" / "unit.o"

        def key(stage, cached):
            root = stage / ".debug-map"
            path = obj if cached else root / obj.relative_to(obj.anchor)
            options = ["-Xlinker", "-oso_prefix", "-Xlinker", str(root)]
            command = ["clang", *options, str(path), "-o", str(stage / "program")]
            receipt = {"link_options": options, "commands": [command]}
            result = _foreign_receipt_key(receipt, stage, output)
            self.assertIn(str(path), receipt["commands"][0])
            return result

        self.assertEqual(key(self.root / "first", False), key(self.root / "second", True))

    def test_empty_intel_translation_unit_has_no_symbols(self):
        obj = self.root / "empty.o"
        subprocess.run(["clang", "--target=x86_64-apple-macos11", "-c", "-x", "c", "-", "-o", obj],
                       input=b"", timeout=30, check=True)
        native_build._macho_object_inputs([obj], "x86_64")
        # A nonempty section still requires a symbol table.
        data = bytearray(obj.read_bytes())
        struct.pack_into("<Q", data, 32 + 72 + 40, 4)
        struct.pack_into("<I", data, 32 + 72 + 64, 1)  # S_ZEROFILL
        obj.write_bytes(data)
        with self.assertRaisesRegex(ValueError, "symbol table"):
            native_build._macho_object_inputs([obj], "x86_64")

    @patch("sys.platform", "darwin")
    @patch("platform.machine", return_value="arm64")
    def test_native_dispatch_rejects_mismatched_cpu_platform_and_format(self, machine):
        for target, reason in (("x86_64-apple-macos11", "target or object type"),
                               ("arm64-apple-ios14", "macOS platform"),
                               ("aarch64-linux-gnu", "Mach-O 64-bit header")):
            obj = self.compile(target)
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, reason):
                native_build.foreign_object_inputs([obj])
        machine.return_value = "arm64e"
        with self.assertRaisesRegex(ValueError, "Unsupported Mach-O target"):
            native_build.foreign_object_inputs([obj])
        self.assertEqual(native_build.foreign_object_inputs([]), [])

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("ar"), "requires native macOS linker and ar")
    def test_native_build_runs_with_object_and_archive(self):
        obj = self.compile(platform.machine() + "-apple-macos11")
        archive = self.root / "library.a"
        subprocess.run(["ar", "rcs", archive, obj], check=True, timeout=30)
        source = self.root / "client.crk"
        source.write_text('''extern "C" fn sample(i: i32) -> i32;

fn main() -> i32 {
    unsafe { return sample(0) }
}
''')
        driver = Path(__file__).resolve().parents[1] / "crank.py"
        for path in (obj, archive):
            with self.subTest(path=path):
                output = self.root / ("out-" + path.suffix[1:])
                result = subprocess.run([sys.executable, driver, "build", source, "--target", "native",
                                         "--foreign-object", path, "-o", output],
                                        capture_output=True, text=True, timeout=90)
                self.assertEqual(result.returncode, 0, result.stderr)
                receipt = json.loads((output / "module.native.json").read_text())
                self.assertEqual(receipt["foreign_objects"], native_build.foreign_object_inputs([path]))
                self.assertTrue((output / "module.so").is_file())
                run = subprocess.run([output / "program"], capture_output=True, timeout=10)
                self.assertEqual(run.returncode, 42, run.stderr)

    def test_truncated_commands_sections_and_tables(self):
        obj = self.compile("arm64-apple-macos11")
        data = obj.read_bytes()
        commands = {}
        cursor = 32
        for _ in range(struct.unpack_from("<I", data, 16)[0]):
            command, size = struct.unpack_from("<II", data, cursor)
            commands[command] = cursor
            cursor += size
        segment = commands[0x19]
        for offset in (16, 20, segment, segment + 4, segment + 48, segment + 64, segment + 72 + 48,
                       segment + 72 + 60, commands[2] + 12, commands[2] + 20, commands[0xb] + 36):
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, "Mach-O"):
                bad = bytearray(data)
                struct.pack_into("<I", bad, offset, 0xffffffff)
                obj.write_bytes(bad)
                native_build._macho_object_inputs([obj], "arm64")

    @unittest.skipUnless(shutil.which("llvm-ar"), "needs llvm-ar for Darwin archive members")
    def test_every_archive_member_is_checked_and_staging_preserves_bytes(self):
        arm, x64 = (self.compile(arch + "-apple-macos11") for arch in ("arm64", "x86_64"))
        archive = self.root / "library.a"
        subprocess.run(["llvm-ar", "--format=darwin", "rcs", archive, arm], check=True, timeout=30)
        inputs = native_build._macho_object_inputs([archive, arm, archive], "arm64")
        staged = native_build.stage_foreign_objects(inputs, self.root)
        self.assertEqual([obj.read_bytes() for obj in staged],
                         [archive.read_bytes(), arm.read_bytes(), archive.read_bytes()])
        native_build.verify_foreign_inputs(inputs)
        subprocess.run(["llvm-ar", "--format=darwin", "r", archive, x64], check=True, timeout=30)
        with self.assertRaisesRegex(ValueError, "changed during build"):
            native_build.verify_foreign_inputs(inputs)
        with patch("sys.platform", "darwin"), patch("platform.machine", return_value="arm64"):
            with self.assertRaisesRegex(ValueError, "target or object type"):
                native_build.foreign_object_inputs([archive])
