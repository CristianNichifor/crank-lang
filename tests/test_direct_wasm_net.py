"""Direct Wasm connected-stream ABI, exercised without a launcher or sockets."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.wasi_target import wasm_imports
from crank_lang.frontend.modules import compile_path


class DirectWasmNetworkTests(unittest.TestCase):
    def generate(self, body):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'main.crk'
            path.write_text('import "core:net"\nfn main(system: Host) -> i32 {\n' + body + '\n}\n')
            _, checker, diagnostics, _ = compile_path(path, target='wasm')
            self.assertFalse(diagnostics, diagnostics)
            binary, _ = DirectWasmBackend(checker).generate()
            return binary

    def test_only_reached_operations_request_imports(self):
        self.assertEqual(wasm_imports(self.generate('return 0')), [])
        binary = self.generate('''
    let conn = net.take(move system) catch return 77
    net.discard(move conn)
    return 0
''')
        self.assertCountEqual(wasm_imports(binary), [('env', 'net_take'), ('env', 'net_close')])

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_capped_subslice_lengths_offsets_and_statuses(self):
        binary = self.generate('''
    mut conn = net.take(move system) catch return 77
    defer net.discard(move conn)
    mut heap = system_allocator()
    mut data = buffer.fill(mut heap, 65540, 255 as u8) catch return 1
    mut count: usize = 0
    net.read_exact(mut conn, mut data[1..65539], mut count) catch return 2
    if count != 65538 or data[0] != 255 or data[65539] != 255 { return 3 }
    net.write_all(mut conn, data[1..65539], mut count) catch return 4
    if count != 65538 { return 5 }
    return 0
''')
        self.assertCountEqual(wasm_imports(binary), [('env', 'net_' + name)
                                                    for name in ('take', 'read', 'write', 'close')])
        result = subprocess.run(['node', '-e', '''
const assert = require('node:assert/strict');
const binary = new WebAssembly.Module(require('node:fs').readFileSync(0));
const cases = [
    // Grant kind, failing operation, exit status, read calls, write calls.
    [-1, '', 77, 0, 0],
    [1, '', 77, 0, 0],
    [0, 'read', 2, 1, 0],
    [0, 'write', 4, 2, 1],
    [0, '', 0, 2, 2],
];
for (const [kind, failure, expected, readCalls, writeCalls] of cases) {
    let base, takes = 0, closes = 0;
    const reads = [], writes = [];
    const guest = new WebAssembly.Instance(binary, {env: {
        net_take() { ++takes; return kind; },
        net_read(ptr, len) {
            base ??= ptr;
            reads.push([ptr - base, len]);
            if (failure === 'read') return -1;
            new Uint8Array(guest.memory.buffer, ptr, len).fill(reads.length);
            return len;
        },
        net_write(ptr, len) {
            writes.push([ptr - base, len]);
            if (failure === 'write') return 0;
            const data = new Uint8Array(guest.memory.buffer, ptr, len);
            assert.ok(data.every(byte => byte === writes.length));
            return len;
        },
        net_close(handle) { assert.equal(handle, 1); ++closes; return 0; },
    }}).exports;
    assert.equal(guest.uni_run(), expected);
    assert.equal(takes, 1);
    assert.equal(closes, kind < 0 ? 0 : 1);
    const chunks = [[0, 65536], [65536, 2]];
    assert.deepEqual(reads, chunks.slice(0, readCalls));
    assert.deepEqual(writes, chunks.slice(0, writeCalls));
}
'''], input=binary, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
