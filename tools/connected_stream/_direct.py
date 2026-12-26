"""crank-stream --direct: connect to the named endpoints and hand the sockets themselves to a native program.

The other modes put a relay between the program and its connection. A program that waits with a deadline or speaks TLS
itself (libraries/tls) needs the socket: net.take_grants gives it. The launcher alone chooses where to connect."""
import argparse
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time

# As many as the table of net.take_grants has (core/net.crk, GrantReady).
SLOTS = 8


def asked(own):
    """Whether these arguments of crank-stream, without those of the program, ask for this mode."""
    return '--direct' in own


def parser():
    made = argparse.ArgumentParser(prog='crank-stream', allow_abbrev=False,
                                   usage='%(prog)s --direct (--connect ENDPOINT | --resolve NAME:PORT) '
                                   '[options] source [-- ARGS ...]',
                                   description='Connect and give the sockets to a native Crank program that uses net.take_grants.')
    made.add_argument('source', type=Path)
    made.add_argument('--direct', action='store_true', help='hand over the sockets themselves and relay nothing (Linux and macOS)')
    target = made.add_mutually_exclusive_group(required=True)
    target.add_argument('--connect', action='append', metavar='ENDPOINT',
                        help=f'connect to this numeric IPv4:port or [IPv6]:port (up to {SLOTS}, for slot 0, 1 ..)')
    target.add_argument('--resolve', metavar='NAME:PORT',
                        help='resolve one name and pass its original spelling as the first guest argument')
    made.add_argument('--allow-address', action='append', metavar='IP_OR_CIDR',
                      help='permit a numeric destination address or range for --resolve (repeatable, one family)')
    made.add_argument('--resolve-attempts', type=int, metavar='N',
                      help='limit --resolve to 1–8 TCP connection attempts')
    made.add_argument('--files', type=Path, metavar='DIR', help='an existing folder as the working directory of the program')
    made.add_argument('--output', type=Path, metavar='FILE',
                      help='publish the program stdout to FILE only if the program exits zero')
    made.add_argument('--clock', action='store_true', help='grant the clocks')
    made.add_argument('--allow-c', action='append', default=[], metavar='NAME',
                      help='let this library of the program use C and unsafe code, which no other grant then limits (repeatable)')
    made.add_argument('--network', action='store_true', help='implied by --direct')
    made.add_argument('--backend', choices=['interpreter', 'native', 'wasm', 'direct-wasm'], default='native')
    made.add_argument('--timeout', type=float, default=30,
                      help='seconds for --resolve and the guest together, or per --connect and again for the guest (default 30)')
    return made


def checked_program(path, clock, files, allow_c):
    """The lowered program, refused if it uses anything that was not granted."""
    if __package__: from ._listen import lowered
    else: from _listen import lowered
    typed, used = lowered(path, allow_c)
    if 'network' not in used: raise PermissionError('--direct requires a program using core:net')
    allowed = {'input', 'output', 'network', 'args'}
    if clock: allowed.add('clock')
    if files: allowed.add('files')
    denied = used - allowed
    if denied or not allow_c and typed.source_native_only_token is not None:
        raise PermissionError('stream program has forbidden effects: ' + ', '.join(sorted(denied) or ['native-only feature']))
    return typed


def check_output(destination):
    try:
        mode = destination.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        raise OSError(f'--output {destination}: not a regular file')


@contextmanager
def stage_output(destination):
    check_output(destination)
    with NamedTemporaryFile(dir=destination.parent, prefix='.crank-output-', delete=False) as file:
        try:
            yield file
        finally:
            Path(file.name).unlink(missing_ok=True)


def main(own, arguments):
    if __package__:
        from ._listen import LOOK, Stops
        from ._resolved import ResolveGrant, remaining
        from .run import Fault, endpoint, guest_directory, outbound_stream, peer_grant
    else:
        from _listen import LOOK, Stops
        from _resolved import ResolveGrant, remaining
        from run import Fault, endpoint, guest_directory, outbound_stream, peer_grant
    made = parser()
    args = made.parse_args(own)
    if args.backend != 'native': made.error('--direct requires --backend native')
    if sys.platform not in ('linux', 'darwin'): made.error('--direct requires Linux or macOS')
    if len(args.connect or ()) > SLOTS: made.error(f'at most {SLOTS} --connect are allowed')
    if not 0 < args.timeout <= 86400: made.error('use a timeout in (0, 86400]')
    if args.files is not None and not args.files.is_dir(): made.error(f'--files {args.files}: not an existing folder')
    grant = None
    if args.resolve is not None:
        if args.resolve_attempts is None: made.error('--resolve requires --resolve-attempts')
        try:
            grant = ResolveGrant(args.resolve, args.allow_address, args.resolve_attempts)
        except ValueError as exc:
            made.error(str(exc))
    elif args.allow_address is not None or args.resolve_attempts is not None:
        made.error('--allow-address and --resolve-attempts require --resolve')
    stops = Stops()
    signal.signal(signal.SIGTERM, stops)
    signal.signal(signal.SIGINT, stops)
    # The terminal was closed. nohup ignores this signal, and it stays ignored.
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN: signal.signal(signal.SIGHUP, stops)
    try:
        policies = [(peer_grant(text), endpoint(text)) for text in args.connect or ()]
        typed = checked_program(args.source.resolve(), args.clock, args.files is not None, args.allow_c)
        with ExitStack() as session:
            output = session.enter_context(stage_output(args.output)) if args.output is not None else None
            folder = Path(session.enter_context(guest_directory()))
            if grant is None:
                handoff = [session.enter_context(outbound_stream(policy.connect(place), policy, args.timeout))
                           for policy, place in policies]
                for stream in handoff: stream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            else:
                # The build embeds descriptor numbers. Reserve slot 0 so compilation can
                # finish before starting the deadline or contacting any resolver or peer.
                reserved = session.enter_context(open(os.devnull, 'rb'))
                handoff = [reserved]
            descriptors = tuple(resource.fileno() for resource in handoff)
            from crank_lang.backends.c.backend import build
            from crank_lang.backends.c.native_build import host_target
            build(typed, folder, target='native', _network_grants=descriptors)
            end = None
            if grant is not None:
                end = time.monotonic() + args.timeout
                with ExitStack() as dialing:
                    stream = grant.connect(dialing, end)
                    stream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    os.dup2(stream.fileno(), reserved.fileno(), inheritable=False)
                arguments = [grant.name, *arguments]
            # No signal interrupts the start or the wait, so the program is never left behind.
            stops.hold()
            if stops.first is not None: raise SystemExit(128 + stops.first)
            if end is not None: remaining(end)
            # Never the build folder with --files: the program would reach its own binary.
            with subprocess.Popen([folder / host_target().program_name, *arguments], cwd=args.files or folder,
                                  pass_fds=descriptors, stdout=output) as child:
                try:
                    for resource in handoff: resource.close()
                    if end is None: end = time.monotonic() + args.timeout
                    status = None
                    while status is None:
                        if stops.first is not None: raise SystemExit(128 + stops.first)
                        budget = remaining(end) if grant is not None else end - time.monotonic()
                        if budget <= 0: raise subprocess.TimeoutExpired(child.args, args.timeout)
                        try: status = child.wait(timeout=min(LOOK, budget))
                        except subprocess.TimeoutExpired: pass
                finally:
                    if child.poll() is None: child.kill()
            if stops.first is not None: raise SystemExit(128 + stops.first)
            if status == 0 and output is not None:
                os.fsync(output.fileno())
                output.close()
                check_output(args.output)
                if stops.first is not None: raise SystemExit(128 + stops.first)
                Path(output.name).replace(args.output)
            return status if status >= 0 else 128 - status
    except subprocess.TimeoutExpired:
        made.exit(1, 'connected stream: the program was stopped after --timeout\n')
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors='replace') if isinstance(exc.stderr, bytes) else exc.stderr
        made.exit(1, f'connected stream: {detail or exc}\n')
    except (OSError, ValueError, subprocess.SubprocessError, Fault) as exc:
        made.exit(1, f'connected stream: {exc}\n')
