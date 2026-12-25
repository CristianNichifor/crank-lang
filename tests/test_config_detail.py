"""Line and byte-column evidence survives owned input cleanup and typed propagation."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Interpreter
from test_config_program import oracle, vectors
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
MESSAGES = {b"syntax": "invalid configuration syntax", b"duplicate-key": "duplicate key",
            b"invalid-escape": "invalid escape", b"invalid-utf8": "invalid UTF-8"}


def expected(data):
    status, summary = oracle(data)
    if not status:
        return 0, b" ".join(summary.split()[:2]) + b"\n"
    _, kind, _, start, _ = summary.split()
    offset = int(start)
    if kind == b"invalid-utf8":
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as error:
            offset = error.start
        else:
            raise AssertionError(data)
    line = data.count(b"\n", 0, offset) + 1
    column = offset - data.rfind(b"\n", 0, offset)
    return 1, f"line {line} column {column} offset {offset} {MESSAGES[kind]}\n".encode()


class ConfigDetailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ir = checked(ROOT / "examples/config-location.crk")
        inputs = [data for data, _ in vectors()]
        inputs.extend(b"!\r\n#\t" + tail for tail in
                      [b"\xe2", b"\xed\xa0\x80", b"\xf0\x9f\x92", b"\xf4\x90\x80\x80"])
        cls.cases = [(data, *expected(data)) for data in inputs]

    def test_interpreter_and_native(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "native"
            build(self.ir, out, target="native", optimize=True)
            for data, status, message in self.cases:
                with self.subTest(data=data):
                    chunks = []
                    vm = Interpreter(self.ir, lambda line: chunks.append((line + "\n").encode()),
                                     input_reader=lambda limit: data, byte_writer=chunks.append)
                    result = vm.run()
                    self.assertEqual((result, b"".join(chunks), vm.live), (status, message, 0))
                    run = subprocess.run([out / host_target().program_name], input=data,
                                         capture_output=True, timeout=60)
                    self.assertEqual((run.returncode, run.stdout), (status, message), run.stderr)

    def test_reused_wasm_guests(self):
        script = """
            import assert from 'node:assert/strict';
            import {readFileSync as read} from 'node:fs';
            const {instantiate} = await import(process.argv[1]);
            let input, at, chunks;
            const guest = await instantiate(read(process.argv[2]), s => chunks.push(Buffer.from(s)), {
                read(dest) {
                    const n = Math.min(input.length - at, dest.length, 7);
                    dest.set(input.subarray(at, at + n));
                    at += n;
                    return n;
                },
                write(data) { chunks.push(Buffer.from(data)); return 0; }
            });
            for (const [hex, status, message] of JSON.parse(read(0, 'utf8'))) {
                input = Buffer.from(hex, 'hex');
                at = 0;
                chunks = [];
                assert.equal(guest.exports.uni_run(), status, hex);
                assert.equal(at, input.length);
                assert.equal(Buffer.concat(chunks).toString('hex'), message, hex);
            }
        """
        wires = json.dumps([(data.hex(), status, msg.hex()) for data, status, msg in self.cases])
        for engine in ("clang", "direct"):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as folder:
                out = Path(folder) / engine
                if engine == "clang":
                    build(self.ir, out, target="wasm", optimize=True)
                else:
                    build_direct(self.ir, out)
                run = subprocess.run(["node", "--input-type=module", "-e", script,
                                      (ROOT / "runtime/js/wasm-runtime.mjs").as_uri(), out / "module.wasm"],
                                     input=wires, text=True, capture_output=True, timeout=40)
                self.assertEqual(run.returncode, 0, run.stderr)
