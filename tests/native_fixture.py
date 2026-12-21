"""Run passing embedded tests as a native executable, including on hosts without fork."""
from contextlib import contextmanager
import ctypes
import json
from pathlib import Path
import sys
import subprocess
import tempfile

from crank_lang.backends.c.backend import CBackend, PYCTYPES, native_call
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import checked


def run_passing_tests(path, count):
    source, manifest = CBackend(checked(path)).generate()
    tests = [entry["symbol"] for name, entry in manifest.items() if name.startswith("__test_")]
    if len(tests) != count:
        raise AssertionError(f"Expected {count} tests, got {len(tests)}")
    calls = "\n".join(f"    {symbol}(); if (crank_live_allocations()) return 1;" for symbol in tests)
    target = host_target()
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp).resolve()
        driver = folder / "test.c"
        program = folder / target.program_name
        driver.write_text(source + "\nint main(void) {\n" + calls + "\n    return 0;\n}\n", encoding="utf-8")
        for command in (["clang", "-std=c11", str(driver), *target.link_options(),
                         *target.math_library(), "-o", str(program)], [str(program)]):
            result = subprocess.run(command, cwd=folder, capture_output=True, timeout=120)
            if result.returncode:
                raise AssertionError((result.returncode, result.stdout, result.stderr))


@contextmanager
def temporary_library(path):
    """Release the loader lock on a temporary DLL before removing its directory."""
    library = ctypes.CDLL(str(path))
    try:
        yield library
    finally:
        if sys.platform == "win32":
            from _ctypes import FreeLibrary
            FreeLibrary(library._handle)


def workload_results(directory, calls):
    """Run scalar workload exports without leaving the Windows DLL mapped."""
    if sys.platform != "win32":
        return [native_call(directory, name, args) for name, args in calls]
    root = Path(directory)
    manifest = json.loads((root / "module.json").read_text())
    results = []
    with temporary_library(root / "module.so") as library:
        for name, args in calls:
            spec = manifest[name]
            fn = getattr(library, spec["symbol"])
            fn.argtypes = [PYCTYPES[t] for t in spec["params"]]
            fn.restype = PYCTYPES[spec["return"]]
            results.append(fn(*args))
    return results
