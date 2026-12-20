"""Runs the C compiler so that nothing it started goes on after it is stopped.

Clang starts its linker as a child, which subprocess.run leaves behind at a
timeout. Each compiler has a process group of its own here. A Ctrl-C in the
terminal does not reach that group, so a build that is interrupted calls stop_all.
"""
from contextvars import ContextVar
import os
import signal
from subprocess import PIPE, CompletedProcess, Popen

_running = set()
_generation = object()
_worker_generation = ContextVar("compiler_generation")


def worker(function):
    """Bind queued work to the cancellation generation of its submitter."""
    generation = _worker_generation.get(_generation)

    def invoke(*args):
        token = _worker_generation.set(generation)
        try:
            return function(*args)
        finally:
            _worker_generation.reset(token)
    return invoke


def run(command, *, input=None, stdin=None, capture_output=False, text=None, timeout=None,
        check=False, cwd=None, env=None):
    """subprocess.run, except that a timeout or an interrupt ends the children of the command too."""
    generation = _worker_generation.get(_generation)
    if generation is not _generation:
        raise KeyboardInterrupt
    output = PIPE if capture_output else None
    with Popen(command, stdin=stdin if input is None else PIPE, stdout=output, stderr=output, text=text,
               cwd=cwd, env=env, process_group=0) as process:
        try:
            _running.add(process.pid)
            # Popen releases the GIL. If stop_all missed this process group
            # while it was starting, stop it ourselves before waiting.
            if generation is not _generation:
                raise KeyboardInterrupt
            out, errors = process.communicate(input, timeout=timeout)
        except BaseException:
            _stop(process.pid)
            raise
        finally: _running.discard(process.pid)
    done = CompletedProcess(command, process.returncode, out, errors)
    if check: done.check_returncode()
    return done


def stop_all():
    """Cancel queued and starting compilers before stopping registered groups."""
    global _generation
    _generation = object()
    for group in tuple(_running): _stop(group)


def _stop(group):
    try: os.killpg(group, signal.SIGKILL)
    except ProcessLookupError: pass
