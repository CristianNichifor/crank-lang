"""Native SQLite prerequisites and evidence shared by both optional applications."""

from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import unittest

from crank_lang.backends.c.native_build import macos_sdk, windows_sqlite_library


CLANG = shutil.which("clang")
WINDOWS = sys.platform == "win32"
PROGRAM = "program.exe" if WINDOWS else "program"
MACHINE = platform.machine().lower()
NATIVE = bool(CLANG and (
    (sys.platform in ("linux", "darwin") and MACHINE in ("x86_64", "arm64", "aarch64"))
    or (WINDOWS and MACHINE in ("amd64", "x86_64") and os.environ.get("WindowsSdkDir")
        and os.environ.get("WindowsSDKVersion") and shutil.which("dumpbin"))
))


def sqlite_link_file():
    if not NATIVE:
        raise unittest.SkipTest("needs Clang on x64 or ARM64 Linux/macOS, or an x64 Windows developer shell")
    if WINDOWS:
        library = windows_sqlite_library()
        if not library.is_file():
            raise unittest.SkipTest(f"needs the Windows SDK SQLite import library at {library}")
        return library
    if sys.platform == "darwin":
        library = macos_sdk() / "usr/lib/libsqlite3.tbd"
        if not library.is_file():
            raise unittest.SkipTest(f"needs the macOS SDK SQLite stub at {library}")
        return library
    result = subprocess.run([CLANG, "-print-file-name=libsqlite3.so"], capture_output=True, text=True, timeout=30)
    library = Path(result.stdout.strip())
    if result.returncode or not library.is_absolute() or not library.is_file():
        raise unittest.SkipTest("needs the SQLite development library (libsqlite3.so)")
    return library


def verify_sqlite_link(output, library):
    """Both receipts describe the exact shared object, SDK stub or import library."""
    [entry] = json.loads((output / "build.json").read_text())["c_inputs"]
    [record] = json.loads((output / "module.native.json").read_text())["link_libraries"]
    soname = {"darwin": "libsqlite3.dylib", "win32": "winsqlite3.dll", "linux": "libsqlite3.so.0"}[sys.platform]
    digest = sha256(library.read_bytes()).hexdigest()
    if (entry["kind"], entry["library"], entry["name"], entry["soname"], entry["sha256"]) != (
            "system", "sqlite", "sqlite3", soname, digest):
        raise AssertionError(entry)
    if (record["name"], record["soname"], record["sha256"], Path(record["resolved_path"])) != (
            "sqlite3", soname, digest, library.resolve()):
        raise AssertionError(record)
