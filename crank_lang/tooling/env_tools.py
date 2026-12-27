"""Report local tool paths and versions without compiling or running a project."""
from pathlib import Path
import platform
import shutil
import subprocess
import sys

from crank_lang.tooling import version_info


def _banner_ready(stream):
    """The version process exited, but a descendant may still hold its stdout."""
    if sys.platform == "win32":
        import _winapi
        import msvcrt
        available, _ = _winapi.PeekNamedPipe(msvcrt.get_osfhandle(stream.fileno()), 0)
        return bool(available)
    import selectors
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        return bool(selector.select(0))


def _version(path):
    """First nonempty line from a short version query, if available."""
    try:
        # A normal version banner fits in one pipe. A tool that fills the
        # pipe instead of exiting times out without buffering all its output.
        with subprocess.Popen([path, "--version"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
            try:
                if process.wait(timeout=1) != 0:
                    return None
            except subprocess.TimeoutExpired:
                process.kill()
                return None
            if not _banner_ready(process.stdout):
                return None
            banner = process.stdout.read1(4096).decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in banner.splitlines():
        # Keep a version banner on one printable line in the text report.
        text = "".join(c if c.isprintable() else " " for c in line).strip()
        if text:
            return text[:256]
    return None


def _tool(name):
    try:
        found = shutil.which(name)
    except OSError:
        found = None
    if not found:
        return {"path": None, "version": None}
    # LLD dispatches on the invoked name. Preserve the alias, even for
    # a relative PATH entry, instead of resolving the symlink.
    path = str(Path(found).absolute())
    return {"path": path, "version": _version(path)}


def tool_report(root):
    """Build tools and additional runners for the usual host backends.

    Discovery on PATH says nothing about SDKs, target support or whether
    the compiler driver would select a different linker beside itself.
    """
    from crank_lang.backends.c.native_build import host_target

    linker = host_target().system_linker
    tools = {"python": {"path": str(Path(sys.executable).absolute()) if sys.executable else None,
                        "version": platform.python_version()}}
    for name in ("clang", linker, "wasm-ld", "node"):
        tools[name] = _tool(name)
    backends = {
        "interpreter": {"tools": ["python"], "run_tools": []},
        "native": {"tools": ["python", "clang", linker], "run_tools": []},
        "wasm": {"tools": ["python", "clang", "wasm-ld"], "run_tools": ["node"]},
        "direct-wasm": {"tools": ["python"], "run_tools": ["node"]},
    }
    return {"toolchain": version_info.report(root), "tools": tools, "backends": backends}
