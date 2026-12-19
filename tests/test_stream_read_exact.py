"""Exact stream reads preserve the number of bytes accepted before EOF or failure."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build as build_clang
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "tests/fixtures/stream-read-exact.crk"
BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")


def command(backend):
    return [sys.executable, ROOT / "crank", "run", "--backend", backend, PROGRAM]


class ExactReadTests(unittest.TestCase):
    def test_live_short_reads_and_partial_eof(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), ThreadPoolExecutor(1) as reader:
                with subprocess.Popen(command(backend), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as child:
                    try:
                        # Empty reads and rights checks must finish without waiting for input.
                        self.assertEqual(reader.submit(child.stdout.readline).result(timeout=30), b"ready\n")
                        child.stdin.write(b"\xff")
                        child.stdin.flush()
                        first = reader.submit(child.stdout.read, 1)
                        with self.assertRaises(TimeoutError):
                            first.result(timeout=0.15)
                        # Complete two blocks and leave two bytes for the final partial read.
                        child.stdin.write(b"\0ab1234xy")
                        child.stdin.flush()
                        self.assertEqual(first.result(timeout=10), b"\xff")
                        self.assertEqual(reader.submit(child.stdout.read, 7).result(timeout=10), b"\0ab1234")
                        child.stdin.close()
                        self.assertEqual(reader.submit(child.stdout.read).result(timeout=10),
                                         b"ExactReadError.UnexpectedEof 2\nxy")
                        self.assertEqual(child.wait(timeout=10), 0, child.stderr.read())
                    finally:
                        # Release the backend process even if the CLI has already exited.
                        if not child.stdin.closed:
                            child.stdin.close()
                        if child.poll() is None:
                            child.kill()

    def test_immediate_eof(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                run = subprocess.run(command(backend), capture_output=True, input=b"", timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, b"ready\nExactReadError.UnexpectedEof 0\n")

    def test_host_failure_preserves_prefix_and_stops_reading(self):
        # The host controls the short-read boundaries and checks every requested length.
        script = """
            import assert from 'node:assert/strict';
            import {readFileSync} from 'node:fs';
            const {instantiate} = await import(process.argv[1]);
            const output = [], lengths = [];
            const guest = await instantiate(readFileSync(process.argv[2]),
                text => output.push(Buffer.from(text)), {
                    read(target) {
                        lengths.push(target.length);
                        if (lengths.length === 1) { target.set([97, 98]); return 2; }
                        if (lengths.length === 2) { target[0] = 99; return 1; }
                        return -1;
                    },
                    write(data) { output.push(Buffer.from(data)); return 0; },
                });
            assert.equal(guest.exports.uni_run(), 0);
            assert.deepEqual(lengths, [4, 2, 1]);
            assert.equal(Buffer.concat(output).toString(), 'ready\\nExactReadError.InputFailed 3\\nabc');
        """
        ir = checked(PROGRAM)
        for engine in ("clang", "direct"):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as temp:
                out = Path(temp)
                if engine == "clang":
                    build_clang(ir, out, target="wasm", optimize=True)
                else:
                    build_direct(ir, out)
                run = subprocess.run(["node", "--input-type=module", "-e", script,
                                      (ROOT / "runtime/js/wasm-runtime.mjs").as_uri(), out / "module.wasm"],
                                     capture_output=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)
