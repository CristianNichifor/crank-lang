"""Manual Windows loopback trial. One experimental server, fixed limits."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
import json
import os
from pathlib import Path
import platform
import socket
import statistics
import sys
import tempfile
from threading import Barrier
import time

from tools.connected_stream import _listen

ROOT = Path(__file__).resolve().parents[2]
SLOTS = 512
WINDOWS = 16
LONG_RUN = 48
ROUNDS = (16, 24, LONG_RUN)
DRAIN_SECONDS = 3
ARRIVALS = (1, 8, 32)
RAMP_SECONDS = 12
LIFETIME_SECONDS = 13
MATCHED_SECONDS = RAMP_SECONDS + LIFETIME_SECONDS + DRAIN_SECONDS
ROUND_SECONDS = (0, 15, MATCHED_SECONDS)
MAX_LAG_MS = 250
TIMEOUT = 10
LOCAL = "127.0.0.1"


def memory(child):
    """Sample the live echo process using its borrowed Popen handle."""
    import ctypes

    class Counters(ctypes.Structure):
        # PROCESS_MEMORY_COUNTERS_EX appends PrivateUsage after PeakPagefileUsage.
        _fields_ = [("size", ctypes.c_uint32), ("faults", ctypes.c_uint32),
                    ("peak", ctypes.c_size_t), ("current", ctypes.c_size_t),
                    ("quota_and_pagefile", ctypes.c_size_t * 6), ("private_usage", ctypes.c_size_t)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    info = kernel.K32GetProcessMemoryInfo
    info.argtypes = (ctypes.c_void_p, ctypes.POINTER(Counters), ctypes.c_uint32)
    info.restype = ctypes.c_int
    counters = Counters()
    counters.size = ctypes.sizeof(counters)
    if not info(int(child._handle), ctypes.byref(counters), counters.size):
        raise ctypes.WinError(ctypes.get_last_error())
    if not 0 < counters.current <= counters.peak:
        raise RuntimeError("invalid server working set")
    if counters.private_usage == 0:
        raise RuntimeError("missing server private committed memory")
    handles = ctypes.c_uint32()
    count = kernel.GetProcessHandleCount
    count.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
    count.restype = ctypes.c_int
    if not count(int(child._handle), ctypes.byref(handles)):
        raise ctypes.WinError(ctypes.get_last_error())
    return {"handles": handles.value, "working_set_bytes": counters.current, "peak_working_set_bytes": counters.peak,
            "private_committed_bytes": counters.private_usage}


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


def arrive(owner, port, number, index, gate, scheduled):
    payload = f"{number:02}/{index:03}/first".encode("ascii")
    if gate is not None:
        gate.wait(timeout=TIMEOUT)
    then = time.perf_counter_ns()
    peer = owner.enter_context(socket.create_connection((LOCAL, port), timeout=TIMEOUT))
    connected = time.perf_counter_ns()
    opened = time.monotonic() if scheduled is not None else None
    echo(peer, payload)
    done = time.perf_counter_ns()
    return peer, connected - then, done - connected, opened


def wait_until(target):
    left = target - time.monotonic()
    if left > 0:
        time.sleep(left)
    return (time.monotonic() - target) * 1000


def matched_close(peers, opened, lifetime=LIFETIME_SECONDS):
    # Barrier peers can connect in any order. Keep the later closes on
    # their own deadlines even when an earlier batch is slow.
    elapsed = []
    for index in sorted(range(len(peers)), key=opened.__getitem__):
        wait_until(opened[index] + lifetime)
        peers[index].shutdown(socket.SHUT_WR)
        elapsed.append(time.monotonic() - opened[index])
    return {"lifetime_us": latency([seconds * 1e9 for seconds in elapsed]),
            "full_overlap_ms": (elapsed[0] - (max(opened) - min(opened))) * 1000,
            "max_lifetime_error_ms": max(abs(seconds - lifetime) for seconds in elapsed) * 1000}


def window(child, port, number, arrivals=1, drain_at=None, matched_start=None):
    setup, first, fresh, resident = [], [], [], []
    start = time.perf_counter_ns()
    with ExitStack() as stack:
        peers, opened = [], []
        timing = {}
        # Each worker owns a separate stack. Join the pool before closing any
        # sockets, including peers whose siblings failed to connect or echo.
        with (ThreadPoolExecutor(max_workers=arrivals) if arrivals > 1 else nullcontext()) as pool:
            for base in range(0, SLOTS, arrivals):
                scheduled = None
                if matched_start is not None:
                    # Both modes populate the table over the same interval.
                    scheduled = matched_start + RAMP_SECONDS * base / (SLOTS - arrivals)
                    wait_until(scheduled)
                if pool is None:
                    batch = [arrive(stack, port, number, base, None, scheduled)]
                else:
                    gate = Barrier(arrivals)
                    pending = [pool.submit(arrive, stack.enter_context(ExitStack()), port, number, i, gate, scheduled)
                               for i in range(base, base + arrivals)]
                    batch = [job.result() for job in pending]
                for peer, connect_ns, first_ns, connected in batch:
                    if scheduled is not None:
                        opened.append(connected)
                        lag = abs(connected - scheduled) * 1000
                        timing["max_connect_lag_ms"] = max(timing.get("max_connect_lag_ms", 0), lag)
                    peers.append(peer)
                    setup.append(connect_ns)
                    first.append(first_ns)
                    fresh.append(connect_ns + first_ns)
        # A second echo on every still-open connection proves simultaneous
        # occupancy. The next window must refill the same bounded table.
        for index, peer in enumerate(peers):
            payload = f"{number:02}/{index:03}/again".encode("ascii")
            then = time.perf_counter_ns()
            echo(peer, payload)
            resident.append(time.perf_counter_ns() - then)
        if drain_at is not None:
            # Keep all sockets open until the same point in both modes.
            timing["hold_ms"] = max(0, (drain_at - time.monotonic()) * 1000)
            timing["drain_lag_ms"] = wait_until(drain_at)
        full = memory(child)
        if matched_start is not None:
            timing.update(matched_close(peers, opened))
        else:
            for peer in peers:
                peer.shutdown(socket.SHUT_WR)
        for peer in peers:
            if peer.recv(1):
                raise RuntimeError("unexpected data before EOF")
    return {**timing, "window": number, "connections": len(fresh), "replies": len(fresh) + len(resident),
            "connect_us": latency(setup), "first_echo_us": latency(first),
            "connect_and_echo_us": latency(fresh), "full_table_echo_us": latency(resident),
            "full": full, "drained": memory(child), "elapsed_ms": (time.perf_counter_ns() - start) / 1e6}


def resident_lifetime():
    return (LONG_RUN - 1) * MATCHED_SECONDS + LIFETIME_SECONDS


def resident_window(child, port, number, start, owner, peers, opened):
    """Repeat the serial payload schedule without reopening the table."""
    lag = 0
    for index in range(SLOTS):
        scheduled = start + RAMP_SECONDS * index / (SLOTS - 1)
        wait_until(scheduled)
        if number == 1:
            peer, _, _, connected = arrive(owner, port, number, index, None, scheduled)
            peers.append(peer)
            opened.append(connected)
            sent = connected
        else:
            sent = time.monotonic()
            echo(peers[index], f"{number:02}/{index:03}/first".encode("ascii"))
        lag = max(lag, abs(sent - scheduled) * 1000)
    for index, peer in enumerate(peers):
        echo(peer, f"{number:02}/{index:03}/again".encode("ascii"))
    row = {"window": number, "connections": SLOTS if number == 1 else 0,
           "replies": SLOTS + len(peers), "max_start_lag_ms": lag, "full": memory(child)}
    if number == LONG_RUN:
        row.update(matched_close(peers, opened, resident_lifetime()))
        for peer in peers:
            if peer.recv(1):
                raise RuntimeError("unexpected data before EOF")
        owner.close()
        row["drained"] = memory(child)
    return row


def quarter_medians(rows, phase, metric):
    samples = [row[phase][metric] for row in rows]
    span = max(1, len(samples) // 4)
    first = statistics.median(samples[:span])
    last = statistics.median(samples[-span:])
    return {"first": first, "last": last, "change": last - first}


def sample_boundary(child, row, start, period):
    # Anchor every sample to the same clock, including the final round.
    target = row["window"] * period
    drained = time.monotonic() - start
    remaining = target - drained
    if remaining > 0:
        time.sleep(remaining)
    elapsed = time.monotonic() - start
    if "drain_lag_ms" in row or "lifetime_us" in row:
        row["idle_ms"] = (elapsed - drained) * 1000
    row.update(boundary=memory(child), boundary_elapsed_ms=elapsed * 1000,
               boundary_lag_ms=(elapsed - target) * 1000,
               work_overrun_ms=max(0, -remaining * 1000))


def stability_summary(rows):
    # A sequence of medians keeps the startup and late changes separate.
    blocks = []
    for offset in range(0, len(rows), 6):
        group = rows[offset:offset + 6]
        medians = {key: statistics.median(row["boundary"][key] for row in group)
                   for key in ("private_committed_bytes", "working_set_bytes", "handles")}
        blocks.append({"first_round": offset + 1, "last_round": offset + len(group), **medians})
    return blocks


def within_lag(value, target=0):
    return type(value) in (float, int) and abs(value - target) <= MAX_LAG_MS


def verify_windows(report):
    """Apply the same count and timing gates during collection and offline replay."""
    rows = report["windows"]
    rounds = report["requested_windows"]
    period = report["round_seconds"]
    matched = period == MATCHED_SECONDS
    resident = report.get("resident", False)
    if resident and (not matched or rounds != LONG_RUN or report["arrivals"] != 1
                     or report["target_lifetime_seconds"] != resident_lifetime()):
        raise RuntimeError("invalid resident control schedule")
    if len(rows) != rounds or any(
        row["window"] != i or row["connections"] != (0 if resident and i > 1 else SLOTS)
        or row["replies"] != SLOTS * 2
        for i, row in enumerate(rows, 1)
    ):
        raise RuntimeError("incomplete churn trial")
    if period and any(row["work_overrun_ms"] != 0 or not within_lag(row["boundary_lag_ms"])
                      or not within_lag(row["boundary_elapsed_ms"], row["window"] * period * 1000)
                      for row in rows):
        raise RuntimeError("churn trial missed its requested schedule")
    if resident:
        if (any(not 0 <= row["max_start_lag_ms"] <= MAX_LAG_MS for row in rows)
                or not 0 <= rows[-1]["max_lifetime_error_ms"] <= MAX_LAG_MS):
            raise RuntimeError("resident control missed its connection schedule")
        baseline = report["before_traffic"]["handles"]
        if (any(row["full"]["handles"] != baseline + SLOTS for row in rows)
                or any(row["boundary"]["handles"] != baseline + SLOTS or "drained" in row for row in rows[:-1])
                or rows[-1]["drained"]["handles"] != baseline or rows[-1]["boundary"]["handles"] != baseline
                or any(sample["handles"] != baseline for sample in report["idle_tail"])):
            raise RuntimeError("resident control lost a connection or failed to drain")
    elif matched and any(not 0 <= row[key] <= MAX_LAG_MS for row in rows
                       for key in ("max_connect_lag_ms", "max_lifetime_error_ms")):
        raise RuntimeError("churn trial missed its matched connection schedule")
    if rounds == LONG_RUN or matched:
        if (any(not within_lag(row.get("drain_lag_ms", 0)) or
                not within_lag(row["idle_ms"], DRAIN_SECONDS * 1000) for row in (rows[-1:] if resident else rows))
                or any(not within_lag(sample["lag_ms"]) for sample in report.get("idle_tail", []))):
            raise RuntimeError("churn trial missed its matched idle schedule")
    return (SLOTS if resident else rounds * SLOTS), rounds * SLOTS * 2


def verify_allocations(totals):
    fields = ("allocations", "bytes_allocated", "frees", "peak_live_bytes", "live_bytes_at_exit")
    if any(type(totals[key]) is not int or totals[key] < 0 for key in fields):
        raise RuntimeError("invalid echo allocation counters")
    if not 0 < totals["peak_live_bytes"] <= totals["bytes_allocated"] or not totals["allocations"]:
        raise RuntimeError("empty or inconsistent echo allocation profile")
    if totals["live_bytes_at_exit"] or totals["allocations"] != totals["frees"]:
        raise RuntimeError("echo allocations remain live after shutdown")


def exercise(child, port, report, profile=None):
    try:
        rounds = report["requested_windows"]
        period = report["round_seconds"]
        long_run = rounds == LONG_RUN
        matched = period == MATCHED_SECONDS
        resident = report.get("resident", False)
        if matched:
            report.update(target_lifetime_seconds=resident_lifetime() if resident else LIFETIME_SECONDS,
                          ramp_seconds=RAMP_SECONDS)
        if long_run:
            time.sleep(15)
            report["before_traffic"] = memory(child)
        start = time.monotonic()
        peers, opened = [], []
        with ExitStack() as owner:
            for number in range(1, rounds + 1):
                drain_at = start + number * period - DRAIN_SECONDS if long_run and not matched else None
                matched_start = start + (number - 1) * period if matched else None
                if resident:
                    row = resident_window(child, port, number, matched_start, owner, peers, opened)
                else:
                    row = window(child, port, number, report["arrivals"], drain_at, matched_start)
                if period:
                    sample_boundary(child, row, start, period)
                report["windows"].append(row)
                print(json.dumps(row), flush=True)
        report["trial_elapsed_ms"] = (time.monotonic() - start) * 1000
        if long_run:
            report["boundary_six_round_medians"] = stability_summary(report["windows"])
            report["idle_tail"] = []
            for n in range(1, 5):
                lag = wait_until(start + rounds * period + n * 15)
                report["idle_tail"].append({"seconds": n * 15, "lag_ms": lag, **memory(child)})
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
    if period:
        report["boundary_quarter_medians_bytes"] = quarter_medians(rows, "boundary", "working_set_bytes")
        report["boundary_private_quarter_medians_bytes"] = quarter_medians(rows, "boundary", "private_committed_bytes")
    connections, replies = verify_windows(report)
    if profile is not None:
        from tools.bench.benchmark_streaming import allocation_totals
        totals = allocation_totals(profile.read_text(encoding="ascii").split())
        report["crank_allocations"] = totals
        verify_allocations(totals)
    final = report["idle_tail"][-1] if long_run else rows[-1].get("boundary", rows[-1]["drained"])
    if not resident:
        report.update(drained_quarter_medians_bytes=quarter_medians(rows, "drained", "working_set_bytes"),
                      drained_private_quarter_medians_bytes=quarter_medians(rows, "drained", "private_committed_bytes"))
    report.update(connections=connections, replies=replies, reused_slots=connections - SLOTS,
                  peak_working_set_bytes=final["peak_working_set_bytes"],
                  passed=True)


def build_echo(typed, folder, profile_allocations):
    if not profile_allocations:
        return _listen.built(typed, folder)
    # Use the same native flags as the uninstrumented server.
    from crank_lang.backends.c import backend
    previous = backend.NATIVE_ALLOC_PROFILE
    try:
        backend.NATIVE_ALLOC_PROFILE = True
        return _listen.built(typed, folder)
    finally:
        backend.NATIVE_ALLOC_PROFILE = previous


def run(output, rounds=WINDOWS, arrivals=1, round_seconds=0, profile_allocations=False, resident=False):
    if sys.platform != "win32":
        raise RuntimeError("requires native Windows")
    if rounds not in ROUNDS or arrivals not in ARRIVALS or SLOTS % arrivals:
        raise ValueError("unsupported round or arrival count")
    if rounds == LONG_RUN and round_seconds == 0:
        raise ValueError("48 rounds require pacing")
    if round_seconds not in ROUND_SECONDS:
        raise ValueError("unsupported round duration")
    if resident and (rounds != LONG_RUN or arrivals != 1 or round_seconds != MATCHED_SECONDS or not profile_allocations):
        raise ValueError("resident control requires 48 serial 28-second rounds with allocation profiling")
    _listen.allow_descriptors(SLOTS, experimental_windows_server=True)
    report = {"revision": os.getenv("GITHUB_SHA"), "host": platform.platform(), "slots": SLOTS,
              "requested_windows": rounds, "arrivals": arrivals, "round_seconds": round_seconds,
              "profile_allocations": profile_allocations, "windows": [], "passed": False}
    if resident:
        report["resident"] = True
    try:
        with tempfile.TemporaryDirectory() as folder:
            typed, _ = _listen.lowered(ROOT / "tests/fixtures/server/echo.crk")
            program = build_echo(typed, Path(folder) / "echo", profile_allocations)
            profile = Path(folder) / "allocations" if profile_allocations else None
            family, address, _ = _listen.local_endpoint(f"{LOCAL}:0")
            ranges = _listen.peer_ranges([f"{LOCAL}/32"], address)
            with _listen.bound_listener(family, address, 0, SLOTS) as listener, ExitStack() as env:
                if profile is not None:
                    key = "UNI_ALLOC_PROFILE_OUT"
                    if key in os.environ:
                        env.callback(os.environ.__setitem__, key, os.environ[key])
                    else:
                        env.callback(os.environ.pop, key, None)
                    os.environ[key] = str(profile)
                port = listener.getsockname()[1]
                grant = _listen.grant_text(listener.fileno(), SLOTS, address, port, ranges, SLOTS)
                child = _listen.start(program, [], folder, listener, grant, _listen.SERVER_VARIABLE)
            with child:
                exercise(child, port, report, profile)
    finally:
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rounds", type=int, choices=ROUNDS, default=WINDOWS)
    parser.add_argument("--arrivals", type=int, choices=ARRIVALS, default=1)
    parser.add_argument("--round-seconds", type=int, choices=ROUND_SECONDS, default=0)
    parser.add_argument("--profile-allocations", action="store_true")
    parser.add_argument("--resident", action="store_true", help="reuse the same 512 connections across 48 serial rounds")
    args = parser.parse_args()
    run(args.output, args.rounds, args.arrivals, args.round_seconds, args.profile_allocations, args.resident)
