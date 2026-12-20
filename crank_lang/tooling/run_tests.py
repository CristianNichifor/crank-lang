"""crank test: which tests run, what each outcome means, and the compiled runners.

A trap ends the process or the Wasm instance it happens in, so on native every
test is a separate process and on Wasm an instance of its own in one Node process.
"""
from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile

from crank_lang.frontend.error_handlers import TRY_FAILED, TRY_FAILED_END

ROOT = Path(__file__).resolve().parents[2]
TIMEOUT = 15  # seconds for one test
WINDOWS_TRAPS = (0xC000001D, 0x80000003)  # illegal instruction, breakpoint
TRAP_REPORT = re.compile(r"(?:.*:\d+:\d+: )?error\[(R\d+)\]: .*")


# A failed try in a test prints one record between these words, then the test
# traps once its cleanup has run (error_handlers.report_try).
_TRY_RECORD = re.compile(f"{TRY_FAILED} (\\d+:\\d+) (.*?) {TRY_FAILED_END}\n", re.DOTALL)


@dataclass(frozen=True)
class Case:
    index: int
    name: str
    traps: str | None
    position: str


@dataclass(frozen=True)
class Outcome:
    """How a test body ended: ended is None when it returned."""
    ended: str | None = None
    code: str | None = None
    output: str = ""
    errors: str = ""
    # Allocations the test left live and their heap bytes, None where not known;
    # negative when it released more than it made.
    # Only a test that returned is judged: a trap releases nothing.
    leaked: int | None = None
    leaked_bytes: int | None = None


def cases(nodes, file):
    """The cases of checked or lowered test nodes, in declaration order."""
    return [Case(i, n.attrs.get("test_name", n.value), n.attrs.get("traps"),
                 f"{n.token.file or file}:{n.token.line}:{n.token.col}") for i, n in enumerate(nodes)]


def select(found, text, file):
    """(selected cases, the line that says so); text None selects every test."""
    if text is None: return found, None
    selected = [case for case in found if text in case.name]
    if not selected:
        raise ValueError(f"--filter {text!r} matches none of the {len(found)} tests in {file}")
    return selected, f"selected {len(selected)} of {len(found)} tests matching {text!r}"


def settle(case, outcome):
    """The outcome, with a failed try as its cause instead of the trap that ended the test."""
    record = _TRY_RECORD.search(outcome.output)
    if record is None: return outcome
    file = case.position.rsplit(":", 2)[0]
    return Outcome(f"{file}:{record[1]}: error: {record[2]}", None, _TRY_RECORD.sub("", outcome.output), outcome.errors)


def failure(case, outcome):
    """Why the outcome fails the case, or None when the test passed."""
    if case.traps is None: return outcome.ended or leak(outcome)
    if outcome.ended is None: return f"expected trap {case.traps}, but the test finished without a trap"
    if outcome.code == case.traps: return None
    return f"expected trap {case.traps}, got {outcome.ended}"


def leak(outcome):
    """How a test that returned left the live count other than it found it, or None."""
    if not outcome.leaked: return None
    count = f"{abs(outcome.leaked)} allocation{'s' if abs(outcome.leaked) > 1 else ''}"
    # Nothing is live before a test, so a lower count is storage released twice.
    if outcome.leaked < 0: return f"released {count} more than it made"
    return f"leaked {count}" + (f" ({outcome.leaked_bytes} bytes)" if outcome.leaked_bytes else "")


def failure_line(case, reason, backend):
    return f"  {case.position}: {case.name} [{backend}]: {reason}"


def summary(passed, total):
    return f"{passed}/{total} tests passed"


def _native_child(library, symbol, output, errors, leaks):
    import ctypes
    import faulthandler
    import os
    from crank_lang.tooling.child_process import no_core_dump
    no_core_dump()
    # An inherited handler would write after the trap report.
    faulthandler.disable()
    null = os.open(os.devnull, os.O_RDONLY)
    for source, target in ((null, 0), (output, 1), (errors, 2)): os.dup2(source, target)
    from crank_lang.tooling.native_test_child import invoke
    os.write(leaks, json.dumps(invoke(library, symbol)).encode())
    ctypes.CDLL(None).fflush(None)


def native_trap_status(status):
    """Clang trap instructions end executables by signal or Windows exception."""
    if sys.platform == "win32":
        return status in WINDOWS_TRAPS
    return status in (-signal.SIGILL, -signal.SIGTRAP)


def _subprocess_outcome(status, timeout, output, errors, receipt):
    # A native trap may escape ctypes (including one in another thread).
    exception = status in WINDOWS_TRAPS or (status == 1 and receipt == "null")
    if exception:
        return _reported_trap(output, errors) or Outcome("native exception without a trap report", None, output, errors)
    outcome = _native_outcome(status, timeout, output, errors)
    if outcome.ended is not None: return outcome
    if not receipt: return replace(outcome, ended="native test exited without returning")
    return replace(outcome, **_leaks(json.loads(receipt)))


def _run_native_subprocess(library, manifest, selected, timeout, lines=None):
    """No fork or inherited descriptors. Reap each child before reusing its DLL."""
    runner = Path(__file__).with_name("native_test_child.py").resolve()
    for case in selected:
        symbol = manifest[f"__test_{case.index}"]["symbol"]
        with tempfile.TemporaryDirectory() as folder:
            receipt = Path(folder) / "counts.json"
            extra = []
            if lines is not None:
                # The shared bitmap survives a trap or timeout. Never parse guest output as hits.
                bitmap = Path(folder) / "hits"
                bitmap.write_bytes(bytes(max(1, len(lines.slots))))
                extra.append(bitmap)
            with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
                try:
                    status = subprocess.run([sys.executable, "-I", "-S", runner, library, symbol, receipt, *extra],
                                            stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                                            timeout=timeout).returncode
                except subprocess.TimeoutExpired:
                    status = None
                output.seek(0)
                errors.seek(0)
                stdout, stderr = output.read(), errors.read()
            if sys.platform == "win32":
                # DLL entry points bypass the executable's binary stdio setup.
                stdout = stdout.replace(b"\r\n", b"\n")
                stderr = stderr.replace(b"\r\n", b"\n")
            if lines is not None: lines.collect(bitmap.read_bytes())
            counts = receipt.read_text(encoding="ascii") if receipt.exists() else ""
        yield case, _subprocess_outcome(status, timeout, stdout.decode(errors="replace"),
                                        stderr.decode(errors="replace"), counts)


def run_native(folder, manifest, selected, timeout=TIMEOUT):
    """Yield (case, outcome), each test in its own child process."""
    library = str(Path(folder).resolve() / "module.so")
    if sys.platform == "win32":
        yield from _run_native_subprocess(library, manifest, selected, timeout)
        return
    import ctypes
    import multiprocessing
    context = multiprocessing.get_context("fork")
    # A forked child inherits what this process has buffered but not yet written,
    # in Python and in C, and would write it as the test's own output.
    sys.stdout.flush()
    sys.stderr.flush()
    ctypes.CDLL(None).fflush(None)
    for case in selected:
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors, tempfile.TemporaryFile() as leaks:
            child = context.Process(target=_native_child, daemon=True, args=(
                library, manifest[f"__test_{case.index}"]["symbol"], output.fileno(), errors.fileno(),
                leaks.fileno()))
            child.start()
            child.join(timeout)
            late = child.is_alive()
            if late:
                child.kill()
                child.join()
            texts = []
            for stream in (output, errors, leaks):
                stream.seek(0)
                texts.append(stream.read().decode(errors="replace"))
            outcome = _native_outcome(None if late else child.exitcode, timeout, *texts[:2])
            if outcome.ended is None and texts[2]: outcome = replace(outcome, **_leaks(json.loads(texts[2])))
            yield case, outcome


def _leaks(counted):
    return {"leaked": counted[0], "leaked_bytes": counted[1]}


def _timeout_reason(timeout):
    return f"timed out waiting for a test result (--compiled-timeout-ms {round(timeout * 1000)})"


def _native_outcome(status, timeout, output, errors):
    if status is None: return Outcome(_timeout_reason(timeout), None, output, errors)
    if status == 0: return Outcome(None, None, output, errors)
    if status > 0: return Outcome(f"exit status {status}", None, output, errors)
    trap = _reported_trap(output, errors)
    if trap: return trap
    return Outcome(f"killed by {signal.Signals(-status).name} without a trap report", None, output, errors)


def _reported_trap(output, errors):
    # The trap report is the last thing a trapping process writes.
    lines = errors.rstrip("\n").split("\n")
    report = TRAP_REPORT.fullmatch(lines[-1])
    if report: return Outcome(lines[-1], report[1], output, "".join(line + "\n" for line in lines[:-1]))


def run_wasm(folder, manifest, selected, timeout=TIMEOUT):
    """Yield (case, outcome); a test that hangs or kills Node costs only itself."""
    remaining = list(selected)
    while remaining:
        names = [f"__test_{case.index}" for case in remaining]
        with tempfile.TemporaryFile() as errors:
            node = subprocess.Popen(["node", str(ROOT / "runtime/js/wasm-test.mjs"), str(folder), *names],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
            try:
                for line in _lines(node.stdout, timeout):
                    if line is None: break
                    result = json.loads(line)
                    report = result["report"] and TRAP_REPORT.fullmatch(result["report"])
                    yield remaining.pop(0), Outcome(result["report"] or result["message"], report[1] if report else None,
                                                    result["output"], result["errors"],
                                                    **_leaks(result["leaked"] or (None, None)))
                else: line = ""
            finally:
                node.kill()
                node.wait()
                node.stdout.close()
            if remaining:
                errors.seek(0)
                ended = _timeout_reason(timeout) if line is None else "the Wasm host stopped"
                yield remaining.pop(0), Outcome(ended, errors=errors.read().decode(errors="replace"))


def _lines(stream, timeout):
    """Yield the lines of a pipe, then None if the next one is not complete in time."""
    import os
    import select as waiting
    import sys
    import time
    if sys.platform == "win32":
        yield from _lines_by_thread(stream, timeout)
        return
    buffered, deadline = b"", time.monotonic() + timeout
    while True:
        ready, _, _ = waiting.select([stream], [], [], max(0, deadline - time.monotonic()))
        if not ready:
            yield None
            return
        data = os.read(stream.fileno(), 65536)
        if not data: return
        *complete, buffered = (buffered + data).split(b"\n")
        for line in complete:
            yield line
            deadline = time.monotonic() + timeout


def _lines_by_thread(stream, timeout):
    """_lines for Windows, whose select() takes sockets only: a thread reads the pipe."""
    import queue
    import threading
    lines, end = queue.Queue(), object()
    def read():
        for line in iter(stream.readline, b""):
            # A line that is not complete when the pipe ends is dropped, as _lines does.
            if line.endswith(b"\n"): lines.put(line[:-1])
        lines.put(end)
    threading.Thread(target=read, daemon=True).start()
    while True:
        try: line = lines.get(timeout=timeout)
        except queue.Empty:
            yield None
            return
        if line is end: return
        yield line


RUNNERS = {"native": run_native, "wasm": run_wasm, "direct-wasm": run_wasm}


def run_compiled(backend, folder, manifest, selected, show, show_error, *, timeout_ms=None, native_lines=None):
    """Run the selected tests of one compiled backend; return its failure lines."""
    failed = []
    timeout = TIMEOUT if timeout_ms is None else timeout_ms / 1000
    if native_lines is not None:
        assert backend == "native"
        outcomes = _run_native_subprocess(Path(folder).resolve() / "module.so", manifest, selected, timeout, native_lines)
    else:
        outcomes = RUNNERS[backend](folder, manifest, selected, timeout)
    for case, outcome in outcomes:
        outcome = settle(case, outcome)
        reason = failure(case, outcome)
        if outcome.output: show(outcome.output, end="")
        if reason is not None:
            if outcome.errors: show_error(outcome.errors, end="")
            show_error(reason)
            failed.append(failure_line(case, reason, backend))
        show(f"{'PASS' if reason is None else 'FAIL'} [{backend}] {case.name}")
    if selected: show(f"[{backend}] {summary(len(selected) - len(failed), len(selected))}")
    return failed
