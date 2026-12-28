"""Exercise the native JSON Lines query command with real stdin and files."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "applications/jsonl_query/main.crk"
PROGRAM = "program.exe" if sys.platform == "win32" else "program"


@unittest.skipUnless(shutil.which("clang"), "needs clang")
class JsonlQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.folder = Path(scratch.name)
        built = subprocess.run(
            [sys.executable, str(ROOT / "crank"), "build", str(APP), "--target",
             "native", "-o", str(cls.folder / "native")],
            cwd=ROOT, capture_output=True, text=True, timeout=300,
        )
        if built.returncode != 0:
            raise RuntimeError(built.stdout + built.stderr)
        cls.program = cls.folder / "native" / PROGRAM

    def invoke(self, *args, data=b""):
        return subprocess.run(
            [str(self.program), *args], cwd=self.folder, input=data,
            capture_output=True, timeout=30,
        )

    def test_stdin_mixed_json_values_and_counts(self):
        result = self.invoke("kind", "ok", "id", data=(
            b'{"kind":"o\\u006b","id":[1, false]}\r\n'
            b'{"kind":"skip","id":3}\n'
            b'{"kind":"ok"}\n'
            b'{"kind":"ok","i\\u0064":null}'
        ))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"[1, false]\nnull\n")
        self.assertEqual(result.stderr, b"lines=4 matched=3 emitted=2 errors=0\n")

    def test_stream_across_buffer_refills_matches_decoded_json(self):
        records = [{"kind": "café" if index % 3 else "other",
                    "data": [index, {"message": "a\nb" * (index % 11)}]}
                   for index in range(5000)]
        wire = b"\n".join(json.dumps(row).encode() for row in records)
        self.assertGreater(len(wire), 4 * 65536)
        result = self.invoke("kind", "café", "data", data=wire)
        self.assertEqual(result.returncode, 0, result.stderr)
        want = [row["data"] for row in records if row["kind"] == "café"]
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], want)
        self.assertEqual(result.stderr, f"lines=5000 matched={len(want)} emitted={len(want)} errors=0\n".encode())

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("prlimit"), "needs Linux prlimit")
    def test_ten_times_more_input_under_one_address_space_limit(self):
        # Large records, small outputs. The larger file exceeds the child's address space.
        path = self.folder / "bounded.jsonl"
        record = b'{"kind":"ok","id":7,"pad":"' + b"x" * 32768 + b'"}\n'
        command = ["prlimit", "--as=25165824:25165824", "--", self.program, "kind", "ok", "id", path]
        for rows in (100, 1000):
            with self.subTest(rows=rows):
                with path.open("wb") as stream:
                    for _ in range(rows):
                        stream.write(record)
                result = subprocess.run(command, cwd=self.folder, capture_output=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, b"7\n" * rows)
                self.assertEqual(result.stderr, f"lines={rows} matched={rows} emitted={rows} errors=0\n".encode())

    def test_maximum_record_projects_a_complete_line(self):
        prefix = b'{"kind":"ok","id":'
        raw = b'"' + b"x" * (65535 - len(prefix) - 3) + b'"'
        data = prefix + raw + b"}"
        self.assertEqual(len(data), 65535)
        result = self.invoke("kind", "ok", "id", data=data)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, raw + b"\n")

    @unittest.skipUnless(Path("/dev/full").exists(), "requires a failing output device")
    def test_failed_projection_stops_before_later_errors_or_summary(self):
        data = b'bad\n{"kind":"ok","id":7}\nbad\n'
        path = self.folder / "failed projection.jsonl"
        path.write_bytes(data)
        for args in ([], [path]):
            with self.subTest(args=args), open("/dev/full", "wb") as full:
                run = subprocess.run([self.program, "kind", "ok", "id", *args], cwd=self.folder,
                                     input=data, stdout=full, stderr=subprocess.PIPE, timeout=30)
                self.assertEqual(run.returncode, 2)
                self.assertEqual(run.stderr.splitlines(), [
                    b"jsonl_query: line 1: invalid JSON syntax",
                    b"jsonl_query: output write failed",
                ])

    @unittest.skipUnless(Path("/dev/full").exists(), "requires a failing output device")
    def test_failed_diagnostic_or_summary_is_fatal(self):
        record = b'{"kind":"ok","id":7}\n'
        for data, expected in ((b"bad\n" + record, b""), (record, b"7\n")):
            with self.subTest(data=data), open("/dev/full", "wb") as full:
                run = subprocess.run([self.program, "kind", "ok", "id"], cwd=self.folder,
                                     input=data, stderr=full, stdout=subprocess.PIPE, timeout=30)
                self.assertEqual((run.returncode, run.stdout), (2, expected))

    def test_file_ignores_stdin(self):
        path = self.folder / "input file.jsonl"
        path.write_bytes(b'{"kind":"ok","id":"a\\nvalue"}\n')
        result = self.invoke("kind", "ok", "id", str(path), data=b"invalid stdin")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'"a\\nvalue"\n')
        self.assertEqual(result.stderr, b"lines=1 matched=1 emitted=1 errors=0\n")

    def test_recovers_from_syntax_errors_and_overlong_lines(self):
        valid = b'{"kind":"ok","id":1}'
        maximum = valid + b" " * (65535 - len(valid))
        # Deliberately span multiple reader buffers before the next newline.
        result = self.invoke("kind", "ok", "id", "-", data=(
            maximum + b"\n" + b'{"kind":]}\n' + b"x" * 150000 + b"\n\n"
            + b"[]\n" + valid
        ))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"1\n1\n")
        self.assertEqual(result.stderr.splitlines(), [
            b"jsonl_query: line 2: invalid JSON syntax",
            b"jsonl_query: line 3: record exceeds 65535 bytes",
            b"jsonl_query: line 4: invalid JSON syntax",
            b"jsonl_query: line 5: invalid JSON syntax",
            b"lines=6 matched=2 emitted=2 errors=4",
        ])

    def test_help_usage_and_missing_file(self):
        help_result = self.invoke("--help")
        self.assertEqual(help_result.returncode, 0)
        self.assertIn(b"usage: jsonl_query", help_result.stdout)
        self.assertEqual(help_result.stderr, b"")

        for arguments in [(), ("a", "b", "c", "-", "extra"), ("a", "b", "c", "")]:
            with self.subTest(arguments=arguments):
                result = self.invoke(*arguments)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"usage: jsonl_query", result.stderr)

        missing = self.invoke("kind", "ok", "id", "missing.jsonl")
        self.assertEqual(missing.returncode, 2)
        self.assertEqual(missing.stdout, b"")
        self.assertIn(b"no such file", missing.stderr)
