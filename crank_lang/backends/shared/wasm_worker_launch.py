"""Launch a granted Node worker invocation with a separate report channel."""
import subprocess


def grant_arguments(*, read_files, write_files, read_dirs, write_dirs, stdin, stdout, stderr):
    arguments = []
    paths = (('--read-file', read_files), ('--write-file', write_files),
             ('--read-dir', read_dirs), ('--write-dir', write_dirs))
    for flag, grants in paths:
        for path in grants:
            arguments.extend((flag, path))
    for flag, granted in (('--stdin', stdin), ('--stdout', stdout), ('--stderr', stderr)):
        if granted:
            arguments.append(flag)
    return arguments


def run_granted(command, *, report, timeout, stdin, stdout, stderr):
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
