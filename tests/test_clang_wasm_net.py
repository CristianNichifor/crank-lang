"""Clang Wasm imports only the connected-stream operations used by the guest."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.shared.wasi_target import wasm_imports
from tools.checks.conformance import checked


GUEST = Path(__file__).parent / "fixtures" / "stream-net.crk"


class ClangWasmNetworkTests(unittest.TestCase):
    def test_imports_follow_reachable_operations_in_reused_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "build"
            path = Path(tmp) / "main.crk"
            for body, names in [
                ("let conn = try net.take(move host)\n    net.discard(move conn)", {"net_take", "net_close"}),
                ("", set()),
            ]:
                with self.subTest(body=body):
                    path.write_text('import "core:net"\nfn main(host: Host) -> net.Error!void {\n    ' + body + '\n}\n')
                    build(checked(path), out, target="wasm", optimize=True)
                    imports = wasm_imports((out / "module.wasm").read_bytes())
                    self.assertEqual({name for module, name in imports if name.startswith("net_")}, names)
                    self.assertTrue(all(module == "env" for module, name in imports))
                    self.assertNotIn(("env", "monotonic_ns"), imports)

    def test_hosted_stream_abi_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "build"
            build(checked(GUEST), out, target="wasm")
            module = out / "module.wasm"
            self.assertCountEqual(wasm_imports(module.read_bytes()),
                                  [("env", "net_" + op) for op in ("take", "read", "write", "close")])
            # Supply only stream imports. Make both transfers short and use binary data.
            script = r"""
const assert = require("node:assert/strict");
const guest = new WebAssembly.Module(require("node:fs").readFileSync(process.argv[1]));
for (const [fail, status] of [["take", 77], ["read", 2], ["write", 2], ["close", 3], ["", 0]]) {
    let closes = 0, takes = 0;
    const input = [97, 0, 255], output = [];
    const env = {
        net_take() { takes++; return fail === "take" ? -1 : 0; },
        net_read(ptr, len) {
            assert.equal(len, 256);
            if (fail === "read") return -1;
            if (!input.length) return 0;
            new Uint8Array(memory.buffer)[ptr] = input.shift();
            return 1;
        },
        net_write(ptr, len) {
            if (fail === "write") return -1;
            const size = Math.min(2, len);
            output.push(...new Uint8Array(memory.buffer, ptr, size));
            return size;
        },
        net_close(handle) {
            assert.equal(handle, 1);
            closes++;
            return fail === "close" ? -1 : 0;
        },
    };
    const { memory, uni_run } = new WebAssembly.Instance(guest, { env }).exports;
    assert.equal(uni_run(), status);
    assert.equal(takes, 1);
    assert.equal(closes, fail === "take" ? 0 : 1);
    if (!fail) assert.deepEqual(output, [...Buffer.from("ready\n"), 97, 0, 255, ...Buffer.from("done\n")]);
}
"""
            run = subprocess.run(["node", "-e", script, module], capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
