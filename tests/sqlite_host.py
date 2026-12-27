"""Native SQLite prerequisites and evidence shared by both optional applications."""

from hashlib import sha256
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import unittest

from crank_lang.backends.c.native_build import macos_sdk


CLANG = shutil.which("clang")
NATIVE = CLANG and sys.platform in ("linux", "darwin") and platform.machine().lower() in ("x86_64", "arm64", "aarch64")


def sqlite_link_file():
    if not NATIVE:
        raise unittest.SkipTest("needs Linux or macOS on x86-64 or ARM64 with clang")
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
    """Both receipts describe the exact Linux shared object or macOS SDK stub."""
    [entry] = json.loads((output / "build.json").read_text())["c_inputs"]
    [record] = json.loads((output / "module.native.json").read_text())["link_libraries"]
    soname = "libsqlite3.0.dylib" if sys.platform == "darwin" else "libsqlite3.so.0"
    digest = sha256(library.read_bytes()).hexdigest()
    if (entry["kind"], entry["library"], entry["name"], entry["soname"], entry["sha256"]) != (
            "system", "sqlite", "sqlite3", soname, digest):
        raise AssertionError(entry)
    if (record["name"], record["soname"], record["sha256"], Path(record["resolved_path"])) != (
            "sqlite3", soname, digest, library.resolve()):
        raise AssertionError(record)
