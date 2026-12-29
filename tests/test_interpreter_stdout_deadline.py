"""Public interpreter and native runs with a full, exclusively written stdout pipe."""
import os
import select
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/stdout-token-deadline.crk"


@unittest.skipUnless(sys.platform == "linux", "Linux stdout pipe deadline")
class StdoutDeadlineTests(unittest.TestCase):
    def check_full_pipe(self, command):
        import fcntl

        rd, wr = os.pipe()
        with os.fdopen(rd, "rb", buffering=0) as reader, os.fdopen(wr, "wb", buffering=0) as writer:
            full = b"p" * fcntl.fcntl(wr, fcntl.F_GETPIPE_SZ)
            os.set_blocking(wr, False)
            self.assertEqual(writer.write(full), len(full))
            os.set_blocking(wr, True)
            flags = fcntl.fcntl(wr, fcntl.F_GETFL)
            # Hold the read end open without draining. run kills and reaps
            # the child on timeout, including on a blocking regression.
            result = subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=writer, stderr=subprocess.PIPE,
                                    timeout=30)
            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertEqual(fcntl.fcntl(wr, fcntl.F_GETFL), flags)
            writer.close()
            os.set_blocking(rd, False)
            self.assertEqual(reader.read(), full)
            self.assertEqual(reader.read(1), b"")

    def test_full_pipe_expires_without_accepting_output_or_changing_flags(self):
        self.check_full_pipe([sys.executable, ROOT / "crank", "run", "--backend", "interpreter", FIXTURE])

    def require_glibc(self):
        if "CS_GNU_LIBC_VERSION" not in os.confstr_names or not os.confstr("CS_GNU_LIBC_VERSION"):
            self.skipTest("native stdout deadlines require glibc")

    def test_native_full_pipe_and_successful_transfer(self):
        self.require_glibc()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / "out"
            source = root / "main.crk"
            source.write_bytes(FIXTURE.read_bytes())
            built = subprocess.run([sys.executable, ROOT / "crank", "build", source, "--target", "native",
                                    "--native-artifact", "exe", "-o", out], cwd=root, capture_output=True, timeout=120)
            self.assertEqual(built.returncode, 0, built.stderr)
            self.check_full_pipe([out / "program"])
            result = subprocess.run([out / "program"], capture_output=True, timeout=10)
            self.assertEqual((result.returncode, result.stdout), (3, b"x"), result.stderr)

    def test_native_pending_output_and_retry_order(self):
        self.require_glibc()
        with tempfile.TemporaryDirectory() as folder:
            probe = Path(folder) / "probe"
            subprocess.run(["clang", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                            "-I", ROOT / "runtime/c", ROOT / "tests/support/stdout-deadline.c", "-o", probe],
                           check=True, timeout=30)
            result = subprocess.run([probe], capture_output=True, check=True, timeout=10)
            self.assertEqual(result.stdout, b"beforex" + bytes(select.PIPE_BUF + 1) + b"yz")
