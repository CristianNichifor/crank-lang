"""Interpreter directory grants retain kernel handles across every operation."""
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.interpreter import os_dirs as fs, windows_dirs as win


class WindowsComponents(unittest.TestCase):
    def test_validate_before_open(self):
        for path in (b'', b'//a', b'..', b'a/.', b'a/../b', b'd:x', b'a\\b',
                     b'file.', b'file ', b'x\0', b'\xff', b'x' * 1024):
            with self.subTest(path=path):
                self.assertEqual(win.open_beneath(5, path, False), fs.INVALID_PATH)
        self.assertEqual(win._parts('a/🗂'.encode()), ['a', '🗂'])

    def test_busy_name_only_conflicts_with_exclusive_create(self):
        for status in (0xc0000056, 0xc0000043, 0xc0000022):
            for mode in (win.CREATE, win.OPEN, win.OPEN_IF):
                with self.subTest(status=status, mode=mode), patch.object(win, '_open', create=True, return_value=status), \
                        patch.object(win, '_translate', create=True, return_value=5):
                    with self.assertRaises(win.Refusal) as error:
                        win._child(7, 's.kv.lock', 0x80, disposition=mode)
                    collision = mode == win.CREATE and status != 0xc0000022
                    self.assertEqual(error.exception.status, fs.EXISTS if collision else fs.DENIED)

    def test_rename_buffer_includes_struct_padding(self):
        # FILE_RENAME_INFORMATION with its trailing WCHAR[1] on Win64 and Win32.
        header = 24 if win.c.sizeof(win.HANDLE) == 8 else 16
        for name in ('b', 'b' * 1023):
            with self.subTest(length=len(name)), patch.object(win, '_root', side_effect=[10, 11]), \
                    patch.object(win, '_child', return_value=12), \
                    patch.object(win, '_close', create=True), \
                    patch.object(win, '_rename', create=True, return_value=0) as rename:
                self.assertEqual(win.rename(-1, b'a', name.encode()), 0)
                handle, _, buffer, size, kind = rename.call_args.args
                info = win.c.cast(buffer, win.c.POINTER(win.RenameInfo)).contents
                self.assertEqual((handle, info.root, kind), (12, 11, 10))
                self.assertEqual((info.name, info.length), (name, 2 * len(name)))
                self.assertGreaterEqual(size, header + info.length)
                self.assertLessEqual(size, win.c.sizeof(info))

    def test_listing_preserves_the_native_cause(self):
        for status in (fs.DENIED, fs.INVALID_PATH):
            with self.subTest(status=status), patch.object(win, '_reopen', side_effect=win.Refusal(status)):
                self.assertEqual(win.listing(4), status)

    def test_refused_child_releases_every_intermediate_handle(self):
        with patch.object(win, 'msvcrt', create=True) as crt, \
                patch.object(win, '_child', side_effect=[11, 12]) as child, \
                patch.object(win, '_attributes', side_effect=[win.DIRECTORY, win.REPARSE]), \
                patch.object(win, '_close', create=True) as close:
            crt.get_osfhandle.return_value = 10
            self.assertEqual(win.open_beneath(4, b'a/b/file', False), fs.LINK)
            self.assertEqual([call.args[:2] for call in child.call_args_list], [(10, 'a'), (11, 'b')])
            self.assertEqual([call.args[0] for call in close.call_args_list], [11, 12])


@unittest.skipUnless(os.name == 'nt', 'requires Windows directory handles')
class WindowsInterpreterDirectories(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.root = fs.open_path(temp.name.encode(), True)
        self.assertGreaterEqual(self.root, 0)
        self.addCleanup(os.close, self.root)

    def test_operations_relative_to_held_directory(self):
        self.assertEqual(fs.change(self.root, b'sub', 0), 0)
        name = 'sub/🗂'.encode()
        for how, text in [(fs.ONLY_NEW, b'long'), (fs.EMPTY, b'a'), (fs.APPEND, b'b')]:
            fd = fs.create(self.root, name, how)
            self.assertGreaterEqual(fd, 0)
            try:
                self.assertEqual(fs.write(fd, text), 0)
            finally:
                os.close(fd)
        self.assertEqual(fs.create(self.root, name, fs.ONLY_NEW), fs.EXISTS)
        self.assertEqual(fs.mode(self.root, name), 0)
        self.assertEqual(fs.rename(self.root, name, b'renamed'), 0)
        self.assertEqual(fs.change(self.root, b'sub', 2), 0)
        self.assertEqual(fs.sync(self.root), -13)
        for _ in range(2):
            self.assertEqual(fs.listing(self.root), b'frenamed\0')
        fd = fs.open_beneath(self.root, b'renamed', False)
        self.assertGreaterEqual(fd, 0)
        try:
            self.assertEqual(fs.read_at(fd, 1, 1), b'b')
            self.assertEqual(os.read(fd, 2), b'ab')
        finally:
            os.close(fd)
        self.assertEqual(fs.change(self.root, b'renamed', 1), 0)
        self.assertEqual(fs.open_beneath(self.root, b'renamed', False), fs.NOT_FOUND)

    def test_reparse_point_never_grants_a_child(self):
        with TemporaryDirectory() as target:
            link = self.path / 'junction'
            subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', link, target], check=True)
            try:
                self.assertEqual(fs.create(self.root, b'junction/file', fs.EMPTY), fs.LINK)
                self.assertEqual(fs.open_beneath(self.root, b'junction', True), fs.LINK)
                self.assertEqual(fs.listing(self.root), b'ljunction\0')
                self.assertFalse((Path(target) / 'file').exists())
            finally:
                link.rmdir()
