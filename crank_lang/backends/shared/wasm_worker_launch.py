"""Launch a granted Node worker invocation with a separate report channel."""
from contextlib import ExitStack
import os
import stat
import subprocess
import sys


def grant_arguments(*, read_files, read_dirs, write_dirs, stdin, stdout, stderr):
    arguments = []
    paths = (('--read-file', read_files),
             ('--read-dir', read_dirs), ('--write-dir', write_dirs))
    for flag, grants in paths:
        for path in grants:
            arguments.extend((flag, path))
    for flag, granted in (('--stdin', stdin), ('--stdout', stdout), ('--stderr', stderr)):
        if granted:
            arguments.append(flag)
    return arguments


def _macos_nonblocking(resources, fd):
    # dup and /dev/fd share the inherited file status flags on macOS.
    # Restore them only once Node and all its worker threads have stopped.
    try:
        mode = os.fstat(fd).st_mode
        if not (stat.S_ISFIFO(mode) or stat.S_ISCHR(mode)):
            return False
        blocking = os.get_blocking(fd)
        if blocking:
            os.set_blocking(fd, False)
            resources.callback(os.set_blocking, fd, True)
        return True
    except OSError:
        return False


def run_granted(command, *, report, timeout, stdin, stdout, stderr):
    command = list(command)
    with ExitStack() as resources:
        if sys.platform == 'darwin':
            for fd, granted in enumerate((stdin, stdout, stderr)):
                if granted and _macos_nonblocking(resources, fd):
                    command.extend(('--nonblocking-stream', str(fd)))
        if sys.platform == 'win32':
            from .wasm_worker_windows import run_windows
            result = run_windows(resources, command, report, timeout, stdin, stdout, stderr)
        else:
            result = subprocess.run([*command, '--report-file', report],
                                    stdin=None if stdin else subprocess.DEVNULL,
                                    stdout=None if stdout else subprocess.DEVNULL,
                                    stderr=None if stderr else subprocess.PIPE,
                                    encoding='utf-8', errors='replace', timeout=timeout)
    if result.returncode:
        raise ValueError((result.stderr or '').strip() or f'node exited with {result.returncode}')
    if not report.is_file():
        raise ValueError('missing Wasm worker report')
    output = report.read_text(encoding='utf-8')
    if not output.strip():
        raise ValueError('missing Wasm worker report')
    return output
