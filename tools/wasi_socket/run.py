"""Run a trusted Crank WASI command with explicitly granted TCP peers."""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import sys

from tools.connected_stream.run import EndpointBatch, EndpointGrant, endpoint, granted_stream, outbound_stream, peer_grant


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("module", type=Path)
    parser.add_argument("--peer", required=True, help="numeric ADDRESS:PORT or [IPv6]:PORT")
    parser.add_argument("--also-peer", action="append", default=[], metavar="PEER",
                        help="grant the next peer for a --wasi-batch command (up to seven)")
    parser.add_argument("--grant-fd", action="append", default=[], metavar="FD,PEER",
                        help="additional connected TCP socket for --wasi-grants (up to seven)")
    parser.add_argument("--timeout", type=float, default=10, help="socket setup or batch deadline in seconds (default 10)")
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument("--connect", action="store_true", help="connect to the exact peer before starting")
    transport.add_argument("--connected-fd", type=int, help="inherited blocking TCP socket (POSIX, fd >= 3)")
    transport.add_argument("--guest-dial", action="store_true", help="allow net.dial to the exact peer")
    transport.add_argument("--guest-listen", metavar="LOCAL", help="allow net.accept_once at this numeric endpoint")
    args = parser.parse_args(argv)
    if not 0 < args.timeout <= 86400:
        parser.error("--timeout must be positive and at most 86400 seconds")
    if not args.module.is_file():
        parser.error("expected a WASI command module")
    try:
        request = args.guest_dial or args.guest_listen is not None
        if args.grant_fd and (args.connected_fd is None or len(args.grant_fd) > 7):
            parser.error("--grant-fd requires --connected-fd and up to seven additional sockets")
        if args.also_peer:
            if not request:
                parser.error("--also-peer requires --guest-dial or --guest-listen")
            grant = EndpointBatch([args.peer, *args.also_peer], args.guest_listen)
        elif request:
            grant = EndpointGrant(args.peer, args.guest_listen)
        elif args.connect:
            grant = outbound_stream(endpoint(args.peer), peer_grant(args.peer), timeout=args.timeout)
        else:
            endpoint(args.peer)
            fd = args.connected_fd
            if os.name != "posix" or not 3 <= fd <= 2147483647 or not os.get_blocking(fd):
                parser.error("--connected-fd requires a blocking POSIX socket descriptor >= 3")
            grant = granted_stream(fd, args.peer, None, timeout=args.timeout)
        import wasmtime
        from .host import run
    except ImportError as exc:
        parser.error(f"install the Wasmtime Python bindings ({exc})")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    try:
        if args.also_peer:
            return run(args.module, batch=grant, timeout=args.timeout)
        if request:
            return run(args.module, peer=grant.peer, local=grant.local or None, timeout=args.timeout)
        if args.grant_fd:
            with ExitStack() as stack:
                streams = [stack.enter_context(grant)]
                seen = {args.connected_fd}
                for item in args.grant_fd:
                    raw, peer = item.split(",", 1)
                    fd = int(raw)
                    if fd in seen or not 3 <= fd <= 2147483647 or not os.get_blocking(fd):
                        raise ValueError("expected distinct blocking socket descriptors >= 3")
                    seen.add(fd)
                    streams.append(stack.enter_context(granted_stream(fd, peer, None, args.timeout)))
                return run(args.module, grants=streams, _consume_grants=True)
        with grant as stream:
            # Only change the mode of a connection created by this process.
            if args.connect:
                stream.setblocking(True)
            return run(args.module, stream)
    except (OSError, ValueError, wasmtime.WasmtimeError, wasmtime.Trap) as exc:
        print(f"WASI socket runner: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
