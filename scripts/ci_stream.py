"""Tee one correctness subprocess without buffering its output until exit."""
from dataclasses import dataclass
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time


@dataclass(frozen=True)
class StreamResult:
    returncode: int
    child_returncode: int
    timed_out: bool
    errors: tuple[str, ...] = ()


def _write(stream, data):
    stream = getattr(stream, 'buffer', stream)
    try:
        stream.write(data)
    except TypeError:
        stream.write(data.decode('utf-8', errors='replace'))
    stream.flush()


def run(command, *, cwd, timeout, stdout_log, stderr_log, stdout=None,
        stderr=None, heartbeat_seconds=30, label='phase'):
    """Drain both pipes through logs and console until exit or group timeout.

    The deadline also covers inherited pipes held by a descendant after the
    leader exits. Heartbeats describe this outer process, not buffered output
    inside a child. Logs contain only the exact corresponding child bytes.
    """
    if timeout <= 0 or heartbeat_seconds <= 0:
        raise ValueError('Timeout and heartbeat interval must be positive')
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    errors = []
    stderr_lock = threading.Lock()
    changed = threading.Event()
    deadline = time.monotonic() + timeout
    next_heartbeat = time.monotonic() + heartbeat_seconds

    def pump(pipe, log, console, lock):
        log_ok = console_ok = True
        try:
            while chunk := os.read(pipe.fileno(), 65536):
                if log_ok:
                    try:
                        log.write(chunk)
                        log.flush()
                    except OSError as error:
                        errors.append(f'log output: {error}')
                        log_ok = False
                if console_ok:
                    try:
                        with lock:
                            _write(console, chunk)
                    except (OSError, ValueError) as error:
                        errors.append(f'console output: {error}')
                        console_ok = False
        except OSError as error:
            errors.append(f'read output: {error}')
        finally:
            pipe.close()
            changed.set()

    # Open logs before spawning, so launch failures also leave evidence paths.
    with Path(stdout_log).open('wb') as out, Path(stderr_log).open('wb') as err:
        process = subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True, bufsize=0)
        threads = [threading.Thread(target=pump, args=(process.stdout, out, stdout, threading.Lock()), daemon=True),
                   threading.Thread(target=pump, args=(process.stderr, err, stderr, stderr_lock), daemon=True)]
        for thread in threads:
            thread.start()
        timed_out = False
        while process.poll() is None or any(thread.is_alive() for thread in threads):
            now = time.monotonic()
            if now >= deadline:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                break
            if now >= next_heartbeat:
                try:
                    with stderr_lock:
                        _write(stderr, f'[ci] {label} still running; nested commands may buffer output\n'.encode())
                except (OSError, ValueError) as error:
                    errors.append(f'progress output: {error}')
                next_heartbeat = now + heartbeat_seconds
            changed.wait(min(0.1, deadline - now))
            changed.clear()
        process.wait()
        for thread in threads:
            thread.join()
    code = 124 if timed_out else 1 if errors else process.returncode
    return StreamResult(code, process.returncode, timed_out, tuple(errors))
