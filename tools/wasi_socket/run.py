"""Run a trusted Crank WASI command with one explicitly granted TCP peer."""
import argparse
import os
from pathlib import Path
import sys

from tools.connected_stream.run import endpoint, granted_stream, outbound_stream, peer_grant


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("module", type=Path)
    parser.add_argument("--peer", required=True, help="numeric ADDRESS:PORT or [IPv6]:PORT")
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument("--connect", action="store_true", help="connect to the exact peer before starting")
    transport.add_argument("--connected-fd", type=int, help="inherited blocking TCP socket (POSIX, fd >= 3)")
    args = parser.parse_args(argv)
    if not args.module.is_file():
        parser.error("expected a WASI command module")
    try:
        policy = peer_grant(args.peer)
        if args.connect:
            grant = outbound_stream(endpoint(args.peer), policy, timeout=10)
        else:
            fd = args.connected_fd
            if os.name != "posix" or fd < 3 or not os.get_blocking(fd):
                parser.error("--connected-fd requires a blocking POSIX socket descriptor >= 3")
            grant = granted_stream(fd, args.peer, None, timeout=10)
        import wasmtime
        from .host import run
    except ImportError as exc:
        parser.error(f"install the Wasmtime Python bindings ({exc})")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    try:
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
