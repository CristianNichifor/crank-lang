"""One-frame zstd consumer. Only the native link requires libzstd-dev."""
import ctypes
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.c_interop import foreign_prototype
from crank_lang.frontend.modules import ModuleLoader


ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples/native-c-zstd"
CLANG = shutil.which("clang")


class NativeZstdTests(unittest.TestCase):
    def test_borrowed_slice_signatures_match_adapter(self):
        loader = ModuleLoader()
        program = loader.discover(DEMO / "main.crk")
        _, diagnostics = loader.check(program)
        self.assertEqual(diagnostics, [])
        header = (DEMO / "adapter.h").read_text()
        functions = {fn.attrs["c_symbol"]: fn for fn in program.children if fn.attrs.get("foreign")}
        self.assertEqual(set(functions), {"zstd_pack", "zstd_unpack"})
        for name, fn in functions.items():
            prototype = foreign_prototype(fn, name, ["source", "length", "into", "capacity"])
            self.assertIn(prototype + ";", header)

    @unittest.skipUnless(sys.platform == "linux" and CLANG, "requires native Linux and Clang")
    def test_round_trip_and_reject_invalid_or_oversized_input(self):
        probe = subprocess.run([CLANG, "-E", "-x", "c", "-"], text=True, capture_output=True,
                               input="#if __has_include(<zstd.h>)\npresent\n#endif\n", check=True, timeout=30)
        library = Path(subprocess.check_output([CLANG, "-print-file-name=libzstd.so"],
                                               text=True, timeout=30).strip())
        if "present" not in probe.stdout.splitlines() or not library.is_file():
            self.skipTest("requires the libzstd development header and shared library")

        with tempfile.TemporaryDirectory() as folder:
            obj, out = Path(folder) / "adapter.o", Path(folder) / "out"
            subprocess.run([CLANG, "-std=c11", "-fPIC", "-c", DEMO / "adapter.c", "-o", obj],
                           check=True, timeout=30)
            built = subprocess.run([sys.executable, ROOT / "crank", "build", DEMO / "main.crk",
                                    "--target", "native", "--native-artifact", "exe", "--foreign-object", obj,
                                    "--foreign-header", DEMO / "adapter.h", "--link-library", "zstd", "-o", out],
                                   cwd=ROOT, capture_output=True, timeout=180)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)

            def run(data, *args, error=False):
                result = subprocess.run([out / "program", *args], input=data, capture_output=True, timeout=15)
                if error:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stdout, b"")
                    self.assertTrue(result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, b"")
                return result.stdout

            for data in (b"", b"Crank\0\xff", bytes(range(256)) * 256):
                packed = run(data)
                self.assertEqual(packed[:4], b"\x28\xb5\x2f\xfd")
                self.assertEqual(run(packed, "-d"), data)

            # An independently encoded frame that exceeds the output bound.
            compress = ctypes.CDLL(str(library)).ZSTD_compress
            compress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
            compress.restype = ctypes.c_size_t
            large = b"a" * 65537
            dst = ctypes.create_string_buffer(66000)
            size = compress(dst, len(dst), large, len(large), 1)
            self.assertTrue(0 < size <= len(dst))
            run(large, error=True)
            run(b"", "--bad-option", error=True)
            for bad in (b"", b"bad", packed[:-1], packed + b"x", packed * 2, dst.raw[:size], b"x" * 66001):
                run(bad, "-d", error=True)
