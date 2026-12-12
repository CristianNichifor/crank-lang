"""Per-child RSS isolation and stream/status preservation."""
import os
import re
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.tooling.benchmark_rss import METHOD, prepare_collector, run_with_peak_rss


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux wait4 required")
class BenchmarkRssTests(unittest.TestCase):
    def python(self, source, **kwargs):
        return run_with_peak_rss([sys.executable, "-I", "-S", "-c", source], **kwargs)

    def test_small_large_small_have_independent_peak_rss(self):
        source = "import sys; data=bytearray(int(sys.argv[1])); data[::4096]=b'x'*len(data[::4096]); print(len(data))"
        def measure(size):
            return run_with_peak_rss([sys.executable, "-I", "-S", "-c", source, str(size)])
        small = measure(1024 * 1024)
        large = measure(80 * 1024 * 1024)
        again = measure(1024 * 1024)
        for result in (small, large, again):
            result.check_returncode()
            self.assertEqual(result.method, METHOD)
            self.assertGreater(result.peak_rss_kib, 0)
        self.assertGreater(large.peak_rss_kib, small.peak_rss_kib + 48 * 1024)
        self.assertGreater(large.peak_rss_kib, again.peak_rss_kib + 48 * 1024)
        self.assertLess(abs(small.peak_rss_kib - again.peak_rss_kib), 24 * 1024)

    def test_native_image_avoids_driver_and_python_supervisor_floor(self):
        # Touch a large driver allocation; it must not become the target's peak.
        retained = bytearray(64 * 1024 * 1024)
        retained[::4096] = b'x' * len(retained[::4096])
        result = run_with_peak_rss(["/bin/cat", "/proc/self/status"])
        result.check_returncode()
        own_peak = int(re.search(rb"VmHWM:\s+(\d+)", result.stdout).group(1))
        self.assertGreaterEqual(result.peak_rss_kib, 0)
        self.assertLess(abs(result.peak_rss_kib - own_peak), 4 * 1024)
        tiny = run_with_peak_rss(["/bin/true"])
        self.assertEqual(tiny.returncode, 0)
        self.assertGreaterEqual(tiny.peak_rss_kib, 0)
        self.assertLess(tiny.peak_rss_kib, 8 * 1024)
        self.assertEqual(retained[0], ord('x'))

    def test_collector_provenance_and_cache(self):
        first = prepare_collector()
        self.assertEqual(first, prepare_collector())
        self.assertEqual(first["method"], METHOD)
        for kind in ("source", "binary"):
            self.assertEqual(hashlib.sha256(Path(first[kind]).read_bytes()).hexdigest(),
                             first[kind + "_sha256"])
        self.assertIn("clang", first["compiler_version"].lower())

    def test_binary_streams_failure_cwd_and_env(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "marker").write_bytes(b"cwd")
            result = self.python("import os,sys; data=sys.stdin.buffer.read(); "
                                 "sys.stdout.buffer.write(data+open('marker','rb').read()+os.environ['RSS_MARKER'].encode()); "
                                 "sys.stderr.buffer.write(b'err\\x00'); sys.exit(7)",
                                 input=b"in\x00", cwd=directory, env={"RSS_MARKER": "env"})
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, b"in\x00cwdenv")
        self.assertEqual(result.stderr, b"err\x00")
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            result.check_returncode()
        self.assertEqual(caught.exception.output, result.stdout)

    def test_large_stdout_and_stderr_do_not_deadlock(self):
        result = self.python("import sys; sys.stdout.buffer.write(b'a'*2000000); sys.stderr.buffer.write(b'b'*2000000)", timeout=10)
        self.assertEqual((result.returncode, len(result.stdout), len(result.stderr)), (0, 2000000, 2000000))

    def test_signal_status(self):
        result = self.python("import os,signal; os.kill(os.getpid(),signal.SIGTERM)")
        self.assertEqual(result.returncode, -15)

    def test_timeout_preserves_output(self):
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            self.python("import sys,time; print('started',flush=True); print('error',file=sys.stderr,flush=True); time.sleep(30)", timeout=1)
        self.assertEqual(caught.exception.output, b"started\n")
        self.assertEqual(caught.exception.stderr, b"error\n")

    def test_missing_executable(self):
        with self.assertRaises(FileNotFoundError):
            run_with_peak_rss(["/nonexistent/benchmark-rss-target"])


if __name__ == "__main__":
    unittest.main()
