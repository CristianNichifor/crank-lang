"""Both command parsers and the shared CSV reader, independent of either storage engine."""
import io
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import program_runs

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/store-import-csv.crk"
BAD_CSV = b"expected a CSV record with exactly two fields"
BAD_KEY = b"a key is 1 to 512 bytes without control characters"
BAD_VALUE = b"a value is at most 1048576 bytes without a line end"


def cases():
    # The fixture echoes each accepted row and, on failure, the first diagnostic.
    # Exercise both CLI parsers once per backend on empty stdin.
    yield "empty input and import/export arguments", b"", 0, b""
    yield "binary", b'"\xff,","a""b\x00\t"\r\nlast,', 0, b'\xff,\ta"b\x00\t\nlast\t\n'
    yield "blank", b"\n", 2, BAD_CSV
    yield "missing value", b"a", 2, BAD_CSV
    yield "third empty field", b"a,b,\n", 2, BAD_CSV
    yield "stop after accepted row", b"a,b\nc,d,e\nf,g", 2, b"a\tb\n" + BAD_CSV
    yield "syntax before width", b'k,"unfinished', 2, b"unterminated quoted CSV field"
    yield "missing LF", b"k,v\r", 2, b"expected LF after CSV record CR"
    yield "unquoted key", b'a"b,v', 2, b"quote inside an unquoted CSV field"
    yield "after quoted value", b'k,"a\r\nb"x', 2, b"unexpected byte after a closing CSV quote"
    yield "missing column before key validation", b'""\n', 2, BAD_CSV
    yield "empty key before malformed value", b',"unfinished', 2, BAD_KEY
    yield "tab in key", b'"a\tb",ok', 2, BAD_KEY
    yield "embedded newline in value", b'k,"a\nb"\n', 2, BAD_VALUE
    yield "third field before value validation", b'k,"a\nb",extra', 2, BAD_CSV


def large_cases():
    # Arrange a refill between escaped quotes and one between CR and LF.
    prefix = b"x" * (65536 - 4)
    yield "split quote", b'k,"' + prefix + b'""v"\n', 0, b"k\t" + prefix + b'"v\n'
    yield "split CRLF", b"k," + prefix + b"v\r\nz,e", 0, b"k\t" + prefix + b"v\nz\te\n"
    yield "key over limit before missing comma", b"k" * 513, 2, BAD_KEY
    key, value = b"k" * 512, b"v" * 1048576
    yield "both limits", key + b"," + value, 0, key + b"\t" + value + b"\n"
    yield "value over limit before third field", b"k," + value + b"v,", 2, BAD_VALUE


class StoreImportCsvTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.folder = Path(scratch.name)
        cls.main = cls.folder / "main.crk"
        shutil.copyfile(FIXTURE, cls.main)
        shutil.copytree(ROOT / "applications/store_cli", cls.folder / "store_cli")
        (cls.folder / "crank.toml").write_text('[collections]\nstore_cli = "store_cli"\n')
        cls.crank("lock", cls.main)

    @classmethod
    def crank(cls, *words):
        done = subprocess.run([sys.executable, ROOT / "crank", *words], cwd=cls.folder,
                              capture_output=True, timeout=180)
        if done.returncode:
            raise AssertionError((done.stdout + done.stderr).decode(errors="replace"))

    def test_interpreter_reads_one_byte_at_a_time(self):
        class ShortRead(io.BytesIO):
            def read1(self, size=-1):
                return super().read1(1 if size else 0)

        program = program_runs.Interpreted(self.main, 5_000_000)
        # Limit only this runner's stdin. The quoted pair and CRLF both span reads.
        streams = SimpleNamespace(BytesIO=ShortRead, TextIOWrapper=io.TextIOWrapper)
        with patch.object(program_runs, "io", streams):
            for name, data, status, output in cases():
                with self.subTest(case=name):
                    self.assertEqual(program.run(given=data), (status, output, b""))

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_native(self):
        out = self.folder / "native"
        self.crank("build", self.main, "--target", "native", "--native-artifact", "exe", "-o", out)
        program = out / ("program.exe" if sys.platform == "win32" else "program")
        for name, data, status, output in (*cases(), *large_cases()):
            with self.subTest(case=name):
                done = subprocess.run([program], input=data, capture_output=True, timeout=60)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (status, output, b""))

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_wasm(self):
        inputs = [*cases(), *large_cases()]
        for backend in ("clang", "direct"):
            with self.subTest(backend=backend):
                if backend == "clang" and not (shutil.which("clang") and shutil.which("wasm-ld")):
                    self.skipTest("needs Clang Wasm")
                out = self.folder / backend
                self.crank("build", self.main, "--target", "wasm", "--wasm-backend", backend, "-o", out)
                runs = program_runs.wasm_runs(out / "module.wasm", [row[1] for row in inputs])
                for (name, _, status, output), (code, got, whole) in zip(inputs, runs, strict=True):
                    with self.subTest(case=name):
                        self.assertEqual((code, got), (status, output))
                        if not code:
                            self.assertTrue(whole)
