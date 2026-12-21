"""A worker may read exactly its granted files while using independent sockets."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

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

    def test_mixed_group_requires_a_lane_for_the_synchronous_file_read(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder, pair() as first, pair() as second:
                (Path(folder) / 'payload').write_bytes(b'f')
                opts = ('--workers', '1', '--clock', '--read-file', 'payload')
                with launch_grants(first, [second], backend=backend, source=SOURCE, options=opts, cwd=folder) as host:
                    out, err = host.communicate(timeout=15)
                    self.assertNotEqual(host.returncode, 0)
                    self.assertEqual(out, b'')
                    self.assertIn(b'requires at least 2 Wasm workers', err)
