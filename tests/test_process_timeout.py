"""Public wait budgets, exactly-once launch and cleanup of a timed-out child."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.native_build import host_target
from crank_lang.interpreter import os_process

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = r'''import "core:byte_builder"
import "core:process"
import "core:host" as host_api

fn rejected(access: ref host_api.ProcessAccess, command: ref process.Command, budget: i32, expected: process.WaitError) -> process.WaitError!bool {
    mut heap = system_allocator()
    mut out = try byte_builder.new(mut heap)
    mut err = try byte_builder.new(mut heap)
    try byte_builder.append_byte(mut out, 65)
    try byte_builder.append_byte(mut err, 66)
    let unexpected = process.run_timeout(access, command, mut out, mut err, 3, budget) catch |why| {
        let output = byte_builder.into_bytes(move out)
        let errors = byte_builder.into_bytes(move err)
        return why == expected and output.len == 1 and output[0] == 65 and errors.len == 1 and errors[0] == 66
    }
    return false
}

fn main(host: Host) -> process.WaitError!void {
    mut heap = system_allocator()
    let missing = try process.command(mut heap, "crank-no-such-child")
    print(try rejected(host.process, missing, 0, process.WaitError.ProgramNotFound))
    mut command = try process.command(mut heap, "PYTHON_EXE")
    try process.add(mut command, "probe.py")
    print(try rejected(host.process, command, -1, process.WaitError.ProcessFailed))
    print(try rejected(host.process, command, 1500, process.WaitError.ProcessTimedOut))
    try process.add(mut command, "finish")
    mut out = try byte_builder.new(mut heap)
    mut err = try byte_builder.new(mut heap)
    let captured = try process.run_timeout(host.process, command, mut out, mut err, 3, 2147483647)
    let output = byte_builder.into_bytes(move out)
    let errors = byte_builder.into_bytes(move err)
    print(captured.status, output.len, errors.len, captured.stdout_truncated, captured.stderr_truncated)
}
'''
CHILD = r'''import os
import sys
import time
with open("launches", "a") as log:
    print(os.getpid(), *sys.argv[1:], file=log)
os.write(1, b"abcd")
os.write(2, b"xyz")
if sys.platform == "linux":
    import stat
    assert all(stat.S_ISFIFO(os.fstat(fd).st_mode) for fd in (1, 2))
    for _ in range(256):
        os.write(1, b"x" * 4096)
        if len(sys.argv) == 1:
            os.write(2, b"y" * 4096)
if len(sys.argv) == 1:
    time.sleep(30)
sys.exit(37)
'''


class TimeoutTests(unittest.TestCase):
    def test_interpreter_zero_wait_still_launches_once_and_transfers_no_handles(self):
        handles = bytearray(b"????????" + bytes(4))
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired([], 0)) as run:
            self.assertEqual(os_process.run(sys.executable.encode("utf-8") + b"\0", handles),
                             os_process.TIMED_OUT)
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs["timeout"], 0)
            for stream in ("stdout", "stderr"):
                self.assertTrue(run.call_args.kwargs[stream].closed)
        self.assertEqual(handles, b"????????" + bytes(4))

    def test_wait_expiry_leaves_builders_intact_and_reaps_only_launch(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            executable = Path(sys.executable)
            (folder / "main.crk").write_text(PROGRAM.replace("PYTHON_EXE", executable.name))
            (folder / "probe.py").write_text(CHILD)
            crank = [sys.executable, ROOT / "crank.py"]
            subprocess.run([*crank, "build", "main.crk", "--target", "native", "-o", "out"],
                           cwd=temp, stdout=subprocess.PIPE, check=True, timeout=120)
            captures = folder / "captures"
            captures.mkdir()
            env = dict(os.environ, PATH=str(executable.parent) + os.pathsep + os.environ["PATH"],
                       TMPDIR=str(captures))
            for backend, command in (("native", [folder / "out" / host_target().program_name]),
                                     ("interpreter", [*crank, "run", "--backend", "interpreter", "main.crk"])):
                with self.subTest(backend=backend):
                    done = subprocess.run(command, cwd=temp, env=env, stdin=subprocess.DEVNULL,
                                          capture_output=True, text=True, timeout=25)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertEqual(done.stdout, "true\ntrue\ntrue\n37 3 3 true false\n")
                    marker = folder / "launches"
                    timed, completed = marker.read_text().splitlines()
                    self.assertTrue(completed.endswith(" finish"))
                    if os.name == "posix":
                        with self.assertRaises(ProcessLookupError):
                            os.kill(int(timed), 0)
                    self.assertEqual(list(captures.iterdir()), [])
                    marker.unlink()

    def test_group_wait_reaps_leader_and_signals_inherited_group(self):
        # The wrapper adopts the grandchild. This lets us verify SIGKILL
        # and reap it ourselves without depending on the machine's init.
        wrapper = r'''
import ctypes, os, signal, subprocess, sys
assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER
subprocess.run(sys.argv[1:], check=True, timeout=15)
with open("groups") as log:
    first, finished = log.read().splitlines()
leader, member = map(int, first.split())
assert leader != int(finished)
assert os.waitpid(member, 0) == (member, signal.SIGKILL)
try:
    os.waitpid(leader, os.WNOHANG)
except ChildProcessError:
    pass
else:
    raise AssertionError("direct child not reaped")
'''
        probe = r'''
import os, sys, time
assert os.getsid(0) == os.getpid() == os.getpgrp()
if len(sys.argv) == 1:
    member = os.fork()
    if not member:
        time.sleep(20)
        os._exit(51)
    with open("groups", "a") as log:
        print(os.getpid(), member, file=log)
    os.write(2, b"x" * 1048576)
    time.sleep(20)
else:
    with open("groups", "a") as log:
        print(os.getpid(), file=log)
    os.write(1, b"abcd")
    os.write(2, b"xyz")
sys.exit(37)
'''
        executable = Path(sys.executable)
        program = PROGRAM.replace("PYTHON_EXE", executable.name).replace("run_timeout", "run_group_timeout")
        linux = sys.platform == "linux"
        if not linux:
            program = program[:program.index("    let missing")] + '''
    mut command = try process.command(mut heap, "PYTHON_EXE")
    try process.add(mut command, "probe.py")
    print(try rejected(host.process, command, 1500, process.WaitError.ProcessFailed))
}
'''.replace("PYTHON_EXE", executable.name)
            probe = 'open("groups", "a").close()'
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "main.crk").write_text(program)
            (folder / "probe.py").write_text(probe)
            env = dict(os.environ, PATH=str(executable.parent) + os.pathsep + os.environ["PATH"])
            crank = [sys.executable, ROOT / "crank.py"]
            subprocess.run([*crank, "build", "main.crk", "--target", "native", "-o", "out"],
                           cwd=temp, capture_output=True, check=True, timeout=120)
            for backend, command in (("native", [folder / "out" / host_target().program_name]),
                                     ("interpreter", [*crank, "run", "--backend", "interpreter", "main.crk"])):
                with self.subTest(backend=backend):
                    if linux:
                        command = [sys.executable, "-c", wrapper, *command]
                    done = subprocess.run(command, cwd=temp, env=env, stdin=subprocess.DEVNULL,
                                          capture_output=True, text=True, timeout=25)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertEqual(done.stdout, "true\ntrue\ntrue\n37 3 3 true false\n" if linux else "true\n")
                    if linux:
                        (folder / "groups").unlink()
                    else:
                        self.assertFalse((folder / "groups").exists())

    @unittest.skipUnless(sys.platform == "linux", "isolated process groups on Linux")
    def test_interrupted_wait_reaps_before_propagating_keyboard_interrupt(self):
        # Isolate the signal from the test runner. For bounded capture the
        # child closes both pipes so we interrupt wait(), not the drain.
        subprocess.run([sys.executable, "-c", r"""
import os, signal, subprocess
from crank_lang.interpreter import os_process

signal.signal(signal.SIGALRM, signal.default_int_handler)
class Interrupted(subprocess.Popen):
    def wait(self, timeout=None):
        if timeout is None:
            return super().wait()
        children.append(self)
        signal.setitimer(signal.ITIMER_REAL, 0.05)
        try:
            return super().wait(timeout)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)

subprocess.Popen = Interrupted
for limit in (3, (1 << 64) - 1):
    children = []
    handles = bytearray(b"????????" + (5000).to_bytes(4, "little") + b"\x01\0\0\0" +
                        limit.to_bytes(8, "little"))
    try:
        os_process.run(b"sh\0-c\0exec sleep 10 >&- 2>&-\0", handles)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("interrupt did not propagate")
    child, = children
    assert handles[:8] == b"????????"
    try:
        os.waitpid(child.pid, os.WNOHANG)
    except ChildProcessError:
        pass
    else:
        raise AssertionError("child not reaped")
"""], cwd=ROOT, timeout=15, check=True)

    def test_group_request_refuses_auto_reap_and_malformed_mode_before_launch(self):
        import signal
        handles = bytearray(b"????????" + bytes(16))
        with patch.object(subprocess, "Popen") as start:
            self.assertEqual(os_process.run(b"unused\0", handles), os_process.FAILED)
            handles[12] = 1
            with patch.object(signal, "getsignal", return_value=signal.SIG_IGN):
                self.assertEqual(os_process.run(b"unused\0", handles), os_process.FAILED)
            start.assert_not_called()
        self.assertEqual(handles[:8], b"????????")

    @unittest.skipUnless(sys.platform == "linux", "isolated process groups on Linux")
    def test_group_wait_never_signals_a_reaped_leader_and_handles_seekable_capture(self):
        def request(limit, timeout):
            return bytearray(b"????????" + timeout.to_bytes(4, "little") + b"\x01\0\0\0" +
                             limit.to_bytes(8, "little"))

        def fail_after_reap(child, *args):
            child.wait(timeout=10)
            raise OSError("late read failure")

        with patch.object(os_process, "_bounded", fail_after_reap), patch.object(os, "killpg") as kill:
            handles = request(1, 1500)
            self.assertEqual(os_process.run(b"true\0", handles), os_process.FAILED)
            kill.assert_not_called()
            self.assertEqual(handles[:8], b"????????")

        def interrupt_after_waitpid(child, *args):
            # Interrupt poll after the kernel reaps but before Popen records the status.
            os.waitpid(child.pid, 0)
            raise KeyboardInterrupt

        with patch.object(os_process, "_bounded", interrupt_after_waitpid), patch.object(os, "killpg") as kill:
            handles = request(1, 1500)
            with self.assertRaises(KeyboardInterrupt):
                os_process.run(b"true\0", handles)
            kill.assert_not_called()
            self.assertEqual(handles[:8], b"????????")

        with patch.object(os, "killpg", wraps=os.killpg) as kill:
            handles = request((1 << 64) - 1, 0)
            self.assertEqual(os_process.run(b"sleep\00030\0", handles), os_process.TIMED_OUT)
            kill.assert_called_once()
            leader, _ = kill.call_args.args
            self.assertGreater(leader, 1)
            with self.assertRaises(ChildProcessError):
                os.waitpid(leader, os.WNOHANG)
            self.assertEqual(handles[:8], b"????????")
