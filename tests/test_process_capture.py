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
            assert(why == process.Error.Failed)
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
