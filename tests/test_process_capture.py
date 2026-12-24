"""Public core:process capture behavior on each native host and the interpreter."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.native_build import host_target
from crank_lang.interpreter import os_process
from crank_lang.interpreter.runtime import Interpreter
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = r'''import "core:byte_builder"
import "core:process"

fn main(host: Host) -> process.Error!void {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, "PYTHON_EXE")
    try process.add(mut command, "probe.py")
    try process.add(mut command, "")
    try process.add(mut command, "literal %PATH% & café")
    for limit in [4]usize { 0, 3, 4096, 4097 } {
        mut out = try byte_builder.new(mut heap)
        mut err = try byte_builder.new(mut heap)
        try byte_builder.append_byte(mut out, 33)
        let captured = process.run_limited(host.process, command, mut out, mut err, limit) catch |why| {
            assert(why == process.Error.ProcessFailed)
            assert_equal(byte_builder.len(mut out), 1)
            assert_equal(byte_builder.len(mut err), 0)
            print("capture failed")
            return
        }
        let output = byte_builder.into_bytes(move out)
        let errors = byte_builder.into_bytes(move err)
        assert_equal(output[0], 33)
        if limit > 0 {
            assert_equal(output[1], 0)
            assert_equal(output[2], 26)
            assert_equal(output[3], 255)
            assert_equal(errors[0], 69)
            if limit == 4097 { assert_equal(errors[4096], 70) }
        }
        print(captured.status, output.len, errors.len, captured.stdout_truncated, captured.stderr_truncated)
    }
}
'''
CHILD = r'''from pathlib import Path
import sys
assert sys.argv[1:] == ["", "literal %PATH% & café"]
if sys.platform == "linux":
    import os, stat
    assert all(stat.S_ISFIFO(os.fstat(fd).st_mode) for fd in (1, 2))
with Path("launches").open("ab") as log:
    log.write(b"x")
sys.stderr.buffer.write(b"E" * 4096 + b"F")
sys.stdout.buffer.write(b"\x00\x1a\xff")
sys.exit(37)
'''
EXPECTED = """37 1 0 true true
37 4 3 false true
37 4 4096 false true
37 4 4097 false false
"""


class CaptureTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux bounded capture")
    def test_file_size_limit_is_a_capture_failure_even_with_default_sigxfsz(self):
        subprocess.run([sys.executable, "-c", r"""
import os
import resource
import signal
import tempfile
from crank_lang.interpreter import os_process

with tempfile.TemporaryDirectory() as folder:
    os.chdir(folder)
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
    signals = {signal.SIGXFSZ}
    signal.pthread_sigmask(signal.SIG_UNBLOCK, signals)
    resource.setrlimit(resource.RLIMIT_FSIZE, (8, 8))
    for blocked in (False, True):
        if blocked:
            signal.pthread_sigmask(signal.SIG_BLOCK, signals)
            signal.raise_signal(signal.SIGXFSZ)
        handles = bytearray(b"????????") + (16).to_bytes(8, "little")
        words = b'sh\0-c\0printf x >> attempts; printf abcdefghi >&2; exec sleep 30\0'
        assert os_process.run(words, handles) == os_process.FAILED
        assert handles[:8] == b"????????"
        assert signal.getsignal(signal.SIGXFSZ) == signal.SIG_DFL
        assert (signal.SIGXFSZ in signal.pthread_sigmask(signal.SIG_BLOCK, set())) == blocked
        assert (signal.SIGXFSZ in signal.sigpending()) == blocked
        assert os.stat("attempts").st_size == 1
        os.unlink("attempts")
        try:
            os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            pass
        else:
            raise AssertionError("child not reaped")
"""], cwd=ROOT, check=True, timeout=10)

    @unittest.skipUnless(sys.platform == "linux", "Linux bounded capture")
    def test_limit_caps_both_files_and_discards_excess_without_blocking(self):
        child = b"""import os, threading
def flood(fd):
    for _ in range(256):
        assert os.write(fd, bytes([fd]) * 4096) == 4096
thread = threading.Thread(target=flood, args=(1,))
thread.start()
flood(2)
thread.join()
"""
        for limit in (0, 3, 4096, (1 << 63) + 1):
            handles = bytearray(8) + (10000).to_bytes(4, "little") + limit.to_bytes(8, "little")
            command = os.fsencode(sys.executable) + b"\0-c\0" + child + b"\0"
            self.assertEqual(os_process.run(command, handles), 0)
            for i in range(2):
                fd = int.from_bytes(handles[4*i:4*i+4], "little")
                try:
                    size = min(limit + 1, 1 << 20)
                    self.assertEqual(os.fstat(fd).st_size, size)
                    self.assertEqual(os.read(fd, size), bytes([i + 1]) * size)
                finally:
                    os.close(fd)

    @unittest.skipUnless(sys.platform == "linux", "Linux bounded capture")
    def test_failed_write_reaps_and_does_not_retry(self):
        handles = bytearray(b"????????") + (3).to_bytes(8, "little")
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "log"
            command = b"sh\0-c\0echo $$ >> \"$1\"; printf abc >&2; exec sleep 30\0sh\0" + os.fsencode(log) + b"\0"
            with patch.object(os, "write", side_effect=OSError("disk full")):
                self.assertEqual(os_process.run(command, handles), os_process.FAILED)
            self.assertEqual(handles[:8], b"????????")
            pid, = log.read_text().splitlines()
            with self.assertRaises(ChildProcessError):
                os.waitpid(int(pid), os.WNOHANG)

    def test_reads_at_most_the_limit_and_one_byte_per_stream(self):
        def capture(words, handles):
            handles[:] = (41).to_bytes(4, "little") + (42).to_bytes(4, "little")
            pending.update({41: b"\x00\x1a\xff", 42: b"E" * 4096 + b"F"})
            return 37

        def read(handle, size):
            prefix, pending[handle] = pending[handle][:size], pending[handle][size:]
            return prefix

        pending = {}
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "main.crk"
            source.write_text(PROGRAM, encoding="utf-8")
            lines = []
            vm = Interpreter(checked(source), lines.append)
            with (patch.object(os_process, "run", capture),
                  patch.object(os, "read", side_effect=read) as reads,
                  patch.object(os, "close")):
                vm.run()

        self.assertEqual(lines, EXPECTED.splitlines())
        self.assertEqual([call.args for call in reads.call_args_list], [
            (41, 1), (42, 1),                            # No retained bytes
            (41, 4), (41, 1), (42, 4),                   # Exact stdout fit
            (41, 4096), (41, 4094), (42, 4096), (42, 1),  # Exact chunk boundary
            (41, 4096), (41, 4095), (42, 4096), (42, 2), (42, 1),
        ])

    def test_limit_applies_to_each_new_prefix_and_capture_failure_never_launches(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            executable = Path(sys.executable)
            (folder / "main.crk").write_text(PROGRAM.replace("PYTHON_EXE", executable.name), encoding="utf-8")
            (folder / "probe.py").write_text(CHILD, encoding="utf-8")
            manifest = folder / "crank.toml"
            denied = '[permissions]\nproject = ["output"]\n'
            manifest.write_text(denied)
            crank = [sys.executable, ROOT / "crank.py"]
            refused = subprocess.run([*crank, "check", "main.crk"], cwd=temp, capture_output=True, timeout=60)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn(b"E410", refused.stdout + refused.stderr)
            manifest.write_text('[permissions]\nproject = ["output", "process"]\n')
            subprocess.run([*crank, "build", "main.crk", "--target", "native", "-o", "out"],
                           cwd=temp, capture_output=True, check=True, timeout=120)
            captures = folder / "captures"
            captures.mkdir()
            env = dict(os.environ, PATH=str(executable.parent) + os.pathsep + os.environ["PATH"])
            marker = folder / "launches"
            for backend, command in (("native", [folder / "out" / host_target().program_name]),
                                     ("interpreter", [*crank, "run", "--backend", "interpreter", "main.crk"])):
                with self.subTest(backend=backend):
                    for directory, expected in ((folder / "missing", "capture failed\n"), (captures, EXPECTED)):
                        done = subprocess.run(command, cwd=temp, env=dict(env, TMPDIR=str(directory)),
                                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
                        self.assertEqual(done.returncode, 0, done.stderr)
                        self.assertEqual(done.stdout, expected)
                        self.assertEqual(list(captures.iterdir()), [])
                        if directory == captures:
                            self.assertEqual(marker.read_bytes(), b"xxxx")
                            marker.unlink()
                        else:
                            self.assertFalse(marker.exists())
