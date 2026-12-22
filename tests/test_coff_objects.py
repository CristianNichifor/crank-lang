"""Check Windows input validation with real Clang objects on every host."""
from hashlib import sha256
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.native_build import foreign_object_inputs


@unittest.skipUnless(shutil.which("clang"), "requires Clang")
class COFFObjects(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def compile(self, arch):
        obj = self.root / (arch + ".o")
        subprocess.run(["clang", "--target=" + arch + "-pc-windows-msvc", "-g", "-c",
                        "-x", "c", "-", "-o", obj], check=True, timeout=30,
                       input=b"int table[256]; int read_at(int i) { return table[i]; }")
        return obj

    def inputs(self, path, cpu):
        with patch("sys.platform", "win32"), patch("platform.machine", return_value=cpu):
            return foreign_object_inputs([path])

    def test_native_target_and_bounds(self):
        for arch, cpu, other in (("x86_64", "AMD64", "ARM64"), ("aarch64", "ARM64", "AMD64")):
            obj = self.compile(arch)
            data = obj.read_bytes()
            self.assertEqual(self.inputs(obj, cpu)[0]["sha256"], sha256(data).hexdigest())
            with self.assertRaisesRegex(ValueError, "COFF target"):
                self.inputs(obj, other)
            for broken in (data[:19], data[:43], data[:-1], data[:18] + b"\x02\x00" + data[20:],
                           data[:40] + b"\xff" * 4 + data[44:], data[:44] + b"\xff" * 4 + data[48:]):
                with self.subTest(cpu=cpu, size=len(broken)), self.assertRaisesRegex(ValueError, "COFF"):
                    obj.write_bytes(broken)
                    self.inputs(obj, cpu)

    @unittest.skipUnless(shutil.which("llvm-ar"), "requires llvm-ar")
    def test_every_archive_member_must_match(self):
        lib = self.root / "table.a"
        for arch in ("x86_64", "aarch64"):
            subprocess.run(["llvm-ar", "--format=gnu", "rcs", lib, self.compile(arch)], check=True, timeout=30)
            if arch == "x86_64":
                self.assertEqual(self.inputs(lib, "AMD64")[0]["sha256"], sha256(lib.read_bytes()).hexdigest())
            else:
                with self.assertRaisesRegex(ValueError, "COFF target"):
                    self.inputs(lib, "AMD64")


class COFFLinkerIdentity(unittest.TestCase):
    def test_driver_trace_can_omit_exe_on_an_absolute_linker_path(self):
        import json
        from crank_lang.backends.c import native_build

        with tempfile.TemporaryDirectory() as directory:
            linker = Path(directory).resolve() / "Program Files" / "LLVM" / "bin" / "lld-link.exe"
            linker.parent.mkdir(parents=True)
            linker.write_bytes(b"selected linker")
            with patch.object(native_build, "host_target", return_value=native_build.COFF), \
                    patch.object(native_build, "run") as run:
                for name in (linker.with_suffix(""), linker):
                    with self.subTest(name=name):
                        run.return_value.stderr = ' ' + json.dumps(str(name), ensure_ascii=False) + ' "/out:program.exe"\n'
                        identity = native_build.link_tool_identity(["clang", "-fuse-ld=lld"])
                        self.assertEqual(identity["path"], str(linker))
                        self.assertEqual(identity["resolved_path"], str(linker.resolve()))
                        self.assertEqual(identity["binary"], sha256(linker.read_bytes()).hexdigest())
