"""One fixed-size Crank request through borrowed streams and a checked TCP pair."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.interpreter._network_policy import _NetworkPolicy
from tools.checks import loopback_probe as loopback
from tools.checks.conformance import checked


REQUEST = b'Crank\0\xff*'
LOCAL = b'\x7f\0\0\x01\0\0'


def fixture_policy():
    # Use only 127.0.0.1. The fixture narrows outbound to the assigned port.
    addresses = [LOCAL[:4] + port.to_bytes(2, 'big') for port in range(65536)]
    return _NetworkPolicy(local=addresses, peers=addresses, outbound=addresses)


@contextmanager
def pair(policy):
    with loopback._bound(policy, LOCAL, socket.SOCK_STREAM) as (server, listener):
        outbound = policy.restrict(_NetworkPolicy(outbound=[listener.local]))
        with loopback._connect(outbound, listener.local) as client, loopback._accept(server, listener) as peer:
            yield client, peer


def _send(stream, data):
    while data:
        count = stream.write(data)
        if not count:
            raise OSError("no progress sending the echo frame")
        data = data[count:]


def _exchange(client, peer, request, mode):
    if request != REQUEST:
        raise ValueError("unexpected Crank request")
    _send(client, request)
    frame = bytearray(len(REQUEST))
    peer.cancellable_reader().read_exact_into(frame)
    if frame != request:
        raise ValueError("request changed in transit")
    if mode == 'truncated':
        frame.pop()
    elif mode == 'corrupt':
        frame[-1] ^= 1
    elif mode != 'echo':
        raise ValueError("unexpected response mode")
    _send(peer, bytes(frame))
    peer.close()


def _interpret(typed, client, peer, mode):
    def read(capacity):
        # Exercise multiple guest reads even when TCP coalesces the reply.
        buf = bytearray(min(capacity, 2))
        n = client.read_into(buf)
        return bytes(buf[:n])

    def write(request):
        _exchange(client, peer, request, mode)

    return Interpreter(typed, input_reader=read, byte_writer=write).run()


def _compiled(command, client, peer, mode):
    # Pipe just one frame. No socket descriptor is passed to the guest.
    def relay():
        with process.stdin as target:
            _exchange(client, peer, process.stdout.read(len(REQUEST)), mode)
            reply = bytearray(len(REQUEST))
            received = 0
            while received < len(REQUEST):
                n = client.read_into(reply)
                if n == 0:
                    break
                received += n
                if received > len(REQUEST):
                    raise ValueError("oversized echo reply")
                target.write(reply[:n])

    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                pool.submit(relay).result(timeout=15)
                status = process.wait(timeout=15)
            finally:
                # A peer that stops reading must not strand the relay thread.
                if process.poll() is None:
                    process.kill()
                    process.wait()
        if process.stdout.read(1):
            raise ValueError("extra output from Crank client")
        return status


def run(folder, modes=('echo',)):
    typed = checked(HERE / 'client.crk')
    clang, direct = Path(folder) / 'clang', Path(folder) / 'direct'
    build(typed, clang)
    build_direct(typed, direct)
    node = ['node', HERE / 'stream.mjs', (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri()]
    commands = {'interpreter': None, 'native': [clang / host_target().program_name],
                'clang-wasm': [*node, clang], 'direct-wasm': [*node, direct]}
    policy = fixture_policy()
    results = {}
    for mode in modes:
        results[mode] = {}
        for backend, command in commands.items():
            with pair(policy) as (client, peer):
                results[mode][backend] = (_interpret(typed, client, peer, mode) if command is None
                                          else _compiled(command, client, peer, mode))
    return results


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as folder:
        statuses = run(folder)['echo']
        print(statuses)
        sys.exit(int(any(statuses.values())))
