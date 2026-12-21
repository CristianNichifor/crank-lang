"""Hosted Wasm never leaves an outstanding transfer after a live deadline."""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build as clang
from crank_lang.backends.direct_wasm.direct_wasm import build as direct
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
GUEST = ROOT / 'tests/fixtures/stream-net-deadline.crk'
RUNTIME = (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri()
LAUNCHER = ROOT / 'tools/connected_stream/stream.mjs'


@unittest.skipUnless(os.name == 'posix' and shutil.which('node'), 'requires POSIX nonblocking pipes and Node')
class WasmNetworkWaitTests(unittest.TestCase):
    def run_wait(self, out, *, writing):
        with ExitStack() as stack:
            reader, source = os.pipe()
            sink, writer = os.pipe()
            for fd in (reader, source, sink, writer):
                stack.callback(os.close, fd)
                os.set_blocking(fd, False)
            os.write(source, b'abcd' if writing else b'ab')
            if writing:
                # A nonblocking write smaller than PIPE_BUF can still fit
                # after a large one fails. Fill that remainder too.
                for chunk in (bytes(4096), bytes(1)):
                    with self.assertRaises(BlockingIOError):
                        while True:
                            os.write(writer, chunk)
            result = subprocess.run(['node', LAUNCHER, RUNTIME, out, '--network', '0',
                                     str(reader), str(writer), '--clock'], capture_output=True,
                                    pass_fds=(reader, writer), timeout=15)
            self.assertEqual(result.returncode, 40 if writing else 20, result.stderr)
            # If a blocked read was left behind, this byte could disappear.
            os.write(source, b'z')
            self.assertEqual(os.read(reader, 8), b'z')

    def test_deadline_after_partial_read_or_before_blocked_write(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, 'main.crk')
            path.write_text(GUEST.read_text().replace('from_nanos(10)', 'from_nanos(100000000)'))
            out = Path(folder, 'module')
            for backend in (direct, clang):
                with self.subTest(backend=backend.__module__):
                    backend(checked(path), out, **({'target': 'wasm'} if backend is clang else {}))
                    self.run_wait(out, writing=False)
                    self.run_wait(out, writing=True)
