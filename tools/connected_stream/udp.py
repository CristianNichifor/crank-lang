"""One exact UDP grant over private guest pipes."""
import argparse
from contextlib import ExitStack
import ipaddress
import math
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event, Thread
import time

if __package__:
    from . import run
else:
    import run

MAX_PACKET = 65507
OK, DENIED, TIMEOUT, TOO_LARGE, FAILED = (bytes([n]) for n in range(5))


def read(pipe, size):
    data = bytearray()
    while len(data) < size:
        part = pipe.read(size - len(data))
        if not part:
            raise BrokenPipeError('incomplete datagram command')
        data.extend(part)
    return bytes(data)


def write(pipe, data):
    pending = memoryview(data)
    while pending:
        n = pipe.write(pending)
        if not n:
            raise BrokenPipeError('incomplete datagram reply')
        pending = pending[n:]


def serve(source, sink, peer, remaining, wait):
    # Compare every byte, including the zero padding, before creating a socket.
    if read(source, 19) != bytes([len(peer)]) + peer.ljust(18, b'\0'):
        write(sink, DENIED)
        return
    family = socket.AF_INET if len(peer) == 6 else socket.AF_INET6
    address = socket.inet_ntop(family, peer[:-2]), int.from_bytes(peer[-2:], 'big')
    with ExitStack() as stack:
        try:
            sock = stack.enter_context(socket.socket(family, socket.SOCK_DGRAM))
            sock.settimeout(min(wait, remaining()))
            sock.connect(address)
            if run.wire(sock, sock.getpeername()) != peer:
                write(sink, DENIED)
                return
        except TimeoutError:
            write(sink, TIMEOUT)
            return
        except OSError:
            write(sink, FAILED)
            return
        write(sink, OK)
        while operation := source.read(1):
            size = int.from_bytes(read(source, 2), 'big')
            if operation not in (b'\x01', b'\x02') or size > MAX_PACKET:
                write(sink, FAILED)
                return
            sending = operation == b'\x01'
            if sending:
                packet = read(source, size)
            sock.settimeout(min(wait, remaining()))
            try:
                if sending:
                    # Never send a suffix as another datagram.
                    reply = OK if sock.send(packet) == size else FAILED
                else:
                    # Read the full packet even on Windows, where a short
                    # destination would otherwise report WSAEMSGSIZE.
                    packet, sender = sock.recvfrom(65535)
                    if run.wire(sock, sender) != peer:
                        reply = DENIED
                    elif len(packet) > size:
                        reply = TOO_LARGE
                    else:
                        reply = OK + len(packet).to_bytes(2, 'big') + packet
            except TimeoutError:
                reply = TIMEOUT
            except OSError:
                reply = FAILED
            write(sink, reply)
            if reply in (DENIED, FAILED):
                return


def launch(args):
    peer = run.endpoint(args.peer)
    if ipaddress.ip_address(peer[:-2]).is_multicast:
        raise ValueError('multicast peers are unsupported')
    args.network = True
    args.poll_peers = False
    with ExitStack() as session:
        prepared = run.prepare_session(args, args.source.resolve(), session, 3)
        child = session.enter_context(run.running_guest(prepared))
        deadline = time.monotonic() + args.timeout

        def remaining():
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise TimeoutError('UDP session expired')
            return budget

        # No child processes are granted. Killing the guest releases a
        # blocked pipe read or write, including synchronous Windows pipes.
        done = Event()
        timer = Thread(target=run._expire_batch, args=(child, deadline, done))
        timer.start()
        session.callback(timer.join)
        session.callback(done.set)
        serve(child.stdout, child.stdin, peer, remaining, args.wait)
        child.stdin.close()
        return child.wait(timeout=remaining())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--peer', required=True)
    parser.add_argument('--backend', choices=('interpreter', 'native', 'wasm', 'direct-wasm'), default='native')
    parser.add_argument('--timeout', type=float, default=30, help='session seconds')
    parser.add_argument('--wait', type=float, default=5, help='seconds per socket operation')
    args = parser.parse_args()
    if not all(math.isfinite(n) and 0 < n <= 86400 for n in (args.wait, args.timeout)):
        parser.error('expected positive waits up to 86400 seconds')
    try:
        return launch(args)
    except (OSError, ValueError, run.Fault, subprocess.SubprocessError) as exc:
        sys.exit(f'UDP: {exc}')


if __name__ == '__main__':
    sys.exit(main())
