"""Count-only JSON Lines reads preserve filter semantics across scheduling policies."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from program_runs import Interpreted, crank_here

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "applications/jsonl_query/count.crk"
POLICIES = ([], ["--adaptive"], ["--bounded"])


class CountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.counter = Interpreted(APP, 2_000_000)

    def test_string_filter_matches_projection_on_valid_and_invalid_rows(self):
        data = (b'{"k":"ok","k":"no","v":1}\r\n{"k":"no","k":"ok","v":2}\n'
                b'{"\\u006b":"o\\u006b","v":3}\n{"k":true}\n{}\n'
                b'{"k":"ok","bad":}\n\n[1]\n{"k":"\\ud800"}\n{"k":"ok"}')
        projected = Interpreted(APP.with_name("main.crk"), 2_000_000)
        code, output, errors = projected.run(["k", "ok", "v"], data)
        self.assertEqual((code, output), (1, b"1\n3\n"))
        self.assertTrue(errors.endswith(b"lines=10 matched=3 emitted=2 errors=4\n"), errors)
        for policy in POLICIES:
            with self.subTest(policy=policy):
                self.assertEqual(self.counter.run(policy + ["k", "ok"], data),
                                 (1, b"lines=10 matched=3 errors=4\n", b""))

    def test_empty_input_and_literal_option_fields(self):
        for policy in POLICIES:
            self.assertEqual(self.counter.run(policy + ["k", "x"]),
                             (0, b"lines=0 matched=0 errors=0\n", b""))
            self.assertEqual(self.counter.run(policy + ["--bounded", ""], b'{"--bounded":""}'),
                             (0, b"lines=1 matched=1 errors=0\n", b""))
        for args in ([], ["key"], ["--bad", "k", "x"], ["--bounded", "--adaptive", "k", "x"]):
            code, out, err = self.counter.run(args)
            self.assertEqual((code, out), (2, b""))
            self.assertIn(b"usage: jsonl_count", err)

    def test_small_windows_recover_from_overlong_input(self):
        # Reduce the window limits so the interpreter crosses both boundaries.
        text = APP.read_text(encoding="utf-8").replace("LINE: usize = 65536", "LINE: usize = 32")
        text = text.replace("ROWS: usize = 16384", "ROWS: usize = 4").replace("WINDOW: usize = 2097152", "WINDOW: usize = 96")
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "count.crk"
            source.write_text(text, encoding="utf-8")
            small = Interpreted(source, 2_000_000)
            row = b'{"k":"ok"}'
            data = (row + b"\n") * 4 + (row.ljust(31) + b"\n") * 6 + row.ljust(32) + b"\n\n" + row
            for policy in POLICIES:
                self.assertEqual(small.run(policy + ["k", "ok"], data),
                                 (1, b"lines=13 matched=11 errors=2\n", b""))

    def test_all_four_workers_are_pool_eligible(self):
        result = crank_here("effects", APP)
        self.assertEqual(result.returncode, 0, result.stderr)
        tasks = [item["runs"] for item in json.loads(result.stdout)["tasks"] if item["function"] == "batch"]
        self.assertEqual(tasks, ["pool"] * 4)


@unittest.skipUnless(shutil.which("clang"), "needs clang")
class NativeCountTests(unittest.TestCase):
    def test_clustered_records_window_and_row_limits_and_overlong_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            build = subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(APP),
                                    "--target", "native", "--threads", "4", "--release", "-o", folder],
                                   cwd=ROOT, capture_output=True, timeout=300)
            self.assertEqual(build.returncode, 0, build.stderr)
            exe = Path(folder) / ("program.exe" if sys.platform == "win32" else "program")
            # Full 16,384-row window. Heavy rows sit in one adaptive claim.
            empty = b'{"k":"no"}\n'
            heavy = b'{"body":"' + b'x' * 4096 + b'","k":"ok"}\n'
            data = empty * 8192 + heavy * 256 + empty * (8192 - 256)
            # Cross the byte cap before the next row limit, then drain an
            # overlong row, count a blank and finish with an unterminated row.
            last = b'{"k":"ok"}'
            longest = last.ljust(65535) + b"\n"
            data += longest * 40 + last.ljust(65536) + b"\n\n" + last
            for policy in POLICIES:
                with self.subTest(policy=policy):
                    run = subprocess.run([exe, *policy, "k", "ok"], input=data, capture_output=True, timeout=60)
                    self.assertEqual((run.returncode, run.stdout, run.stderr),
                                     (1, b"lines=16427 matched=297 errors=2\n", b""))
