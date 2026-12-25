"""crank-stream --listen: bind, listen and hand the open listener to a native program (core:listener).

The launcher owns the address: it binds the exact numeric endpoint, starts the program with the
listening socket and the rule for its peers, and keeps no copy. The program can only accept.
docs/design/listener-design.md, slices L1 and L2.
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

# The table of core:listener has eight places (core/listener.crk, PLACES).
PLACES = 8
RANGES = 8
# Clients that the program has not accepted yet wait here; beyond it the kernel refuses them.
BACKLOG = 128
VARIABLE = 'CRANK_LISTEN'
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


def grant_text(number, places, address, port, ranges):
    """The one variable that the runtime reads (runtime/c/c_listener_runtime.h)."""
    words = ['1', str(number), str(places), str(port), address.compressed]
    words.extend(f'{network.network_address.compressed}/{network.prefixlen}' for network in ranges)
    return ','.join(words)


def bound_listener(family, address, port):
    """A listening TCP socket on exactly this endpoint, for this family alone."""
    listener = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    try:
        if os.name == 'nt':
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        listener.bind((address.compressed, port))
        listener.listen(BACKLOG)
    except BaseException:
        listener.close()
        raise
    return listener


def lowered(path):
    """The checked program and the host facilities that main can reach."""
    if __package__:
        from .run import compile_path, lower, HostUses
    else:
        from run import compile_path, lower, HostUses
    _, checker, diagnostics, _ = compile_path(path, target='native')
    if diagnostics:
        raise ValueError(f'{diagnostics[0].code}: {diagnostics[0].message}')
    checker.program_only = True
    checker.include_tests = False
    typed = lower(checker)
    if 'main' not in typed.functions:
        raise ValueError('a main function is required')
    graph = HostUses(typed)
    return typed, {effect for fn in graph.reachable(['main']) for effect in graph.direct(fn)[0]}


def checked_program(path, clock, files):
    """The lowered program, refused unless it uses the listener and nothing that was not granted."""
    typed, used = lowered(path)
    if 'listen' not in used:
        raise PermissionError('--listen requires a program using core:listener')
    # The arguments are those after --, and none without it.
    allowed = {'input', 'output', 'network', 'listen', 'args'}
    if clock: allowed.add('clock')
    if files: allowed.add('files')
    denied = used - allowed
    if denied or typed.source_native_only_token is not None:
        raise PermissionError('stream program has forbidden effects: ' + ', '.join(sorted(denied) or ['native-only feature']))
    return typed


def built(typed, folder):
    """The native program in folder. Nothing of the grant is compiled in: one build serves every address."""
    from crank_lang.backends.c.backend import build
    from crank_lang.backends.c.native_build import host_target
    build(typed, folder, target='native', native_simd=False)
    return Path(folder) / host_target().program_name


def start(program, arguments, cwd, listener, text, **options):
    """Start the program with the listener and nothing else of this process. The caller closes its own copy."""
    if os.name == 'nt':
        return start_windows(program, arguments, cwd, listener, text, options)
    return subprocess.Popen([program, *arguments], cwd=cwd, stdin=subprocess.DEVNULL, env={**os.environ, VARIABLE: text},
                            pass_fds=(listener.fileno(),), **options)


def launch(program, arguments, cwd, listener, text, timeout):
    """Run the program to its end; its exit status."""
    with start(program, arguments, cwd, listener, text) as child:
        try:
            # The program has the only listener now: a client that comes after its end is refused.
            listener.close()
            status = child.wait(timeout=timeout)
        finally:
            if child.poll() is None:
                child.kill()
    return status if status >= 0 else 128 - status


def start_windows(program, arguments, cwd, listener, text, options):
    """A Winsock socket is no descriptor: its record goes through a private pipe, as for --grant-shared."""
    import _winapi
    import msvcrt

    handle, sink = _winapi.CreatePipe(None, 32768)
    try:
        sink_fd = msvcrt.open_osfhandle(sink, os.O_WRONLY | os.O_BINARY)
    except OSError:
        _winapi.CloseHandle(handle)
        _winapi.CloseHandle(sink)
        raise
    with os.fdopen(sink_fd, 'wb', buffering=0) as writer:
        info = subprocess.STARTUPINFO()
        info.lpAttributeList = {'handle_list': [handle]}
        os.set_handle_inheritable(handle, True)
        try:
            # The second word is the handle of the pipe in place of a descriptor.
            words = text.split(',')
            if len(words) > 1: words[1] = str(handle)
            child = subprocess.Popen([program, *arguments], cwd=cwd, stdin=subprocess.DEVNULL,
                                     env={**os.environ, VARIABLE: ','.join(words)}, startupinfo=info, close_fds=True, **options)
        finally:
            os.set_handle_inheritable(handle, False)
            _winapi.CloseHandle(handle)
        try:
            record = listener.share(child.pid)
            while record:
                record = record[writer.write(record):]
        except OSError:
            # The program ended or took nothing: it has no listener then, and says so itself.
            pass
        except BaseException:
            child.kill()
            child.wait()
            raise
    return child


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
                                   description='Bind and listen for a native Crank program that uses core:listener. '
                                   'What follows -- are the arguments of os.args.')
    made.add_argument('source', type=Path)
    made.add_argument('--listen', required=True, metavar='LOCAL',
                      help='bind and listen on this exact numeric IPv4:port or [IPv6]:port; port 0 takes a free one')
    made.add_argument('--accept-from', action='append', default=[], metavar='RANGE',
                      help=f'accept peers of this ADDRESS/LENGTH range (required, up to {RANGES}); anyone is 0.0.0.0/0')
    made.add_argument('--max-connections', type=int, metavar='N', help=f'connections at once, 1 to {PLACES} (required)')
    folder = made.add_mutually_exclusive_group()
    folder.add_argument('--files', type=Path, metavar='DIR', help='an existing folder as the working directory of the program')
    folder.add_argument('--scratch-files', action='store_true', help='an empty folder that is removed afterwards')
    made.add_argument('--clock', action='store_true', help='grant the clocks')
    made.add_argument('--network', action='store_true', help='implied by --listen')
    made.add_argument('--backend', choices=['interpreter', 'native', 'wasm', 'direct-wasm'], default='native')
    made.add_argument('--timeout', type=float, help='stop the program after so many seconds; without it, never')
    return made


def main(argv):
    """The listen mode of crank-stream. Nothing of the other modes is read or changed."""
    if __package__:
        from .run import Fault, guest_directory, stop
    else:
        from run import Fault, guest_directory, stop
    made = parser()
    own, arguments = own_arguments(argv)
    args = made.parse_args(own)
    args.arguments = arguments
    if args.backend != 'native':
        made.error(NATIVE_ONLY)
    if args.max_connections is None or not 1 <= args.max_connections <= PLACES:
        made.error(f'--listen requires --max-connections N with 1 <= N <= {PLACES}')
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
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        path = args.source.resolve()
        typed = checked_program(path, args.clock, args.files is not None or args.scratch_files)
        with ExitStack() as session:
            folder = Path(session.enter_context(guest_directory()))
            program = built(typed, folder)
            # Never the build folder: the program would reach its own binary through host.files.
            cwd = args.files
            if cwd is None:
                cwd = folder / 'scratch'
                cwd.mkdir(mode=0o700)
            listener = session.enter_context(bound_listener(family, address, port))
            port = listener.getsockname()[1]
            shown = f'[{address.compressed}]:{port}' if address.version == 6 else f'{address.compressed}:{port}'
            print(f'crank-stream: listening on {shown}', file=sys.stderr, flush=True)
            text = grant_text(listener.fileno(), args.max_connections, address, port, ranges)
            return launch(program, args.arguments, cwd, listener, text, args.timeout)
    except subprocess.TimeoutExpired:
        made.exit(1, 'connected stream: the program was stopped after --timeout\n')
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors='replace') if isinstance(exc.stderr, bytes) else exc.stderr
        made.exit(1, f'connected stream: {detail or exc}\n')
    except (OSError, ValueError, subprocess.SubprocessError, Fault) as exc:
        made.exit(1, f'connected stream: {exc}\n')
