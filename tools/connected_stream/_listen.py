"""crank-stream --listen: bind, listen and hand the open listener to a native program (core:listener, core:server).

The launcher owns the address: it binds the exact numeric endpoint, starts the program with the
listening socket and the rule for its peers, and keeps no copy. The program can only accept.
docs/design/listener-design.md, slices L1 and L2, and docs/design/large-servers-design.md, slices S1 to S3.
"""
import argparse
from contextlib import ExitStack
import ipaddress
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

# The table of core:listener has eight places (core/listener.crk, PLACES).
PLACES = 8
# Keep the requested table size in step with uni_serve_most in c_server_runtime.h.
LINUX_SERVER_PLACES = 1_000_000
MACOS_SERVER_PLACES = 10_000
WINDOWS_SERVER_PLACES = 512
# What a server may hold beside its connections: the standard streams, the door, files of the program.
SPARE_DESCRIPTORS = 64
# Bytes that the system takes from one client before the program reads them. Left alone, Linux goes up to 6 MiB.
RECEIVE_BUFFER = 65536
# Seconds between SIGTERM and SIGKILL for a program with core:server.
STOP_TIMEOUT = 10
RANGES = 8
# Clients that the program has not accepted yet wait here; beyond it the kernel refuses them.
BACKLOG = 128
VARIABLE = 'CRANK_LISTEN'
SERVER_VARIABLE = 'CRANK_SERVE'
NATIVE_ONLY = ('--listen requires --backend native: the interpreter and the Wasm backends have no listener, '
               'and listener.open gives ListenerUnavailable there')


def local_endpoint(text):
    """(family, address, port) of an exact numeric endpoint; port 0 asks the system for a free one."""
    host, separator, port = text.rpartition(':')
    if (not separator or not port.isascii() or not port.isdecimal() or len(port) > 5 or int(port) > 65535
            or (port != '0' and port.startswith('0'))):
        raise ValueError('--listen expects IPv4:port or [IPv6]:port with a port from 0 to 65535')
    if '%' in host:
        raise ValueError('scoped endpoints are unsupported')
    if host.startswith('[') and host.endswith(']'):
        address = ipaddress.IPv6Address(host[1:-1])
        if address.ipv4_mapped is not None:
            raise ValueError('--listen: write the IPv4 address, not its form inside IPv6')
    else:
        address = ipaddress.IPv4Address(host)
    if address.is_unspecified:
        raise ValueError('wildcard addresses are unsupported')
    return (socket.AF_INET if address.version == 4 else socket.AF_INET6), address, int(port)


def peer_ranges(texts, address):
    """The ranges as networks of the listener's family. There is no default: anyone is 0.0.0.0/0 or ::/0."""
    if not texts:
        raise ValueError('--listen requires --accept-from RANGE; anyone must be typed as 0.0.0.0/0 (IPv6: ::/0)')
    if len(texts) > RANGES:
        raise ValueError(f'at most {RANGES} --accept-from ranges are allowed')
    ranges = []
    for text in texts:
        if '/' not in text or len(text) > 49 or '%' in text:
            raise ValueError(f'--accept-from {text}: expected ADDRESS/LENGTH')
        network = ipaddress.ip_network(text, strict=False)
        if network.version != address.version:
            # The listener takes peers of its own family alone, so such a range could admit nobody.
            raise ValueError(f'--accept-from {text}: the listener is IPv{address.version}, so a range of the other family admits nobody')
        if network.version == 6 and network.prefixlen >= 96 and network.network_address.ipv4_mapped is not None:
            raise ValueError(f'--accept-from {text}: IPv4 peers are named by an IPv4 range on an IPv4 listener')
        ranges.append(network)
    return ranges


def grant_text(number, places, address, port, ranges, per_address=None):
    """The one variable that the runtime reads (runtime/c/c_listener_runtime.h, runtime/c/c_server_runtime.h).
    That of core:server says as well how many connections one address may have."""
    places = [str(places)] if per_address is None else [str(places), str(per_address)]
    words = ['1' if per_address is None else '2', str(number), *places, str(port), address.compressed]
    words.extend(f'{network.network_address.compressed}/{network.prefixlen}' for network in ranges)
    return ','.join(words)


def bound_listener(family, address, port, server_places=0):
    """A listening TCP socket on exactly this endpoint, for this family alone.

    With server_places, for a server with so many: its clients inherit the receive buffer."""
    listener = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    try:
        if os.name == 'nt':
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        if server_places:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RECEIVE_BUFFER)
        listener.bind((address.compressed, port))
        # The system cuts this to its own limit (net.core.somaxconn).
        listener.listen(max(BACKLOG, server_places))
    except BaseException:
        listener.close()
        raise
    return listener


def server_places():
    """Only Linux has the larger table. Unsupported hosts still report NoBackend."""
    if sys.platform == 'win32': return WINDOWS_SERVER_PLACES
    return LINUX_SERVER_PLACES if sys.platform == 'linux' else MACOS_SERVER_PLACES


def allow_descriptors(places, experimental_windows_server=False):
    """Raise the soft limit of this process, which its child inherits, to what so many connections need."""
    if sys.platform == 'win32' and experimental_windows_server:
        if not 1 <= places <= WINDOWS_SERVER_PLACES:
            raise ValueError(f'Windows supports up to {WINDOWS_SERVER_PLACES} connections')
        return
    if sys.platform not in ('linux', 'darwin'):
        raise ValueError('core:server runs on Linux and macOS only by default. Windows requires '
                         '--experimental-windows-server. Elsewhere server.open gives NoBackend')
    import resource
    # The macOS stop handler wakes kqueue through a dedicated pipe.
    needed = places + SPARE_DESCRIPTORS + (2 if sys.platform == 'darwin' else 0)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft == resource.RLIM_INFINITY or soft >= needed: return
    if hard != resource.RLIM_INFINITY and hard < needed:
        raise ValueError(f'--max-connections {places} needs {needed} open descriptors, and the hard limit is {hard} (ulimit -Hn)')
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (needed, hard))
    except (OSError, ValueError) as exc:
        # macOS can enforce a system ceiling below an unlimited hard limit.
        raise ValueError(f'--max-connections {places} needs {needed} open descriptors, '
                         f'but raising the soft limit from {soft} failed ({exc})') from exc


def lowered(path, allow_c=()):
    """The checked program and the host facilities that main can reach."""
    if __package__:
        from .run import compile_path, lower, native_owners, used_effects, HostUses
    else:
        from run import compile_path, lower, native_owners, used_effects, HostUses
    _, checker, diagnostics, _ = compile_path(path, target='native')
    if diagnostics:
        raise ValueError(f'{diagnostics[0].code}: {diagnostics[0].message}')
    checker.program_only = True
    checker.include_tests = False
    owners = native_owners(checker) if allow_c else frozenset()
    typed = lower(checker)
    if 'main' not in typed.functions:
        raise ValueError('a main function is required')
    return typed, used_effects(HostUses(typed), checker, owners, allow_c)


def serves(typed):
    """Whether the program holds its connections in core:server, and not in core:listener."""
    if __package__:
        from .run import HostUses
    else:
        from run import HostUses
    graph = HostUses(typed)
    found = {graph.direct(fn)[0]['listen'][0] for fn in graph.reachable(['main']) if 'listen' in graph.direct(fn)[0]}
    if len(found) > 1:
        raise PermissionError('a program uses core:listener or core:server, not both: there is one listener')
    return 'host_net_serve' in found


def checked_program(path, clock, files, check=lambda server: None, allow_c=()):
    """The lowered program, refused unless it uses a listener and nothing that was not granted.
    check hears whether the listener is that of core:server, before the other permissions."""
    typed, used = lowered(path, allow_c)
    if 'listen' not in used:
        raise PermissionError('--listen requires a program using core:listener or core:server')
    check(serves(typed))
    # The arguments are those after --, and none without it.
    allowed = {'input', 'output', 'network', 'listen', 'args'}
    if clock: allowed.add('clock')
    if files: allowed.add('files')
    denied = used - allowed
    if denied or not allow_c and typed.source_native_only_token is not None:
        raise PermissionError('stream program has forbidden effects: ' + ', '.join(sorted(denied) or ['native-only feature']))
    return typed


def built(typed, folder):
    """The native program in folder. Nothing of the grant is compiled in: one build serves every address."""
    from crank_lang.backends.c.backend import build
    from crank_lang.backends.c.native_build import host_target
    build(typed, folder, target='native', native_simd=False)
    return Path(folder) / host_target().program_name


def start(program, arguments, cwd, listener, text, variable=VARIABLE, **options):
    """Start the program with the listener and nothing else of this process. The caller closes its own copy."""
    if os.name == 'nt':
        return start_windows(program, arguments, cwd, listener, text, options, variable)
    return subprocess.Popen([program, *arguments], cwd=cwd, stdin=subprocess.DEVNULL, env={**os.environ, variable: text},
                            pass_fds=(listener.fileno(),), **options)


class Stops:
    """What SIGTERM and SIGINT do to this launcher, from its first line to its last.

    The first one counts and later ones change nothing. It ends the launcher with SystemExit, so
    that everything that is open is given back, until hold() says that somebody looks at first."""
    def __init__(self):
        self.first, self.held = None, False

    def __call__(self, number, _=None):
        if self.first is not None: return
        self.first = number
        if not self.held: raise SystemExit(128 + number)

    def hold(self): self.held = True


# Seconds until a signal or the end of --timeout is seen. The end of the program is seen sooner.
LOOK = 0.1


def launch(program, arguments, cwd, listener, text, timeout, variable=VARIABLE, stop_timeout=None, stops=None):
    """Run the program to its end; its exit status.

    With stop_timeout, a signal to this process or the end of timeout asks the program to stop
    with SIGTERM or a Windows event, and it gets so many seconds for it. Without, it is ended at once. No signal
    interrupts any of this, so the program is never left behind."""
    if stops is None: stops = Stops()
    stops.hold()
    late = False
    with start(program, arguments, cwd, listener, text, variable) as child:
        try:
            # The program has the only listener now: a client that comes after its end is refused.
            listener.close()
            end = None if timeout is None else time.monotonic() + timeout
            status = None
            while status is None:
                late = end is not None and time.monotonic() >= end
                if stops.first is not None or late: status = ended(child, stop_timeout)
                else:
                    try: status = child.wait(timeout=LOOK)
                    except subprocess.TimeoutExpired: pass
        finally:
            try:
                if child.poll() is None:
                    child.kill()
            finally:
                close_server_event(child)
    if late: raise subprocess.TimeoutExpired(program, timeout)
    if stops.first is not None and stop_timeout is None: raise SystemExit(128 + stops.first)
    return status if status >= 0 else 128 - status


def ended(child, stop_timeout):
    """End the program and give its status. A stop_timeout is the time that it gets to do so itself."""
    if stop_timeout is not None:
        event = getattr(child, '_crank_server_event', None) if os.name == 'nt' else None
        if event is None:
            child.terminate()
        else:
            import ctypes
            signal_event = ctypes.WinDLL('kernel32', use_last_error=True).SetEvent
            signal_event.argtypes = (ctypes.c_void_p,)
            signal_event.restype = ctypes.c_int
            if not signal_event(event): raise ctypes.WinError(ctypes.get_last_error())
        try: return child.wait(timeout=stop_timeout)
        except subprocess.TimeoutExpired: pass
    child.kill()
    status = child.wait()
    if stop_timeout is not None:
        print(f'crank-stream: the program did not stop within {stop_timeout:g} s and was killed', file=sys.stderr, flush=True)
    return status


def close_server_event(child):
    """Release our copy of the Windows stop event after the child has finished."""
    if os.name == 'nt' and getattr(child, '_crank_server_event', None) is not None:
        import _winapi
        _winapi.CloseHandle(child._crank_server_event)
        child._crank_server_event = None


def start_windows(program, arguments, cwd, listener, text, options, variable=VARIABLE):
    """Share the Winsock record through a private pipe. Servers also inherit a manual-reset stop event."""
    import _winapi
    import msvcrt

    child = event = None
    try:
        with ExitStack() as sharing:
            handle, sink = _winapi.CreatePipe(None, 32768)
            sharing.callback(_winapi.CloseHandle, handle)
            try:
                sink_fd = msvcrt.open_osfhandle(sink, os.O_WRONLY | os.O_BINARY)
            except OSError:
                _winapi.CloseHandle(sink)
                raise
            writer = sharing.enter_context(os.fdopen(sink_fd, 'wb', buffering=0))
            words = text.split(',')
            if len(words) > 1: words[1] = str(handle)
            handles = [handle]
            if variable == SERVER_VARIABLE:
                import ctypes
                create_event = ctypes.WinDLL('kernel32', use_last_error=True).CreateEventW
                create_event.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p)
                create_event.restype = ctypes.c_void_p
                event = create_event(None, True, False, None)
                if not event: raise ctypes.WinError(ctypes.get_last_error())
                handles.append(event)
                if words[0] == '2':
                    words[0] = '3'
                    words.insert(2, str(event))
            info = subprocess.STARTUPINFO()
            info.lpAttributeList = {'handle_list': handles}
            with ExitStack() as passing:
                for item in handles:
                    os.set_handle_inheritable(item, True)
                    passing.callback(os.set_handle_inheritable, item, False)
                child = subprocess.Popen([program, *arguments], cwd=cwd, stdin=subprocess.DEVNULL,
                                         env={**os.environ, variable: ','.join(words)}, startupinfo=info, close_fds=True, **options)
            try:
                record = listener.share(child.pid)
                while record:
                    record = record[writer.write(record):]
            except OSError:
                # The program ended or took nothing: it has no listener then, and says so itself.
                pass
        if event is not None: child._crank_server_event = event
        return child
    except BaseException:
        if event is not None: _winapi.CloseHandle(event)
        if child is not None:
            child.kill()
            child.wait()
        raise


def own_arguments(argv):
    """The launcher's words, and those after the first -- for the program."""
    if '--' not in argv: return list(argv), []
    at = argv.index('--')
    return list(argv[:at]), list(argv[at + 1:])


def asked(argv):
    """Whether these arguments of crank-stream ask for the listen mode."""
    return any(word == '--listen' or word.startswith('--listen=') for word in own_arguments(argv)[0])


def parser():
    made = argparse.ArgumentParser(prog='crank-stream', allow_abbrev=False, usage='%(prog)s --listen LOCAL --accept-from RANGE '
                                   '--max-connections N [options] source [-- ARGS ...]',
                                   description='Bind and listen for a native Crank program that uses core:listener or core:server. '
                                   'Use core:server on Linux or, experimentally, on macOS or Windows. '
                                   'What follows -- are the arguments of os.args.')
    made.add_argument('source', type=Path)
    made.add_argument('--listen', required=True, metavar='LOCAL',
                      help='bind and listen on this exact numeric IPv4:port or [IPv6]:port; port 0 takes a free one')
    made.add_argument('--accept-from', action='append', default=[], metavar='RANGE',
                      help=f'accept peers of this ADDRESS/LENGTH range (required, up to {RANGES}); anyone is 0.0.0.0/0')
    made.add_argument('--max-connections', type=int, metavar='N',
                      help=f'requested connection limit, 1 to {PLACES} with core:listener, '
                      f'1 to {LINUX_SERVER_PLACES} with core:server on Linux or {MACOS_SERVER_PLACES} on macOS '
                      '(required, subject to host limits)')
    made.add_argument('--experimental-windows-server', action='store_true',
                      help=f'enable native Windows core:server with up to {WINDOWS_SERVER_PLACES} connections')
    made.add_argument('--max-per-address', type=int, metavar='N', help='core:server: connections of one address at once, where an IPv6 /64 counts as one '
                      '(required when a range goes beyond loopback; behind a proxy it is the number of connections)')
    folder = made.add_mutually_exclusive_group()
    folder.add_argument('--files', type=Path, metavar='DIR', help='an existing folder as the working directory of the program')
    folder.add_argument('--scratch-files', action='store_true', help='an empty folder that is removed afterwards')
    made.add_argument('--clock', action='store_true', help='grant the clocks')
    made.add_argument('--allow-c', action='append', default=[], metavar='NAME',
                      help='let this library of the program use C and unsafe code, which no other grant then limits (repeatable)')
    made.add_argument('--network', action='store_true', help='implied by --listen')
    made.add_argument('--backend', choices=['interpreter', 'native', 'wasm', 'direct-wasm'], default='native')
    made.add_argument('--timeout', type=float, help='stop the program after so many seconds; without it, never')
    made.add_argument('--stop-timeout', type=float, metavar='SECONDS', help='core:server: seconds from the signal that asks the program to stop '
                      f'until it is killed (default {STOP_TIMEOUT})')
    return made


def main(argv):
    """The listen mode of crank-stream. Nothing of the other modes is read or changed."""
    if __package__:
        from .run import Fault, guest_directory
    else:
        from run import Fault, guest_directory
    made = parser()
    own, arguments = own_arguments(argv)
    args = made.parse_args(own)
    args.arguments = arguments
    if args.backend != 'native':
        made.error(NATIVE_ONLY)
    if args.experimental_windows_server and sys.platform != 'win32':
        made.error('--experimental-windows-server requires native Windows')
    maximum = server_places()
    too_many = f'--listen requires --max-connections N with 1 <= N <= {PLACES} (with core:server up to {maximum})'
    if args.max_connections is None or not 1 <= args.max_connections <= maximum:
        made.error(too_many)
    if args.max_per_address is not None and not 1 <= args.max_per_address <= args.max_connections:
        made.error('--max-per-address N needs 1 <= N <= the number of --max-connections')
    if args.stop_timeout is not None and not 0 < args.stop_timeout <= 86400:
        made.error('use a stop timeout in (0, 86400]')
    if args.timeout is not None and not 0 < args.timeout <= 86400:
        made.error('use a timeout in (0, 86400]')
    if args.files is not None and not args.files.is_dir():
        made.error(f'--files {args.files}: not an existing folder')
    if any('\0' in word for word in args.arguments):
        made.error('an argument cannot hold a NUL byte')
    try:
        family, address, port = local_endpoint(args.listen)
        ranges = peer_ranges(args.accept_from, address)
    except ValueError as exc:
        made.error(str(exc))
    stops = Stops()
    signal.signal(signal.SIGTERM, stops)
    signal.signal(signal.SIGINT, stops)
    if args.experimental_windows_server and hasattr(signal, 'SIGBREAK'):
        signal.signal(signal.SIGBREAK, stops)
    server = False

    def check(found):
        nonlocal server
        server = found
        if server:
            if args.max_per_address is None and not all(network.is_loopback for network in ranges):
                made.error('--listen requires --max-per-address N for a range beyond loopback: without it one client may take every place')
            allow_descriptors(args.max_connections, args.experimental_windows_server)
        elif args.experimental_windows_server:
            made.error('--experimental-windows-server requires core:server')
        elif args.max_connections > PLACES:
            made.error(too_many)
        elif args.max_per_address is not None:
            made.error('--max-per-address is for core:server')
        elif args.stop_timeout is not None:
            made.error('--stop-timeout is for core:server: a program with core:listener is not asked to stop')

    try:
        path = args.source.resolve()
        typed = checked_program(path, args.clock, args.files is not None or args.scratch_files, check, args.allow_c)
        with ExitStack() as session:
            folder = Path(session.enter_context(guest_directory()))
            program = built(typed, folder)
            # Never the build folder: the program would reach its own binary through host.files.
            cwd = args.files
            if cwd is None:
                cwd = folder / 'scratch'
                cwd.mkdir(mode=0o700)
            listener = session.enter_context(bound_listener(family, address, port, args.max_connections if server else 0))
            port = listener.getsockname()[1]
            shown = f'[{address.compressed}]:{port}' if address.version == 6 else f'{address.compressed}:{port}'
            print(f'crank-stream: listening on {shown}', file=sys.stderr, flush=True)
            if not server:
                text = grant_text(listener.fileno(), args.max_connections, address, port, ranges)
                return launch(program, args.arguments, cwd, listener, text, args.timeout, stops=stops)
            text = grant_text(listener.fileno(), args.max_connections, address, port, ranges, args.max_per_address or args.max_connections)
            return launch(program, args.arguments, cwd, listener, text, args.timeout, SERVER_VARIABLE,
                          STOP_TIMEOUT if args.stop_timeout is None else args.stop_timeout, stops)
    except subprocess.TimeoutExpired:
        made.exit(1, 'connected stream: the program was stopped after --timeout\n')
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors='replace') if isinstance(exc.stderr, bytes) else exc.stderr
        made.exit(1, f'connected stream: {detail or exc}\n')
    except (OSError, ValueError, subprocess.SubprocessError, Fault) as exc:
        made.exit(1, f'connected stream: {exc}\n')
