"""Measure the persistent HTTP application on a disposable Actions loopback listener."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import math
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

from applications.http_service import oracle
from tools.bench.server_capacity import host_info, publish, timeout
from tools.connected_stream import _listen

TRIALS = 3
CLIENTS = 12
PIPELINE = 32
WINDOW_SECONDS = 4
TICK_NS = 10_000_000
SECOND = 1_000_000_000
GET = b"GET /items/%d HTTP/1.1\r\nHost: here\r\n\r\n"
CREATED = b'{"status":"created"}'
BODY = b'{"finished":true}'


def receive(peer, expected):
    """Match the whole response or pipeline, allowing arbitrary TCP splits."""
    offset = 0
    while offset < len(expected):
        block = peer.recv(len(expected) - offset)
        if not block or block != expected[offset:offset + len(block)]:
            raise AssertionError(f"short or incorrect HTTP response at offset {offset}, got {block[:80]!r}")
        offset += len(block)


def exchange(peer, request, expected):
    peer.sendall(request)
    receive(peer, expected)


def percentiles(samples):
    ordered = sorted(samples)
    return {f"p{p}": round(ordered[math.ceil(len(ordered) * p / 100) - 1] / 1000, 3)
            for p in (50, 95, 99, 100)}


def value(index):
    return b'{"peer":%d}' % index


def traffic(index, peer, start, ready):
    """A slow connection can miss its own ticks without stopping another client."""
    depth = PIPELINE if index == 0 else 1
    request = (GET % index) * depth
    expected = oracle.answer(200, value(index)) * depth
    counts = [0] * WINDOW_SECONDS
    samples = []
    ready.wait(timeout=10)
    origin = start[0]
    due = origin
    end = origin + WINDOW_SECONDS * SECOND
    while due < end:
        now = time.monotonic_ns()
        if now < due:
            time.sleep((due - now) / SECOND)
            now = time.monotonic_ns()
        if now >= end:
            break
        exchange(peer, request, expected)
        finished = time.monotonic_ns()
        samples.append(finished - now)
        if finished < end:
            counts[(finished - origin) // SECOND] += 1
        # Always skip missed ticks, even when the previous batch ran late.
        due = origin + ((finished - origin) // TICK_NS + 1) * TICK_NS
    return {"peer": index, "depth": depth, "batches_per_second": counts,
            "verified_replies": len(samples) * depth,
            "batch_us": percentiles(samples) if samples else None}


def sustained(peers, trial):
    start = []
    ready = threading.Barrier(len(peers), action=lambda: start.append(time.monotonic_ns()))
    with ThreadPoolExecutor(max_workers=len(peers)) as pool:
        futures = [pool.submit(traffic, i, peer, start, ready) for i, peer in enumerate(peers)]
        rows = [future.result() for future in futures]
    trial["clients"] = rows
    trial["verified_replies"] = sum(row["verified_replies"] for row in rows)
    # Check every connection independently. A large aggregate can hide a stalled client.
    for row in rows:
        if not all(row["batches_per_second"]):
            raise AssertionError(f"no progress in a one-second interval for peer {row['peer']}")


def eof(peer):
    if peer.recv(1):
        raise AssertionError("extra bytes after the final response")


def clean_exit(child):
    out, err = child.communicate(timeout=10)
    if child.returncode or out or err:
        raise AssertionError(f"service exit {child.returncode}, stdout {out[:256]!r}, stderr {err[:256]!r}")


def stop(child, peers, trial):
    from tests.test_http_service import put

    pending, *idle = peers
    request = put("last", BODY, "Expect: 100-continue")
    # Prove the request is in progress, then wait for the stop to reach the
    # service before allowing that request to finish. No timing sleeps.
    exchange(pending, request[:-len(BODY)], b"HTTP/1.1 100 Continue\r\n\r\n")
    start = time.monotonic_ns()
    child.send_signal(signal.SIGTERM)
    for peer in idle:
        eof(peer)
        peer.close()
    exchange(pending, BODY, oracle.answer(201, CREATED, close=True))
    eof(pending)
    pending.close()
    clean_exit(child)
    trial["idle_closed"] = len(idle)
    trial["stop_ms"] = round((time.monotonic_ns() - start) / 1e6, 3)


@contextmanager
def service(program, folder, count, *args):
    """Only the child's inherited listener and loopback clients use this port."""
    family, address, _ = _listen.local_endpoint("127.0.0.1:0")
    with _listen.bound_listener(family, address, 0, count) as listener:
        port = listener.getsockname()[1]
        text = _listen.grant_text(listener.fileno(), count, address, port,
                                  _listen.peer_ranges(["127.0.0.1/32"], address), count)
        with _listen.start(program, list(args), folder, listener, text, _listen.SERVER_VARIABLE,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            listener.close()
            try:
                with ExitStack() as stack:
                    peers = []
                    for _ in range(count):
                        peer = stack.enter_context(socket.create_connection(("127.0.0.1", port), timeout=8))
                        peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        peers.append(peer)
                    yield child, peers
            finally:
                if child.poll() is None:
                    child.kill()


def exercise(program, trial):
    from tests.test_http_service import put

    with tempfile.TemporaryDirectory() as folder:
        with service(program, folder, CLIENTS) as (child, peers):
            for i, peer in enumerate(peers):
                exchange(peer, put(str(i), value(i)), oracle.answer(201, CREATED))
            sustained(peers, trial)
            stop(child, peers, trial)
        # Reopen the same directory in a fresh service. Verify every committed
        # value, including the one acknowledged during shutdown.
        with service(program, folder, 1, "--clients", "1") as (child, (peer,)):
            for i in range(CLIENTS):
                exchange(peer, GET % i, oracle.answer(200, value(i)))
            exchange(peer, b"GET /items/last HTTP/1.1\r\nHost: here\r\n\r\n", oracle.answer(200, BODY))
            peer.shutdown(socket.SHUT_WR)
            eof(peer)
            clean_exit(child)
        trial["reopened_items"] = CLIENTS + 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if os.environ.get("GITHUB_ACTIONS") != "true":
        parser.error("service measurements run only in GitHub Actions")

    report = {"schema": "crank.server-service.v1", "status": "running", "trials": [],
              "window_seconds": WINDOW_SECONDS, "tick_ns": TICK_NS, "expected_trials": TRIALS,
              "clients": CLIENTS, "pipeline": PIPELINE}
    publish(args.output, report)
    try:
        from tests.test_http_service import compile_service

        report["host"] = host_info()
        publish(args.output, report)
        with tempfile.TemporaryDirectory() as build:
            program = compile_service(Path(build))
            for number in range(1, TRIALS + 1):
                trial = {"trial": number, "status": "running"}
                report["trials"].append(trial)
                publish(args.output, report)
                try:
                    with timeout(45):
                        exercise(program, trial)
                except Exception:
                    trial["status"] = "failed"
                    raise
                trial["status"] = "passed"
                publish(args.output, report)
                print(f"trial {number}: {trial['verified_replies']} verified replies, stop {trial['stop_ms']} ms")
    except Exception as exc:
        report.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
        print(report["reason"], file=sys.stderr)
    else:
        report["status"] = "passed"
    publish(args.output, report)
    return int(report["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
