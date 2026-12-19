"""Public core:process capture behavior on each native host and the interpreter."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target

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
sys.stderr.buffer.write(b"E" * 4097)
sys.stdout.buffer.write(b"\x00\x1a\xff")
sys.exit(37)
'''
EXPECTED = """37 1 0 true true
37 4 3 false true
37 4 4096 false true
37 4 4097 false false
"""


class CaptureTests(unittest.TestCase):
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
