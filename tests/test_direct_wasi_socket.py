"""Direct WASI socket grant, status conversion and single-use ownership."""
from pathlib import Path
import shutil
import subprocess
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.wasi_target import WASI_MODULE, wasm_imports
from crank_lang.frontend.modules import compile_path


class DirectWasiSocketTests(unittest.TestCase):
    def generate(self, *, grant=True):
        source = Path(__file__).parent / "fixtures" / "stream-net.crk"
        _, checker, diagnostics, _ = compile_path(source, target="wasm")
        self.assertFalse(diagnostics, diagnostics)
        binary, _ = DirectWasmBackend(checker, wasi=True, wasi_socket=grant).generate()
        return binary

    def test_explicit_descriptor_required(self):
        with self.assertRaisesRegex(ValueError, "E209"):
            self.generate(grant=False)
        self.assertCountEqual(wasm_imports(self.generate()), [(WASI_MODULE, name) for name in (
            "fd_read", "fd_write", "proc_exit", "fd_fdstat_get", "sock_recv", "sock_send", "fd_close")])

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_rejects_bad_descriptors_and_malformed_transfers(self):
        result = subprocess.run(["node", "-e", """
const assert = require('node:assert/strict');
const binary = new WebAssembly.Module(require('node:fs').readFileSync(0));
for (const [failure, expected] of [
    ['absent', 77], ['file', 77], ['nonblocking', 77], ['readonly', 77], ['writeonly', 77],
    ['flags', 2], ['oversize', 2], ['read', 2], ['write', 2], ['overreported', 2],
    ['close', 3], ['missing-count', 2], ['missing-flags', 2], ['', 0],
]) {
    const exits = [];
    let claims = 0, closes = 0;
    const data = () => new DataView(guest.memory.buffer);
    const guest = new WebAssembly.Instance(binary, {wasi_snapshot_preview1: {
        fd_read: assert.fail, fd_write: assert.fail,
        proc_exit(code) { exits.push(code); },
        fd_fdstat_get(fd, at) {
            assert.equal(fd, 3);
            ++claims;
            data().setUint8(at, failure === 'file' ? 4 : 6);
            data().setUint16(at + 2, failure === 'nonblocking' ? 4 : 0, true);
            data().setBigUint64(at + 8, failure === 'readonly' ? 2n : failure === 'writeonly' ? 64n : 66n, true);
            return failure === 'absent' ? 8 : 0;
        },
        sock_recv(fd, io, n, flags, done, receivedFlags) {
            assert.deepEqual([fd, n, flags], [3, 1, 0]);
            const capacity = data().getUint32(io + 4, true);
            data().setUint32(done, failure === 'oversize' ? capacity + 1 : 0, true);
            if (failure === 'missing-flags') return 0;
            data().setUint16(receivedFlags, failure === 'flags' ? 1 : 0, true);
            return failure === 'read' ? 5 : 0;
        },
        sock_send(fd, io, n, flags, done) {
            assert.deepEqual([fd, n, flags], [3, 1, 0]);
            if (failure === 'missing-count') return 0;
            const length = data().getUint32(io + 4, true);
            data().setUint32(done, failure === 'overreported' ? length + 1 : length, true);
            return failure === 'write' ? 5 : 0;
        },
        fd_close(fd) { assert.equal(fd, 3); ++closes; return failure === 'close' ? 8 : 0; },
    }}).exports;
    guest._start();
    // Even when close or the first descriptor check failed the grant is spent.
    guest._start();
    assert.deepEqual(exits, [expected, 77], failure);
    assert.equal(claims, 1);
    assert.equal(closes, expected === 77 ? 0 : 1);
}
"""], input=self.generate(), capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
