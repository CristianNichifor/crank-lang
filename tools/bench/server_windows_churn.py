"""Manual Windows loopback trial. One experimental server, fixed limits."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import platform
import socket
import sys
import tempfile
import time

from tools.connected_stream import _listen

ROOT = Path(__file__).resolve().parents[2]
SLOTS = 512
WINDOWS = 16
TIMEOUT = 10
LOCAL = "127.0.0.1"


def memory(child):
    """Sample the live echo process using its borrowed Popen handle."""
    import ctypes

    class Counters(ctypes.Structure):
        # PROCESS_MEMORY_COUNTERS: two DWORDs followed by eight SIZE_Ts.
        _fields_ = [("size", ctypes.c_uint32), ("faults", ctypes.c_uint32),
                    ("peak", ctypes.c_size_t), ("current", ctypes.c_size_t),
                    ("quota_and_pagefile", ctypes.c_size_t * 6)]

    info = ctypes.WinDLL("kernel32", use_last_error=True).K32GetProcessMemoryInfo
    info.argtypes = (ctypes.c_void_p, ctypes.POINTER(Counters), ctypes.c_uint32)
    info.restype = ctypes.c_int
    counters = Counters()
    counters.size = ctypes.sizeof(counters)
    if not info(int(child._handle), ctypes.byref(counters), counters.size):
        raise ctypes.WinError(ctypes.get_last_error())
    if not 0 < counters.current <= counters.peak:
        raise RuntimeError("invalid server working set")
    return {"working_set_bytes": counters.current, "peak_working_set_bytes": counters.peak}


def latency(samples):
    ordered = sorted(samples)
    return {f"p{p}": ordered[(len(ordered) * p - 1) // 100] / 1000 for p in (50, 95, 99, 100)}


def echo(peer, payload):
    peer.sendall(payload)
    answer = bytearray()
    while len(answer) < len(payload):
        part = peer.recv(len(payload) - len(answer))
        if not part:
            break
        answer.extend(part)
    if answer != payload:
        raise RuntimeError(f"expected {payload!r}, received {answer!r}")


def window(child, port, number):
    fresh, resident = [], []
    start = time.perf_counter_ns()
    with ExitStack() as stack:
        peers = []
        for index in range(SLOTS):
            payload = f"{number:02}/{index:03}/first".encode("ascii")
            then = time.perf_counter_ns()
            peer = stack.enter_context(socket.create_connection((LOCAL, port), timeout=TIMEOUT))
            peers.append(peer)
            echo(peer, payload)
            fresh.append(time.perf_counter_ns() - then)
        # A second echo on every still-open connection proves simultaneous
        # occupancy. The next window must refill the same bounded table.
        for index, peer in enumerate(peers):
            payload = f"{number:02}/{index:03}/again".encode("ascii")
            then = time.perf_counter_ns()
            echo(peer, payload)
            resident.append(time.perf_counter_ns() - then)
        full = memory(child)
        for peer in peers:
            peer.shutdown(socket.SHUT_WR)
        for peer in peers:
            if peer.recv(1):
                raise RuntimeError("unexpected data before EOF")
    return {"window": number, "connections": len(fresh), "replies": len(fresh) + len(resident),
            "connect_and_echo_us": latency(fresh), "full_table_echo_us": latency(resident),
            "full": full, "drained": memory(child), "elapsed_ms": (time.perf_counter_ns() - start) / 1e6}


def exercise(child, port, report):
    try:
        for number in range(1, WINDOWS + 1):
            row = window(child, port, number)
            report["windows"].append(row)
            print(json.dumps(row), flush=True)
        if child.poll() is not None or not getattr(child, "_crank_server_event", None):
            raise RuntimeError("server exited early or has no stop event")
        then = time.perf_counter_ns()
        status = _listen.ended(child, TIMEOUT)
        report.update(exit_code=status, shutdown_ms=(time.perf_counter_ns() - then) / 1e6)
        if status != 0:
            raise RuntimeError(f"server shutdown failed with status {status}")
    finally:
        try:
            if child.poll() is None:
                child.kill()
                child.wait()
        finally:
            _listen.close_server_event(child)
    rows = report["windows"]
    connections = sum(row["connections"] for row in rows)
    replies = sum(row["replies"] for row in rows)
    if connections != WINDOWS * SLOTS or replies != connections * 2:
        raise RuntimeError("incomplete churn trial")
    report.update(connections=connections, replies=replies, reused_slots=connections - SLOTS,
                  peak_working_set_bytes=max(row["drained"]["peak_working_set_bytes"] for row in rows),
                  passed=True)


def run(output):
    if sys.platform != "win32":
        raise RuntimeError("requires native Windows")
    _listen.allow_descriptors(SLOTS, experimental_windows_server=True)
    report = {"revision": os.getenv("GITHUB_SHA"), "host": platform.platform(), "slots": SLOTS,
              "requested_windows": WINDOWS, "windows": [], "passed": False}
    try:
        with tempfile.TemporaryDirectory() as folder:
            typed, _ = _listen.lowered(ROOT / "tests/fixtures/server/echo.crk")
            program = _listen.built(typed, Path(folder) / "echo")
            family, address, _ = _listen.local_endpoint(f"{LOCAL}:0")
            ranges = _listen.peer_ranges([f"{LOCAL}/32"], address)
            with _listen.bound_listener(family, address, 0, SLOTS) as listener:
                port = listener.getsockname()[1]
                grant = _listen.grant_text(listener.fileno(), SLOTS, address, port, ranges, SLOTS)
                child = _listen.start(program, [], folder, listener, grant, _listen.SERVER_VARIABLE)
            with child:
                exercise(child, port, report)
    finally:
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    run(parser.parse_args().output)
