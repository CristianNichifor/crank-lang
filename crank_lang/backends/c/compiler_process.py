"""Runs the C compiler so that nothing it started goes on after it is stopped.

Clang starts its linker as a child, which subprocess.run leaves behind at a
timeout. Each compiler has a process group of its own here. A Ctrl-C in the
terminal does not reach that group, so a build that is interrupted calls stop_all.
"""
import os
import signal
from subprocess import PIPE, CompletedProcess, Popen

_running = set()


def run(command, *, input=None, stdin=None, capture_output=False, text=None, timeout=None, check=False, cwd=None):
    """subprocess.run, except that a timeout or an interrupt ends the children of the command too."""
    output = PIPE if capture_output else None
    with Popen(command, stdin=stdin if input is None else PIPE, stdout=output, stderr=output, text=text,
               cwd=cwd, process_group=0) as process:
        _running.add(process.pid)
        try: out, errors = process.communicate(input, timeout=timeout)
        except BaseException:
            _stop(process.pid)
            raise
        finally: _running.discard(process.pid)
    done = CompletedProcess(command, process.returncode, out, errors)
    if check: done.check_returncode()
    return done


def stop_all():
    """End every compiler that a thread of this process waits for."""
    for group in tuple(_running): _stop(group)


def _stop(group):
    try: os.killpg(group, signal.SIGKILL)
    except ProcessLookupError: pass
