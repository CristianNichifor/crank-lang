"""Run a Crank guest with one exact hostname and family lookup grant."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

if __package__:
    from . import run
    from ._names import _name
    from ._resolver import failure
else:
    import run
    from _names import _name
    from _resolver import failure


def system_lookup(name, family):
    # getaddrinfo has no portable cancellation API. Kill and reap the
    # isolated worker on timeout without leaving a blocked thread behind.
    try:
        output = subprocess.check_output(
            [sys.executable, '-I', Path(__file__).with_name('_resolver.py'), name, str(family)],
            stdin=subprocess.DEVNULL, timeout=5)
    except subprocess.TimeoutExpired:
        return failure(5)
    except (OSError, subprocess.CalledProcessError):
        return failure(2)
    return output if len(output) == 130 else failure(2)


def answer(frame, name, family, lookup):
    if (len(frame) != 256 or frame[0] != 3 or frame[1] != family
            or frame[2] != len(name) or frame[3:].lower() != name.encode().ljust(253, b'\0')):
        return failure(1)
    return lookup(name, family)


def launch(path, backend, name, family, *, lookup=system_lookup):
    name = _name(name)
    if type(family) is not int or family not in (4, 6):
        raise ValueError('expected address family 4 or 6')
    args = SimpleNamespace(backend=backend, network=True, poll_peers=False)
    with ExitStack() as session:
        prepared = run.prepare_session(args, Path(path).resolve(), session, request=True)
        with run.running_guest(prepared) as child:
            read = run._request_reader(child.stdout)
            deadline = time.monotonic() + 15
            frame = bytearray()
            while len(frame) < 256:
                budget = deadline - time.monotonic()
                if budget <= 0:
                    raise TimeoutError('resolver request timed out')
                chunk = read(256 - len(frame), budget)
                if chunk is None:
                    continue
                if not chunk:
                    raise PermissionError('missing or incomplete resolver request')
                frame.extend(chunk)
                if frame[0] != 3:
                    break
            reply = answer(frame, name, family, lookup)
            if child.stdin.write(reply) != len(reply):
                raise OSError('short resolver reply')
            child.stdin.close()
            try:
                code = child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                raise TimeoutError('resolver guest timed out') from None
            if reply[0] == 1:
                raise PermissionError('resolver request not granted')
            return code


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('source', type=Path)
    parser.add_argument('--backend', choices=('interpreter', 'native', 'wasm', 'direct-wasm'),
                        default='interpreter')
    parser.add_argument('--name', required=True)
    parser.add_argument('--family', required=True, type=int, choices=(4, 6))
    args = parser.parse_args()
    try:
        return launch(args.source, args.backend, args.name, args.family)
    except (OSError, ValueError, run.Fault) as exc:
        parser.exit(1, f'resolver: {exc}\n')


if __name__ == '__main__':
    sys.exit(main())
