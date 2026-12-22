"""Keep the Crank ABI and Linux transport testable without PostgreSQL or Go."""
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "applications" / "reactor"


class ReactorTests(unittest.TestCase):
    def test_worker(self):
        subprocess.run([sys.executable, ROOT / "crank.py", "test", APP / "worker.crk",
                        "--backend", "all"], cwd=ROOT, timeout=180, check=True)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("cc"), "Linux epoll and cc")
    def test_transport(self):
        subprocess.run([sys.executable, APP / "transport" / "test_server.py"],
                       cwd=ROOT, timeout=120, check=True)
