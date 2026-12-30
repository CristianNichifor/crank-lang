"""Synthetic children exercise concurrent pipeline I/O and cleanup."""
from pathlib import Path
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from crank_lang.interpreter import os_process

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''import "core:byte_builder"
import "core:process"

fn main(host: Host) -> process.WaitError!void {
    mut heap = system_allocator()
    mut first = try process.command(mut heap, "PYTHON")
    try process.add(mut first, "child.py")
    mut second = try process.command(mut heap, "PYTHON")
    try process.add(mut second, "child.py")
    try process.add(mut second, "second")
    mut out = try byte_builder.new(mut heap)
    mut err = try byte_builder.new(mut heap)
    let input = try buffer.fill(mut heap, 524288, 65 as u8)
    let result = try process.pipeline_timeout(host.process, first, second, input, mut out, mut err, 3, 10000)
    print(result.first_status, result.second_status, result.stdout_truncated, result.stderr_truncated)
    try process.add(mut second, "stop")
    try process.add(mut first, "stop")
    let early = try process.pipeline_timeout(host.process, first, second, input, mut out, mut err, 0, 10000)
    print(early.first_status, early.second_status, early.stdout_truncated, early.stderr_truncated)
    try process.add(mut first, "sleep")
    try process.add(mut second, "sleep")
    let missing = try process.command(mut heap, "./missing")
    let absent = process.pipeline_timeout(host.process, first, missing, "", mut out, mut err, 3, 10000) catch |why| {
        print(why == process.WaitError.ProgramNotFound)
        let late = process.pipeline_timeout(host.process, first, second, "", mut out, mut err, 3, 1500) catch |reason| {
            let output = byte_builder.into_bytes(move out)
            let errors = byte_builder.into_bytes(move err)
            print(reason == process.WaitError.ProcessTimedOut, output.len, errors.len, output[0], output[2])
            return
        }
        return
    }
}
'''
CHILD = '''import os, sys, time
if sys.argv[-1] == "sleep":
    with open("pids", "a") as log:
        print(os.getpid(), file=log)
    os.write(2, b"late")
    time.sleep(60)
elif sys.argv[-1] == "stop":
    if len(sys.argv) == 3:
        sys.exit(5)
    try:
        for i in range(1024):
            os.write(1, b"x" * 4096)
    except BrokenPipeError:
        sys.exit(4)
    sys.exit(99)
else:
    os.write(2, b"z" * 524288)
    data = sys.stdin.buffer.read()
    if len(sys.argv) == 1:
        assert data == b"A" * 524288
        sys.stdout.buffer.write(data.lower())
        sys.exit(7)
    assert data == b"a" * 524288
    sys.stdout.buffer.write(b"abc" + data)
    sys.exit(9)
'''


class PipelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        (self.folder / "main.crk").write_text(PROGRAM.replace("PYTHON", Path(sys.executable).name))
        (self.folder / "child.py").write_text(CHILD)

    def crank(self, *args):
        env = dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
        return subprocess.run([sys.executable, ROOT / "crank.py", *args, "main.crk"],
                              cwd=self.folder, capture_output=True, timeout=60, text=True, env=env)

    def test_denied(self):
        (self.folder / "crank.toml").write_text('[permissions]\nproject = ["output"]\n')
        done = self.crank("check", "--unlocked")
        self.assertIn("E410", done.stdout + done.stderr)

    def test_unsupported_hosts_fail_before_launch(self):
        for platform in ("darwin", "win32"):
            handles = bytearray(b"????????") + (1000).to_bytes(4, "little") + (3).to_bytes(8, "little")
            before = bytes(handles)
            with self.subTest(platform=platform), patch.object(sys, "platform", platform), \
                    patch.object(subprocess, "Popen") as launch:
                self.assertEqual(os_process.pipeline(b"one\0", b"two\0", b"", handles), os_process.FAILED)
                launch.assert_not_called()
                self.assertEqual(handles, before)

    @unittest.skipUnless(sys.platform == "linux", "Linux pipelines")
    def test_second_stage_can_wait_for_first_pid_to_disappear(self):
        # Both capture streams reach EOF immediately. The second stage only
        # exits once polling the first stage has reaped it.
        first, second = Mock(), Mock()
        first.poll.return_value = 7
        second.poll.side_effect = lambda: 0 if first.poll.called else None
        stdout, stderr = socket.socketpair()
        with stdout, stderr, patch("time.monotonic", side_effect=range(4)):
            stdout.shutdown(socket.SHUT_WR)
            stderr.shutdown(socket.SHUT_WR)
            second.stdout = stdout
            os_process._bounded(second, None, None, 3, 2, first=first, stderr=stderr.fileno())
        self.assertTrue(first.poll.called)

    @unittest.skipUnless(sys.platform == "linux", "Linux pipelines")
    def test_short_writes_and_exact_limit(self):
        class ShortWriter(socket.socket):
            def send(self, data, *args):
                return super().send(data[:17], *args)

        pair = socket.socketpair

        def short_pair():
            reader, writer = pair()
            return reader, ShortWriter(fileno=writer.detach())

        python = os.fsencode(sys.executable) + b"\0-c\0"
        copy = python + b"import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())\0"
        data = bytes(range(256)) * 32
        handles = bytearray(8) + (10000).to_bytes(4, "little") + len(data).to_bytes(8, "little")
        with patch.object(socket, "socketpair", short_pair):
            self.assertEqual(os_process.pipeline(copy, copy, data, handles), 0)
        with os.fdopen(int.from_bytes(handles[:4], "little"), "rb") as out, \
                os.fdopen(int.from_bytes(handles[4:8], "little"), "rb") as err:
            self.assertEqual(out.read(), data)
            self.assertEqual(err.read(), b"")

    @unittest.skipUnless(sys.platform == "linux", "Linux pipelines")
    def test_pipeline(self):
        for backend in ("native", "interpreter"):
            with self.subTest(backend=backend):
                pids = self.folder / "pids"
                pids.unlink(missing_ok=True)
                done = self.crank("run", "--backend", backend)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stdout, "7 9 true true\n4 5 false false\ntrue\ntrue 3 3 97 99\n")
                children = pids.read_text().splitlines()
                self.assertGreaterEqual(len(children), 2)
                for pid in children:
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int(pid), 0)
