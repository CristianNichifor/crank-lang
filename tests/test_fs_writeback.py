"""Advisory writeback, data-only sync and the independent final barriers."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target
from tests.test_dir_entries import NODE_OPENS_FOLDERS


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/fs-writeback.crk"
CRANK = [sys.executable, ROOT / "crank"]


class FileWritebackTests(unittest.TestCase):
    def exercise(self, command, optional=False):
        with tempfile.TemporaryDirectory() as work:
            run = subprocess.run(command, cwd=work, capture_output=True, timeout=180)
            self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))
            lines = run.stdout.splitlines()
            if optional and sys.platform == "linux":
                self.assertRegex(lines[0], rb"^(true|false) (true|false)$")
            else:
                self.assertEqual(lines[0], b"false false")
            self.assertIn(lines[1:], ([b"checked"], [b"directory sync unsupported", b"checked"]))
            self.assertEqual((Path(work) / "log.bin").read_bytes(), b"headtail")

    def test_interpreter(self):
        self.exercise([*CRANK, "run", "--backend", "interpreter", FIXTURE], optional=True)

    def test_native(self):
        self.exercise([*CRANK, "run", "--backend", "native", FIXTURE], optional=True)

    @unittest.skipUnless(NODE_OPENS_FOLDERS, "descriptor-relative directories need the Node addon")
    def test_hosted_wasm(self):
        for backend in ("wasm", "direct-wasm"):
            with self.subTest(backend=backend):
                self.exercise([*CRANK, "run", "--backend", backend, FIXTURE])

    def test_wasi(self):
        for backend in ("clang", "direct"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                out = Path(folder) / "out"
                subprocess.run([*CRANK, "build", FIXTURE, "-o", out, "--target", "wasm", "--wasi",
                                "--wasm-backend", backend], check=True, timeout=180)
                self.exercise(["node", ROOT / "tools/wasi-run.mjs", "--dir=.::.", out / "module.wasm"])

    @unittest.skipUnless(sys.platform == "linux", "Linux native libc contract")
    def test_linux_requests_errors_and_barrier_order(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "out"
            subprocess.run([*CRANK, "build", FIXTURE, "--target", "native", "-o", out],
                           check=True, timeout=180)
            probe = Path(folder) / "probe.so"
            subprocess.run(["clang", "-shared", "-fPIC", ROOT / "tests/support/fs-writeback.c",
                            "-ldl", "-o", probe], check=True, timeout=60)
            for mode, trace, expected in (
                ("supported", "range data file directory", b"true true"),
                ("unsupported", "range data file directory", b"false false"),
                ("range-only", "range data file directory", b"true false"),
                ("data-only", "range data file directory", b"false true"),
                ("invalid", "range data file directory", b"false false"),
                ("retry", "range range data data file directory", b"true true"),
                ("range-error", "range", None),
                ("data-error", "range data", None),
                ("file-error", "range data file", None),
                ("directory-error", "range data file directory", None),
            ):
                with self.subTest(mode=mode), tempfile.TemporaryDirectory() as work:
                    env = dict(os.environ, LD_PRELOAD=str(probe), CRANK_TEST_SYNC_MODE=mode)
                    run = subprocess.run([out / host_target().program_name], cwd=work, env=env,
                                         capture_output=True, timeout=30)
                    observed = [line[6:] for line in run.stderr.decode().splitlines() if line.startswith("probe ")]
                    self.assertEqual(observed, trace.split(), run.stderr)
                    if expected is None:
                        self.assertEqual(run.returncode, 1, run.stderr)
                        self.assertTrue(run.stdout.rstrip().endswith(b".SyncFailed"), run.stdout)
                    else:
                        self.assertEqual(run.returncode, 0, run.stderr)
                        self.assertEqual(run.stdout.splitlines(), [expected, b"checked"])
                    data = b"head" if mode in ("range-error", "data-error") else b"headtail"
                    self.assertEqual((Path(work) / "log.bin").read_bytes(), data)
