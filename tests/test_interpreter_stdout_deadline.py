"""Public interpreter CLI with a full, exclusively written stdout pipe."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/stdout-token-deadline.crk"


@unittest.skipUnless(sys.platform == "linux", "Linux stdout pipe deadline")
class InterpreterStdoutDeadlineTests(unittest.TestCase):
    def test_full_pipe_expires_without_accepting_output_or_changing_flags(self):
        import fcntl

        rd, wr = os.pipe()
        with os.fdopen(rd, "rb", buffering=0) as reader, os.fdopen(wr, "wb", buffering=0) as writer:
            full = b"p" * fcntl.fcntl(wr, fcntl.F_GETPIPE_SZ)
            os.set_blocking(wr, False)
            self.assertEqual(writer.write(full), len(full))
            os.set_blocking(wr, True)
            flags = fcntl.fcntl(wr, fcntl.F_GETFL)
            # Hold the read end open without draining. run kills and reaps
            # the interpreter on timeout, including on a blocking regression.
            result = subprocess.run([sys.executable, ROOT / "crank", "run", "--backend", "interpreter", FIXTURE],
                                    cwd=ROOT, stdin=subprocess.DEVNULL, stdout=writer, stderr=subprocess.PIPE,
                                    timeout=30)
            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertEqual(fcntl.fcntl(wr, fcntl.F_GETFL), flags)
            writer.close()
            os.set_blocking(rd, False)
            self.assertEqual(reader.read(), full)
            self.assertEqual(reader.read(1), b"")
