"""Interpreter counterpart of runtime/c/c_dir_windows.h.

Only the initial host grant names a path. Every subsequent lookup is a
single component relative to a held directory handle.
"""
import ctypes as c
from contextlib import contextmanager
from functools import wraps
import os

from . import os_dirs as fs

HANDLE = c.c_void_p
ULONG = c.c_uint32
READ_DIR = 0x1000A1  # SYNCHRONIZE, READ_ATTRIBUTES, TRAVERSE, LIST_DIRECTORY
SHARE_DIR, SHARE_ALL = 3, 7
OPEN, CREATE, OPEN_IF = 1, 2, 3
DIRECTORY, REPARSE = 0x10, 0x400
NO_FOLLOW = 0x00200000
DELETE = 0x10000


class UnicodeString(c.Structure):
    _fields_ = [('length', c.c_ushort), ('capacity', c.c_ushort), ('buffer', c.c_wchar_p)]


class ObjectAttributes(c.Structure):
    _fields_ = [('length', ULONG), ('root', HANDLE), ('name', c.POINTER(UnicodeString)),
                ('attributes', ULONG), ('security', HANDLE), ('quality', HANDLE)]


class RenameInfo(c.Structure):
    # Allow for the padded FILE_RENAME_INFORMATION header plus up to
    # 1023 UTF-16 code units, even with 32-bit handles.
    _fields_ = [('replace', c.c_ubyte), ('root', HANDLE), ('length', ULONG), ('name', c.c_wchar * 1025)]


if os.name == 'nt':
    import msvcrt

    def _api(library, name, result, *arguments):
        fn = getattr(library, name)
        fn.restype = result
        fn.argtypes = arguments
        return fn

    kernel = c.WinDLL('kernel32', use_last_error=True)
    nt = c.WinDLL('ntdll', use_last_error=True)
    _create = _api(kernel, 'CreateFileW', HANDLE, c.c_wchar_p, ULONG, ULONG, HANDLE, ULONG, ULONG, HANDLE)
    _open_again = _api(kernel, 'ReOpenFile', HANDLE, HANDLE, ULONG, ULONG, ULONG)
    _close = _api(kernel, 'CloseHandle', c.c_int, HANDLE)
    _get_info = _api(kernel, 'GetFileInformationByHandleEx', c.c_int, HANDLE, ULONG, HANDLE, ULONG)
    _set_info = _api(kernel, 'SetFileInformationByHandle', c.c_int, HANDLE, ULONG, HANDLE, ULONG)
    _file_type = _api(kernel, 'GetFileType', ULONG, HANDLE)
    _truncate = _api(kernel, 'SetEndOfFile', c.c_int, HANDLE)
    _open = _api(nt, 'NtCreateFile', ULONG, c.POINTER(HANDLE), ULONG, c.POINTER(ObjectAttributes),
                 HANDLE, HANDLE, ULONG, ULONG, ULONG, ULONG, HANDLE, ULONG)
    _rename = _api(nt, 'NtSetInformationFile', ULONG, HANDLE, HANDLE, HANDLE, ULONG, ULONG)
    _translate = _api(nt, 'RtlNtStatusToDosError', ULONG, ULONG)


class Refusal(OSError):
    def __init__(self, status):
        super().__init__(status, 'Windows directory operation refused')
        self.status = status


def _error(code):
    return Refusal({2: fs.NOT_FOUND, 3: fs.NOT_FOUND, 5: fs.DENIED, 19: fs.DENIED, 32: fs.DENIED,
                    80: fs.EXISTS, 183: fs.EXISTS, 123: fs.INVALID_PATH, 161: fs.INVALID_PATH,
                    206: fs.INVALID_PATH, 145: fs.NOT_EMPTY, 267: fs.NOT_DIRECTORY,
                    1920: fs.LINK, 1921: fs.LINK}.get(code, fs.FAILED))


def _check(status):
    if status & 0x80000000:
        if status == 0xc00000ba:
            raise Refusal(fs.DIRECTORY)
        if status == 0xc000050b:
            raise Refusal(fs.LINK)
        raise _error(_translate(status))


def _status(action):
    @wraps(action)
    def attempt(*args):
        try:
            return action(*args)
        except Refusal as error:
            return error.status
        except (OSError, OverflowError):
            return fs.FAILED
    return attempt


def _parts(path):
    parts = []
    for raw in path.split(b'/'):
        if (not raw or len(raw) >= 1024 or raw.endswith((b'.', b' '))
                or any(byte < 32 or byte in b'\\:' for byte in raw)):
            raise Refusal(fs.INVALID_PATH)
        try:
            parts.append(raw.decode('utf-8'))
        except UnicodeDecodeError:
            raise Refusal(fs.INVALID_PATH) from None
    return parts


def _attributes(handle):
    tag = (ULONG * 2)()
    if not _get_info(handle, 9, tag, c.sizeof(tag)):  # FileAttributeTagInfo
        raise _error(c.get_last_error())
    return tag[0]


def _validate(handle, directory):
    attrs = _attributes(handle)
    if attrs & REPARSE:
        raise Refusal(fs.LINK)
    if bool(attrs & DIRECTORY) != directory:
        raise Refusal(fs.NOT_DIRECTORY if directory else fs.DIRECTORY)
    if not directory and _file_type(handle) != 1:
        raise Refusal(fs.NOT_REGULAR)
    return attrs


def _root(path):
    handle = _create(path, READ_DIR, SHARE_DIR, None, 3, 0x02000000, None)
    if handle == HANDLE(-1).value:
        error = _error(c.get_last_error())
        if os.path.isfile(path):
            raise Refusal(fs.NOT_DIRECTORY)
        raise error
    return handle


def _child(parent, name, access, share=SHARE_ALL, disposition=OPEN, options=NO_FOLLOW):
    length = len(name.encode('utf-16-le'))
    string = UnicodeString(length, length, name)
    # OBJ_CASE_INSENSITIVE and OBJ_DONT_REPARSE, synchronous non-alert I/O.
    attrs = ObjectAttributes(c.sizeof(ObjectAttributes), parent, c.pointer(string), 0x1040, None, None)
    handle = HANDLE()
    io = (HANDLE * 2)()
    result = _open(c.byref(handle), access | 0x100000, c.byref(attrs), io, None, 0x80,
                   share, disposition, options | 0x20, None, 0)
    # Reparse points, delete-pending files and sharing conflicts still
    # occupy the name for an exclusive create. Keep real ACL failures.
    if disposition == CREATE and result in (0xc000050b, 0xc0000056, 0xc0000043):
        raise Refusal(fs.EXISTS)
    _check(result)
    return handle.value


@contextmanager
def _parent(root, path):
    *folders, name = _parts(path)
    owned = root == -1
    current = _root('.') if owned else msvcrt.get_osfhandle(root)
    try:
        for part in folders:
            child = _child(current, part, READ_DIR, SHARE_DIR)
            if owned:
                _close(current)
            current, owned = child, True
            _validate(current, True)
        yield current, name
    finally:
        if owned:
            _close(current)


def _descriptor(handle, directory=False, writing=False, truncate=False):
    try:
        _validate(handle, directory)
        if truncate and not _truncate(handle):
            raise _error(c.get_last_error())
        flags = os.O_BINARY | os.O_NOINHERIT | (os.O_WRONLY if writing else os.O_RDONLY)
        return msvcrt.open_osfhandle(handle, flags)
    except BaseException:
        _close(handle)
        raise


@_status
def open_directory(path):
    return _descriptor(_root(path), True)


def _reopen(root):
    if root == -1:
        return _root('.')
    return _child(msvcrt.get_osfhandle(root), '', READ_DIR, SHARE_DIR, options=1 | NO_FOLLOW)


@_status
def open_beneath(root, path, directory):
    if not path and directory:
        return _descriptor(_reopen(root), True)
    with _parent(root, path) as (parent, name):
        handle = _child(parent, name, READ_DIR if directory else 0x80000000,
                        SHARE_DIR if directory else SHARE_ALL)
        return _descriptor(handle, directory)


@_status
def create(root, path, how):
    with _parent(root, path) as (parent, name):
        access = 0x80 | (4 if how == fs.APPEND else 0x40000000)
        disposition = OPEN_IF if how in (fs.EMPTY, fs.APPEND) else CREATE
        handle = _child(parent, name, access, disposition=disposition)
        return _descriptor(handle, writing=True, truncate=how == fs.EMPTY)


def truncate(handle, size):
    """As uni_file_truncate: a handle that only appends is opened again for this one call."""
    try:
        os.ftruncate(handle, size)
        return
    except OSError:
        os.fsync(handle)  # refuses a handle that may neither write nor append
    opened = _open_again(msvcrt.get_osfhandle(handle), 0x40000000, SHARE_ALL, 0)
    if opened == HANDLE(-1).value:
        raise _error(c.get_last_error())
    writer = _descriptor(opened, writing=True)
    try:
        os.ftruncate(writer, size)
    finally:
        os.close(writer)


@_status
def mode(root, path):
    with _parent(root, path) as (parent, name):
        handle = _child(parent, name, 0x80)
        try:
            return fs.DENIED if _validate(handle, False) & 1 else 0
        finally:
            _close(handle)


@_status
def change(root, path, kind):
    with _parent(root, path) as (parent, name):
        if kind == 0:
            _close(_child(parent, name, 0x80, disposition=CREATE, options=1))
            return 0
        handle = _child(parent, name, DELETE | 0x80)
        try:
            attrs = _attributes(handle)
            directory = bool(attrs & DIRECTORY and not attrs & REPARSE)
            if directory != (kind == 2):
                return fs.DIRECTORY if directory else fs.NOT_DIRECTORY
            remove = ULONG(1)
            if not _set_info(handle, 4, c.byref(remove), c.sizeof(remove)):
                raise _error(c.get_last_error())
            return 0
        finally:
            _close(handle)


@_status
def rename(root, old, new):
    with _parent(root, old) as (source, name), _parent(root, new) as (target, replacement):
        info = RenameInfo(1, target, len(replacement.encode('utf-16-le')), replacement)
        handle = _child(source, name, DELETE)
        try:
            io = (HANDLE * 2)()
            _check(_rename(handle, io, c.byref(info), c.sizeof(info), 10))
            return 0
        finally:
            _close(handle)


@_status
def listing(root):
    handle = _reopen(root)
    try:
        data = c.create_string_buffer(16384)
        query = 11  # FileIdBothDirectoryRestartInfo
        result = bytearray()
        while _get_info(handle, query, data, len(data)):
            query = 10  # FileIdBothDirectoryInfo
            offset = 0
            while True:
                # FILE_ID_BOTH_DIR_INFO stores a byte count and UTF-16 name.
                step = ULONG.from_buffer(data, offset).value
                attrs = ULONG.from_buffer(data, offset + 56).value
                length = ULONG.from_buffer(data, offset + 60).value
                start = offset + 104
                try:
                    name = data[start:start + length].decode('utf-16-le').encode('utf-8')
                except UnicodeError:
                    raise Refusal(fs.INVALID_PATH) from None
                if name not in (b'.', b'..'):
                    result.extend(b'l' if attrs & REPARSE else b'd' if attrs & DIRECTORY
                                  else b'o' if attrs & 0x40 else b'f')
                    result.extend(name + b'\0')
                if not step:
                    break
                offset += step
        error = c.get_last_error()
        if error not in (2, 18):
            raise _error(error)
        return bytes(result)
    finally:
        _close(handle)
