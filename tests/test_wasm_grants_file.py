"""A worker may read exactly its granted files while using independent sockets."""
from pathlib import Path
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_connected_stream import pair, receive
from test_net_grants import launch_grants
from test_wasm_worker_network import BACKENDS

SOURCE = Path(__file__).resolve().parent / 'fixtures' / 'worker-grants-file.crk'


@unittest.skipUnless(sys.platform in ('linux', 'darwin', 'win32') and shutil.which('node'), 'requires Node worker grants')
class MixedGrantTests(unittest.TestCase):
    def test_file_and_ready_write_progress_beside_stalled_read(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder, pair() as first, pair() as second:
                (Path(folder) / 'payload').write_bytes(b'f')
                # The guest checks that the sibling file is denied even though it exists.
                (Path(folder) / 'other').write_bytes(b'x')
                opts = ('--workers', '2', '--clock', '--read-file', 'payload')
                with launch_grants(first, [second], backend=backend, source=SOURCE, options=opts, cwd=folder) as host:
                    try:
                        first[0].close()
                        second[0].close()
                        marker = receive(second[1], 1)
                        if marker == b'!':
                            first[1].sendall(b's')
                        out, err = host.communicate(timeout=15)
                        self.assertEqual((host.returncode, out, err), (0, b'', b''))
                        self.assertEqual(marker, b'!')
                        self.assertEqual(receive(second[1], 1), b'f')
                    finally:
                        if host.poll() is None:
                            host.kill()

    def test_sockets_alone_do_not_grant_file_access(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), pair() as first, pair() as second:
                opts = ('--workers', '2', '--clock')
                with launch_grants(first, [second], backend=backend, source=SOURCE, options=opts) as host:
                    out, err = host.communicate(timeout=15)
                    self.assertNotEqual(host.returncode, 0)
                    self.assertEqual(out, b'')
                    self.assertIn(b'forbidden effects:', err)
                    self.assertIn(b'anywhere', err)

    def test_two_lanes_rotate_mixed_groups(self):
        for backend in BACKENDS:
            for positioned, refuse in ((False, False), (True, False), (False, True)):
                with self.subTest(backend=backend, positioned=positioned, refuse=refuse):
                    self.check_two_lanes(backend, positioned, refuse)

    def test_file_helper_finishes_once_across_socket_rounds(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                self.check_two_lanes(backend, False, False, helper=True)

    def check_two_lanes(self, backend, positioned, refuse, *, helper=False):
        with tempfile.TemporaryDirectory() as folder, pair() as first, pair() as second:
            root = Path(folder)
            # Retrying the sequential read would overwrite the first byte.
            (root / 'payload').write_bytes(b'fx')
            source = SOURCE
            if helper:
                source = root / 'helper.crk'
                text = SOURCE.read_text().replace('fs.read(mut file, mut file_byte)', 'fetch(mut file_byte, mut file)')
                source.write_text(text + """
fn fetch(bytes: mut []u8, file: mut host.FileAccess) -> fs.Error!usize {
    let count = try fs.read(mut file, mut bytes)
    if count == 0 { return 0 }
    return count
}
""")
            if positioned:
                source = root / 'positioned.crk'
                source.write_text(SOURCE.read_text().replace(
                    'fs.read(mut file, mut file_byte)', 'fs.read_at(mut file, mut file_byte, 1)'))
            env = {}
            if refuse:
                # Model the host refusing publication before any task starts.
                # Keep the real file and socket imports on the fallback path.
                (root / 'refuse.cjs').write_text("""
const fs = require('node:fs');
WebAssembly.Instance = class extends WebAssembly.Instance {
    constructor(module, imports) {
        if (imports?.env?.file_group_safe) {
            imports.env.file_group_safe = () => {
                fs.appendFileSync('checks', 'x');
                return 0;
            };
        }
        super(module, imports);
    }
};
""")
                env['NODE_OPTIONS'] = '--require=./refuse.cjs'
            opts = ('--workers', '1', '--clock', '--read-file', 'payload')
            with patch.dict(os.environ, env), launch_grants(
                    first, [second], backend=backend, source=source, options=opts, cwd=folder) as host:
                try:
                    first[0].close()
                    second[0].close()
                    marker = receive(second[1], 1)
                    if marker == b'!':
                        first[1].sendall(b's')
                    out, err = host.communicate(timeout=15)
                    # The runner still requires a real parallel submission.
                    # Caller-only fallback completes I/O before it reports refusal.
                    expected = (1, b'', b'no parallel group executed\n') if refuse else (0, b'', b'')
                    self.assertEqual((host.returncode, out, err), expected)
                    self.assertEqual(marker, b'!')
                    self.assertEqual(receive(second[1], 1), b'x' if positioned else b'f')
                    self.assertEqual(second[1].recv(1), b'')
                    if refuse:
                        self.assertEqual((root / 'checks').read_bytes(), b'x')
                finally:
                    if host.poll() is None:
                        host.kill()
