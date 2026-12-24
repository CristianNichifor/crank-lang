"""os.args / os.env: interpreter, native, Clang Wasm, Direct Wasm and --wasi agree."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from check_wasi import wasi_command  # noqa: E402

PROGRAM = """import "core:host" as core_host
import "base:mem"
import "core:io"
error Error { include Failure, include mem.ArenaError, include io.Error }
fn unset() -> core_host.Error!Buffer(u8) { fail core_host.Error.VariableNotSet }
fn show(host: ref core_host.Host) -> Error!void using IO {
    mut system = system_allocator()
    let args = try os.args(host, mut system)
    print("args", args.len)
    try io.write_all(args)
    mut space = try arena(mut system, 256)
    let value = try os.env(host, mut space, "UNI_OS_TEST")
    print("env", value.len)
    try io.write_all(value)
    print("")
    let key = [3]u8 {85, 78, 73}
    if os.env(host, mut system, key) == unset() { print("missing") }
    // A name cannot extend through the separator into a value containing '='.
    assert(os.env(host, mut system, "UNI_OS_PAIR=p") == unset())
    let bom = [6]u8 {239, 187, 191, 65, 66, 67}
    let invalid = [4]u8 {255, 85, 78, 73}
    assert(os.env(host, mut system, bom) == unset())
    assert(os.env(host, mut system, invalid) == unset())
    print("typed", try typed(host, "UNI_OS_TEST"))
    let length = typed(host, key) catch |e| {
        print(error_name(e))
        return
    }
    return
}
error Failure { Own, include core_host.Error }
// A try of either query gives the variant of its message, and a stored result holds it.
fn typed(host: ref core_host.Host, name: []u8) -> Failure!usize {
    mut system = system_allocator()
    let args = try os.args(host, mut system)
    let value = try os.env(host, mut system, name)
    let stored_args = os.args(host, mut system)
    let stored_value = os.env(host, mut system, name)
    let again = try move stored_args
    let same = try move stored_value
    assert_equal(again.len, args.len)
    assert_equal(same.len, value.len)
    let missing = os.env(host, mut system, "UNI_OS_TEST_MISSING")
    let none = move missing catch |e| {
        assert(e == core_host.Error.VariableNotSet)
        return value.len
    }
    return none.len
}
fn main(host: core_host.Host) -> Error!void {
    with IO = core_host.stdio(host) { try show(host) }
    assert_equal(live_allocations(), 0)
    return
}
"""
ARGS = ("a", "b c", "", "\U0001f34e")
VALUE = b"h\xc3\xa9llo".decode()
ENV = (("UNI_OS_TEST", VALUE), ("UNI_OS_PAIR", "p=q"))
EXPECTED = b"args 12\na\x00b c\x00\x00\xf0\x9f\x8d\x8e\x00env 6\nh\xc3\xa9llo\nmissing\ntyped 6\nFailure.VariableNotSet\n"
# The env-import runner collects text and byte output in program order.
ENV_RUNNER = """
import {instantiate} from %s;
import {readFileSync} from 'node:fs';
const [path, env, ...args] = process.argv.slice(1);
const out = [];
const instance = await instantiate(readFileSync(path), text => out.push(Buffer.from(text)),
  {args, env: JSON.parse(env), write: view => { out.push(Buffer.from(view)); return 0; }});
const status = instance.exports.uni_run();
process.stdout.write(Buffer.concat(out));
process.exitCode = status;
"""


RACE_PROGRAM = """
import "core:host" as core_host
import "core:io"
import "base:mem"
error Failure { include core_host.Error, include mem.ArenaError }
fn failed() -> Failure!void { fail Failure.HostQueryFailed }
fn show(host: ref core_host.Host) -> Failure!void using IO {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let value = try os.env(host, mut space, "RACE")
    io.write_all(value) catch assert(false)
    print("")
    return
}
fn main(host: core_host.Host) -> Failure!void {
    with IO = core_host.stdio(host) {
        if show(host) == failed() { print("host query failed") }
    }
    assert_equal(live_allocations(), 0)
    return
}
"""
# The env value is read once to size and once to fill; answers comes from a list
# (the last repeats) or, with "grow", lengthens on every read.
RACE_RUNNER = """
import {instantiate} from %s;
import {readFileSync} from 'node:fs';
const [path, mode] = process.argv.slice(1);
const answers = ['ab', 'abc'];
let reads = 0;
const env = {};
Object.defineProperty(env, 'RACE', {enumerable: true, get() {
  reads += 1;
  return mode === 'grow' ? 'x'.repeat(reads) : answers[Math.min(reads - 1, answers.length - 1)];
}});
const out = [];
const instance = await instantiate(readFileSync(path), text => out.push(Buffer.from(text)),
  {env, write: view => { out.push(Buffer.from(view)); return 0; }});
const status = instance.exports.uni_run();
process.stdout.write(Buffer.concat(out));
process.exitCode = status;
"""


def build(source, out, *extra):
    return subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "-o", str(out), *extra],
                          capture_output=True, text=True, timeout=300)


class OsHost(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.scratch.name)
        cls.source = cls.dir / "os.crk"
        cls.source.write_text(PROGRAM)

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    def test_interpreter(self):
        env = {**os.environ, **dict(ENV)}
        result = subprocess.run([sys.executable, str(ROOT / "crank"), "run", str(self.source)],
                                capture_output=True, env=env, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith(b"args 0\nenv 6\nh\xc3\xa9llo\nmissing\ntyped 6\nFailure.VariableNotSet\n"), result.stdout)

    def test_crank_run_hands_on_the_arguments(self):
        source = self.dir / "args.crk"
        source.write_text('import "core:host" as core_host\nimport "core:io"\nerror Error { include core_host.Error, include io.Error }\n'
                          "fn main(host: core_host.Host) -> Error!void {\n    mut system = system_allocator()\n"
                          "    let args = try os.args(host, mut system)\n    return try io.write_stream(host.stdout, args)\n}\n")
        for backend in ("interpreter", "native", "wasm", "direct-wasm"):
            for words, expected in (((), b""), (("--",), b""), (("--", "--json", "--", "b c", "", VALUE), f"--json\0--\0b c\0\0{VALUE}\0".encode())):
                with self.subTest(backend=backend, words=words):
                    run = subprocess.run([sys.executable, str(ROOT / "crank"), "run", str(source), "--backend", backend, *words],
                                         capture_output=True, timeout=120)
                    self.assertEqual((run.returncode, run.stdout), (0, expected), run.stderr)

    def test_bytes_until_gives_each_argument(self):
        source = self.dir / "words.crk"
        source.write_text('import "core:bytes"\nimport "core:host" as core_host\nimport "core:io"\nerror Error { include core_host.Error, include io.Error }\n'
                          "fn main(host: core_host.Host) -> Error!void {\n    mut system = system_allocator()\n"
                          "    let args = try os.args(host, mut system)\n    mut start: usize = 0\n    while start < args.len {\n"
                          "        let word = bytes.until(args, 0, start)\n        start += word.len + 1\n"
                          '        try io.write_stream(host.stdout, "<")\n        try io.write_stream(host.stdout, word)\n'
                          '        try io.write_stream(host.stdout, ">")\n    }\n}\n')
        for backend in ("interpreter", "native", "wasm", "direct-wasm"):
            for words in ((), ("",), ("", ""), ("one",), ("", "a b", "", VALUE, "\U0001f34e", "")):
                with self.subTest(backend=backend, words=words):
                    run = subprocess.run([sys.executable, str(ROOT / "crank"), "run", str(source), "--backend", backend, "--", *words],
                                         capture_output=True, timeout=120)
                    self.assertEqual((run.returncode, run.stdout), (0, "".join(f"<{word}>" for word in words).encode()), run.stderr)

    def test_native(self):
        result = build(self.source, self.dir / "native", "--target", "native")
        self.assertEqual(result.returncode, 0, result.stderr)
        executable = "program.exe" if sys.platform == "win32" else "program"
        run = subprocess.run([str(self.dir / "native" / executable), *ARGS], capture_output=True,
                             env={**os.environ, **dict(ENV)})
        self.assertEqual((run.returncode, run.stdout), (0, EXPECTED))

    def test_wasm_env_imports(self):
        for backend in ("clang", "direct"):
            with self.subTest(backend=backend):
                out = self.dir / backend
                result = build(self.source, out, "--target", "wasm", "--wasm-backend", backend)
                self.assertEqual(result.returncode, 0, result.stderr)
                runner = ENV_RUNNER % json.dumps((ROOT / "runtime/js/wasm-runtime.mjs").as_uri())
                run = subprocess.run(["node", "--input-type=module", "-e", runner, str(out / "module.wasm"),
                                      json.dumps({**dict(ENV), "ABC": "wrong", "\ufffdUNI": "wrong"}), *ARGS], capture_output=True)
                self.assertEqual((run.returncode, run.stdout), (0, EXPECTED), run.stderr)

    def test_wasm_host_answer_change_is_resized(self):
        source = self.dir / "race.crk"
        source.write_text(RACE_PROGRAM)
        runner = RACE_RUNNER % json.dumps((ROOT / "runtime/js/wasm-runtime.mjs").as_uri())
        for backend in ("clang", "direct"):
            out = self.dir / f"race-{backend}"
            result = build(source, out, "--target", "wasm", "--wasm-backend", backend)
            self.assertEqual(result.returncode, 0, result.stderr)
            for mode, expected in (("settle", b"abc\n"), ("grow", b"host query failed\n")):
                with self.subTest(backend=backend, mode=mode):
                    run = subprocess.run(["node", "--input-type=module", "-e", runner, str(out / "module.wasm"), mode],
                                         capture_output=True)
                    self.assertEqual((run.returncode, run.stdout), (0, expected), run.stderr)

    def test_wasi(self):
        for backend in ("clang", "direct"):
            with self.subTest(backend=backend):
                out = self.dir / ("wasi-" + backend)
                result = build(self.source, out, "--target", "wasm", "--wasi", "--wasm-backend", backend)
                self.assertEqual(result.returncode, 0, result.stderr)
                run = subprocess.run(wasi_command(out / "module.wasm", ARGS, ENV), capture_output=True)
                self.assertEqual((run.returncode, run.stdout), (0, EXPECTED), run.stderr)

    def test_requires_host_capability(self):
        source = self.dir / "nohost.crk"
        source.write_text("import \"core:host\" as core_host\nerror Error { include core_host.Error }\nfn main() -> Error!void {\n    mut system = system_allocator()\n    let a = try os.args(1, mut system)\n    return\n}\n")
        result = subprocess.run([sys.executable, str(ROOT / "crank"), "check", str(source)],
                                capture_output=True, text=True, timeout=120)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E140", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
