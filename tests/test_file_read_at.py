"""Positioned reads use the held file, including on hosts without os.pread."""
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from crank_lang.interpreter import os_dirs


ROOT = Path(__file__).resolve().parents[1]


class PositionedReadTests(unittest.TestCase):
    def test_short_read_large_offset_and_sequential_cursor(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                held = Path(folder) / 'held'
                held.write_bytes(b'abcd')
                result = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend,
                                         ROOT / 'tests/fixtures/fs-read-at.crk'],
                                        cwd=folder, capture_output=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertEqual(result.stdout.splitlines(), [b'ok'])
                # On Windows, an outstanding CRT open can prevent deletion.
                held.unlink()

    def test_windows_handle_ownership_on_failures(self):
        # Exercise the Windows branch on every host without modifying os globally.
        kernel, crt = Mock(), Mock()
        kernel.GetFileType.return_value = 1
        kernel.ReOpenFile.return_value = 93
        crt.get_osfhandle.return_value = 71
        crt.open_osfhandle.return_value = 24
        host = Mock(spec=['name', 'O_RDONLY', 'O_BINARY', 'SEEK_SET', 'lseek', 'read', 'close'])
        host.name, host.O_RDONLY, host.O_BINARY, host.SEEK_SET = 'nt', 0, 0x8000, 0
        with (patch.object(os_dirs, 'os', host), patch.dict(sys.modules, msvcrt=crt),
              patch.object(ctypes, 'WinDLL', return_value=kernel, create=True)):
            with self.assertRaises(OSError):
                os_dirs.read_at(11, 5, 1 << 63)
            crt.get_osfhandle.assert_not_called()
            kernel.GetFileType.return_value = 3  # pipe
            with self.assertRaises(OSError):
                os_dirs.read_at(11, 5, 0)
            kernel.ReOpenFile.assert_not_called()
            kernel.GetFileType.return_value = 1
            crt.open_osfhandle.side_effect = OSError('no free descriptor')
            with self.assertRaises(OSError):
                os_dirs.read_at(11, 5, 0)
            kernel.ReOpenFile.assert_called_once_with(71, 0x80000000, 7, 0)
            kernel.CloseHandle.assert_called_once_with(93)
            host.close.assert_not_called()
            crt.open_osfhandle.side_effect = None
            host.read.side_effect = OSError('read failed')
            with self.assertRaises(OSError):
                os_dirs.read_at(11, 5, 1 << 32)
            host.lseek.assert_called_once_with(24, 1 << 32, os.SEEK_SET)
            host.close.assert_called_once_with(24)
            kernel.CloseHandle.assert_called_once_with(93)
