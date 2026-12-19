"""Child process captures on the interpreter, including Windows executable selection."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.interpreter import os_process

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = r'''import "core:byte_builder"
import "core:process"

error Error { include process.Error }

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, "PYTHON_EXE")
    try process.add(mut command, "probe.py")
    try process.add(mut command, "")
    try process.add(mut command, "quoted word")
    try process.add(mut command, "%PATH% & echo")
    try process.add(mut command, "café")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    let status = try process.run(host.process, command, mut output, mut errors)
    let out = byte_builder.into_bytes(move output)
    let err = byte_builder.into_bytes(move errors)
    print(status, out.len, err.len, out[0], out[1], out[2], err[0])
}
'''
CHILD = r'''import sys
assert sys.argv[1:] == ["", "quoted word", "%PATH% & echo", "café"]
sys.stderr.buffer.write(b"E" * 8193)
sys.stdout.buffer.write(b"\x00\x1a\xff")
sys.exit(37)
'''


class ProcessInterpreterTests(unittest.TestCase):
    def test_interpreter_runs_real_child_with_binary_captures(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            executable = Path(sys.executable)
            (folder / "main.crk").write_text(PROGRAM.replace("PYTHON_EXE", executable.name), encoding="utf-8")
            (folder / "probe.py").write_text(CHILD, encoding="utf-8")
            # A file in the working directory must not shadow the PATH entry.
            (folder / executable.name).write_bytes(b"not an executable")
            env = dict(os.environ, PATH=str(executable.parent) + os.pathsep + os.environ["PATH"])
            cmd = [sys.executable, ROOT / "crank.py", "run", "--backend", "interpreter", "main.crk"]
            run = subprocess.run(cmd, cwd=temp, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout.splitlines()[0], "37 3 8193 0 26 255 69")

            (folder / "crank.toml").write_text('[permissions]\nproject = ["output"]\n')
            refused = subprocess.run(cmd, cwd=temp, env=env, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("E410", refused.stderr + refused.stdout)

    def test_windows_path_order_and_explicit_directory(self):
        with patch.object(os_process, "_windows_file", side_effect=[False, True]) as probe:
            result = os_process._windows_executable("tool", r';"C:\My; Tools";D:\bin')
            self.assertEqual(result, r"D:\bin\tool.exe")
            self.assertEqual([call.args[0] for call in probe.call_args_list],
                             [r"C:\My; Tools\tool.exe", r"D:\bin\tool.exe"])
        with patch.object(os_process, "_windows_file", return_value=True) as probe:
            self.assertEqual(os_process._windows_executable(r"C:\tools\run.EXE", r"D:\bin"),
                             r"C:\tools\run.EXE")
            probe.assert_called_once_with(r"C:\tools\run.EXE")
        with self.assertRaises(FileNotFoundError):
            os_process._windows_executable("tool", "")

    def test_windows_rejections_never_spawn(self):
        with (patch.object(os_process, "_WINDOWS", True),
              patch.object(subprocess, "run") as spawn):
            handles = bytearray(b"?" * 8)
            for program in (b"runner.cmd", b"runner.BAT", b'bad"file.exe', b"tool.exe:stream.exe"):
                self.assertEqual(os_process.run(program + b"\0", handles), os_process.FAILED)
            self.assertEqual(os_process.run(b"tool\0\xff\0", handles), os_process.FAILED)
            spawn.assert_not_called()
            self.assertEqual(handles, b"?" * 8)

    def test_windows_resolution_errors_do_not_start_a_child(self):
        handles = bytearray(b"?" * 8)
        with (patch.object(os_process, "_WINDOWS", True),
              patch.object(os_process, "_windows_file", side_effect=[False, PermissionError()]),
              patch.object(subprocess, "run") as spawn):
            self.assertEqual(os_process.run(b"C:\\bin\\x.exe\0", handles), os_process.NOT_FOUND)
            self.assertEqual(os_process.run(b"C:\\bin\\x.exe\0", handles), os_process.PERMISSION_DENIED)
            spawn.assert_not_called()
            self.assertEqual(handles, b"?" * 8)

    def test_windows_utf16_limit_includes_quotes_and_terminator_before_lookup(self):
        handles = bytearray(b"?" * 8)
        with (patch.object(os_process, "_WINDOWS", True),
              patch.object(os_process, "_windows_executable", side_effect=FileNotFoundError) as lookup,
              patch.object(subprocess, "run") as spawn):
            # One program unit, a space, two surrounding quotes, a space
            # inside, and a terminator. Each supplementary scalar adds two.
            exact = "a\0 " + "🦊" * 16380 + "x"
            self.assertEqual(os_process.run((exact + "\0").encode(), handles), os_process.NOT_FOUND)
            self.assertEqual(os_process.run((exact + "x\0").encode(), handles), os_process.FAILED)
            lookup.assert_called_once()
            spawn.assert_not_called()
            self.assertEqual(handles, b"?" * 8)

    def test_windows_large_exit_status_does_not_transfer_captures(self):
        with (patch.object(os_process, "_WINDOWS", True),
              patch.object(os_process, "_windows_file", return_value=True),
              patch.object(subprocess, "run") as run):
            handles = bytearray(b"?" * 8)
            run.return_value.returncode = 0xffffffff
            self.assertEqual(os_process.run(b"C:\\bin\\x.exe\0\0", handles), os_process.FAILED)
            self.assertEqual(handles, b"?" * 8)
            self.assertEqual(run.call_args.args[0], [r"C:\bin\x.exe", ""])
            self.assertEqual(run.call_args.kwargs["executable"], r"C:\bin\x.exe")
            self.assertTrue(run.call_args.kwargs["close_fds"])
            self.assertFalse(run.call_args.kwargs["shell"])
