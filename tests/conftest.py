"""pytest loads this before the tests. Other entry points start them through conformance.command."""
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.checks.conformance import no_core_dump

no_core_dump()

# What cannot run on a platform yet, and why (docs/guides/ci.md, "macOS and
# Windows"). A whole file is left out when it cannot even be imported there; a
# single test is skipped. pytest prints each entry with its reason at the end.
PLATFORM_GAPS = {
    "win32": {
        "tests/test_c_exports.py": "imports the POSIX resource module to turn off core dumps",
        "tests/test_dir_changes.py": "imports the POSIX resource module to limit file size",
        "tests/test_must_consume.py": "imports the POSIX resource module to limit the child",
        "tests/test_native_provider_runtime.py": "imports the POSIX resource module to turn off core dumps",
        "tests/test_native_provider_integration.py": "imports the POSIX resource module to turn off core dumps",
        "tests/test_checked_mul64_differential.py": "calls each native export in an os.fork child",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_foreign_reentry_through_public_guest_export_traps":
            "sets RLIMIT_CORE through preexec_fn, which Windows does not have",
    },
}
GAPS = PLATFORM_GAPS.get(sys.platform, {})


def pytest_ignore_collect(collection_path, config):
    """Leave out a file that cannot be imported on this platform."""
    name = collection_path.relative_to(ROOT).as_posix() if collection_path.is_relative_to(ROOT) else None
    return True if name in GAPS else None


def pytest_collection_modifyitems(config, items):
    for item in items:
        reason = GAPS.get(item.nodeid) or GAPS.get(f"tests/{item.nodeid}")
        if reason: item.add_marker(pytest.mark.skip(reason=f"platform gap on {sys.platform}: {reason}"))


def pytest_terminal_summary(terminalreporter):
    if not GAPS: return
    terminalreporter.section(f"platform gaps on {sys.platform}: {len(GAPS)}")
    for name, reason in GAPS.items(): terminalreporter.write_line(f"SKIP {name}: {reason}")
