"""Keep validated TCP sockets in the supervisor for both Node worker backends."""
from contextlib import ExitStack
import math
import select
import socket
import struct
import subprocess
import threading
import time


def receive(pipe, size):
    data = bytearray()
    while len(data) < size:
        part = pipe.recv(size - len(data))
        if not part:
            raise EOFError
        data.extend(part)
    return data


def ready(streams, mask, millis, stopped):
    poll = select.poll()
    slots = {}
    if not 0 < mask <= 65535 or millis < 0:
        return -1
    for i in range(8):
        bit = 1 << i
        events = ((select.POLLIN if mask & bit else 0)
                  | (select.POLLOUT if mask & (bit << 8) else 0))
        if events:
            if i >= len(streams) or streams[i].fileno() < 0:
                return -1
            fd = streams[i].fileno()
            slots[fd] = bit
            poll.register(fd, events)
    end = time.monotonic() + millis / 1000
    while not stopped.is_set():
        result = 0
        remaining = max(0, math.ceil((end - time.monotonic()) * 1000))
        for fd, events in poll.poll(min(50, remaining)):
            if events & select.POLLNVAL:
                return -1
            if events & (select.POLLIN | select.POLLERR | select.POLLHUP):
                result |= slots[fd]
            if events & (select.POLLOUT | select.POLLERR | select.POLLHUP):
                result |= slots[fd] << 8
        result &= mask
        if result or time.monotonic() >= end:
            return result
    return -1


def serve(pipe, stream, streams, stopped):
    # All request words and the signed response count are little-endian i32.
    # Only the trusted JS adapter can name an operation or reach a pipe.
    with pipe:
        try:
            while not stopped.is_set():
                op, size, timeout = struct.unpack('<iii', receive(pipe, 12))
                data = b''
                try:
                    if op == 3:
                        result = ready(streams, size, timeout, stopped)
                    elif op == 4:
                        stream.close()
                        result = 0
                    elif not 0 <= size <= 65536:
                        return
                    elif op == 1:
                        data = stream.recv(size, socket.MSG_DONTWAIT)
                        result = len(data)
                    elif op == 2:
                        result = stream.send(receive(pipe, size), socket.MSG_DONTWAIT)
                    else:
                        return
                except BlockingIOError:
                    result = -2
                except OSError:
                    result = -1
                pipe.sendall(struct.pack('<i', result) + data)
                if op == 4:
                    return
        except (EOFError, OSError):
            return


def launch(streams, command, timeout):
    with ExitStack() as session:
        stopped = threading.Event()
        guest = []
        bridges = []
        for stream in streams:
            parent, child = socket.socketpair()
            session.enter_context(parent)
            session.enter_context(child)
            guest.append(child)
            bridges.append(threading.Thread(target=serve, args=(parent, stream, streams, stopped)))
        fds = tuple(sock.fileno() for sock in guest)
        argv = command(fds)
        started = []
        try:
            for thread in bridges:
                thread.start()
                started.append(thread)
            with subprocess.Popen(argv, stdin=subprocess.DEVNULL, pass_fds=fds) as process:
                try:
                    for sock in guest:
                        sock.close()
                    return process.wait(timeout=timeout)
                finally:
                    if process.poll() is None:
                        process.kill()
        finally:
            stopped.set()
            for sock in guest:
                sock.close()
            for thread in started:
                thread.join()


def probe(streams, mask):
    """One zero-time Winsock readiness probe. Never wait on the shared pipe."""
    if not 0 < mask <= 65535:
        return -1
    reads, writes, bits = [], [], {}
    for i in range(8):
        bit = 1 << i
        if not mask & (bit | bit << 8):
            continue
        if i >= len(streams) or streams[i].fileno() < 0:
            return -1
        stream = streams[i]
        bits[stream] = bit
        if mask & bit:
            reads.append(stream)
        if mask & (bit << 8):
            writes.append(stream)
    readable, writable, failed = select.select(reads, writes, list(bits), 0)
    result = 0
    for stream in readable + failed:
        result |= bits[stream]
    for stream in writable + failed:
        result |= bits[stream] << 8
    return result & mask


def serve_stdio(child, streams, blocking):
    # Windows Node has two private stdio handles. Only nonblocking TCP
    # operations cross them, with a guest-side lock around each exchange.
    try:
        while True:
            header = child.stdout.read(16)
            if len(header) != 16:
                return
            index, op, size, timeout = struct.unpack('<iiii', header)
            if not 0 <= index < len(streams) or timeout or not 0 <= size <= 65536:
                return
            stream = streams[index]
            data = b''
            try:
                if op == 3:
                    result = probe(streams, size)
                elif op == 4:
                    stream.setblocking(blocking)
                    stream.close()
                    result = 0
                elif op == 1:
                    data = stream.recv(size)
                    result = len(data)
                elif op == 2:
                    payload = child.stdout.read(size)
                    if len(payload) != size:
                        return
                    result = stream.send(payload)
                else:
                    return
            except BlockingIOError:
                result = -2
            except OSError:
                result = -1
            child.stdin.write(struct.pack('<i', result) + data)
            child.stdin.flush()
    except OSError:
        return
    finally:
        try:
            child.stdin.close()
        except OSError:
            pass


def launch_stdio(streams, argv, timeout, blocking):
    try:
        for stream in streams:
            stream.setblocking(False)
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            bridge = threading.Thread(target=serve_stdio, args=(child, streams, blocking))
            try:
                bridge.start()
                return child.wait(timeout=timeout)
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait()
                if bridge.ident is not None:
                    bridge.join()
    finally:
        for stream in streams:
            if stream.fileno() >= 0:
                stream.setblocking(blocking)
