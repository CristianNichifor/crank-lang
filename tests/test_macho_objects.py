"""Experimental Darwin relocatable validation, archive framing and staged input identity."""
from hashlib import sha256
from pathlib import Path
import shutil
import struct
import subprocess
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
        subprocess.run(["clang", "--target=" + target, "-O2", "-g", "-c", "-x", "c", "-", "-o", obj],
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
            with patch("sys.platform", "darwin"), self.assertRaisesRegex(ValueError, "Linux native ELF"):
                native_build.foreign_object_inputs([obj])
            for bad in (b"\xca\xfe\xba\xbe" + data[4:], data[:12] + struct.pack("<I", 6) + data[16:],
                        data[:8] + struct.pack("<I", 2) + data[12:], data[:31], data[:-20]):
                with self.subTest(arch=arch, length=len(bad)), self.assertRaisesRegex(ValueError, "Mach-O"):
                    obj.write_bytes(bad)
                    native_build._macho_object_inputs([obj], arch)
        ios = self.compile("arm64-apple-ios14")
        with self.assertRaisesRegex(ValueError, "macOS platform"):
            native_build._macho_object_inputs([ios], "arm64")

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
        with self.assertRaisesRegex(ValueError, "target or object type"):
            native_build._macho_object_inputs([archive], "arm64")
