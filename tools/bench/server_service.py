"""Measure the persistent HTTP application on a disposable Actions loopback listener."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import math
import os
from pathlib import Path
import signal
import socket
from statistics import median
import subprocess
import sys
import tempfile
import threading
import time

from applications.http_service import oracle
from tools.bench import server_scale_limits
from tools.bench.server_capacity import Unavailable, descriptors, host_info, publish, timeout
from tools.connected_stream import _listen

TRIALS = 3
CLIENTS = 12
TURNOVER_SLOTS = 128
EXTENDED_SLOTS = 1000
LINUX_SLOTS = 10_000
LINUX_REPLACE_NS = 2_500_000
PIPELINE = 32
WINDOW_SECONDS = 4
SUSTAINED_WINDOWS = 8
LONG_WINDOWS = 32
SLOW_REPLIES = 256
SLOW_BODY = b'"' + b"q" * 64000 + b'"'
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


def active_value(number):
    return b'{"active":%d}' % number


def traffic(index, peer, start, ready, number=None, replace=None, tick_ns=TICK_NS):
    """A slow connection can miss its own ticks without stopping another client."""
    depth = PIPELINE if index == 0 else 1
    key = index if replace is None else 0
    request = (GET % key) * depth
    expected = oracle.answer(200, value(key)) * depth
    counts = [0] * WINDOW_SECONDS
    if number is not None:
        # Replace one GET in each of the first two batches of every
        # second. A pipeline still has depth 32, a single read depth 1.
        checks = {}
        for name, answer in (("active", oracle.answer(200, active_value(number))),
                             ("tail", oracle.answer(404, oracle.said("no such item")))):
            read = f"GET /items/{name}-{number} HTTP/1.1\r\nHost: here\r\n\r\n".encode()
            checks[name] = (read + (GET % index) * (depth - 1),
                            answer + oracle.answer(200, value(index)) * (depth - 1))
        visibility = [{} for _ in counts]
    samples = []
    ready.wait(timeout=10)
    origin = start[0]
    due = origin
    previous = gap_start = origin
    longest = 0
    end = origin + WINDOW_SECONDS * SECOND
    while due < end:
        now = time.monotonic_ns()
        if now < due:
            time.sleep((due - now) / SECOND)
            now = time.monotonic_ns()
        if now >= end:
            break
        probe = None
        if number is not None:
            second = (now - origin) // SECOND
            seen = visibility[second]
            if "tail" not in seen:
                probe = "active" if "active" not in seen else "tail"
        if replace is not None:
            peer = replace()
        if probe:
            try:
                exchange(peer, *checks[probe])
            except (AssertionError, OSError) as exc:
                raise AssertionError(f"peer {index} second {second + 1} {probe} check failed: {exc}") from exc
        else:
            exchange(peer, request, expected)
        finished = time.monotonic_ns()
        if probe:
            # Keep a late result in its starting interval for diagnosis.
            seen[probe] = (finished - origin - second * SECOND) / 1000
        samples.append(finished - now)
        if finished < end:
            counts[(finished - origin) // SECOND] += 1
            if finished - previous > longest:
                gap_start, longest = previous, finished - previous
            previous = finished
        # Always skip missed ticks, even when the previous batch ran late.
        due = origin + ((finished - origin) // tick_ns + 1) * tick_ns
    # Include both window edges. A pause can straddle two occupied
    # one-second bins, and the final reply can arrive after the window.
    if end - previous > longest:
        gap_start, longest = previous, end - previous
    row = {"peer": index, "depth": depth, "batches_per_second": counts,
           "max_gap": {"offset_us": (gap_start - origin) / 1000, "us": longest / 1000},
           "verified_replies": len(samples) * depth,
           "batch_us": percentiles(samples) if samples else None}
    if number is not None:
        row["visibility_us"] = visibility
    return row, samples


def record_progress(summary, row, origin):
    # Use only on-time completions for progress. A late batch can still
    # contribute to its own peer's latency distribution.
    for second, count in enumerate(row["batches_per_second"], 1):
        minimum = summary.get("min_progress")
        if minimum is None or count < minimum["batches"]:
            summary["min_progress"] = {**origin, "second": second, "batches": count}
    gap = row.get("max_gap")
    if gap and ("max_gap" not in summary or gap["us"] > summary["max_gap"]["us"]):
        summary["max_gap"] = {**origin, **gap}


def extremes_by_depth(windows):
    """Keep the weakest peer-second, longest gap and worst p99s at each depth."""
    result = {}
    for window in windows:
        for row in window["clients"]:
            group = result.setdefault(str(row["depth"]), {})
            origin = {"peer": row["peer"]}
            if "number" in window:
                origin["window"] = window["number"]
            record_progress(group, row, origin)
            for second, seen in enumerate(row.get("visibility_us", []), 1):
                for name, offset in seen.items():
                    key = f"latest_{name}_us"
                    if key not in group or offset > group[key]["us"]:
                        group[key] = {**origin, "second": second, "us": offset}
            if row["batch_us"] is not None:
                p99 = row["batch_us"]["p99"]
                worst = group.get("max_peer_p99_us")
                if worst is None or p99 > worst["us"]:
                    group["max_peer_p99_us"] = {**origin, "us": p99}
        for depth, summary in window.get("by_depth", {}).items():
            if summary.get("batch_us") is None:
                continue
            p99 = summary["batch_us"]["p99"]
            worst = result[depth].get("max_window_p99_us")
            if worst is None or p99 > worst["us"]:
                result[depth]["max_window_p99_us"] = {"us": p99}
                if "number" in window:
                    result[depth]["max_window_p99_us"]["window"] = window["number"]
    return result


def reader_fairness(windows):
    """Compare equally paced readers that keep their sockets across completed windows."""
    totals = {}
    for window in windows:
        groups = {}
        for row in window["clients"]:
            # Verified reply totals also include late batches and depend on pipeline depth.
            groups.setdefault(str(row["depth"]), []).append(row)
        for depth, rows in groups.items():
            counts = {row["peer"]: sum(row["batches_per_second"]) for row in rows}
            middle = median(counts.values())
            peers = totals.setdefault(depth, {})
            for row in rows:
                peer = row["peer"]
                batches = counts[peer]
                reader = peers.setdefault(peer, {"peer": peer, "batches": 0, "windows_below_median": 0,
                                                 "window_p99s": []})
                record_progress(reader, row, {"window": window["number"]})
                reader["batches"] += batches
                reader["window_p99s"].append(row["batch_us"]["p99"])
                if batches < middle:
                    reader["windows_below_median"] += 1

    result = {}
    for depth, peers in totals.items():
        readers = sorted(peers.values(), key=lambda row: (row["batches"], row["peer"]))
        middle = median(row["batches"] for row in readers)
        for reader in readers:
            # A paced reader may hit every tick while consistently finishing later.
            reader["median_window_p99_us"] = round(median(reader.pop("window_p99s")), 4)
            reader["ratio_to_median"] = (round(reader["batches"] / middle, 6)
                                         if len(readers) > 1 and middle else None)
        result[depth] = {"windows": len(windows), "median_batches": middle, "readers": readers}
    return result


def complete_window(scenario, window, checkpoint):
    # A later failure retains its own evidence without changing the completed summaries.
    window["status"] = "passed"
    scenario["worst_by_depth"] = extremes_by_depth(scenario["windows"])
    scenario["fairness_by_depth"] = reader_fairness(scenario["windows"])
    if "turnover" in window:
        # The replacement worker has its own cadence and no persistent socket.
        record_progress(scenario.setdefault("replacement_progress", {}), window["turnover"],
                        {"window": window["number"]})
    checkpoint()


def sustained(peers, trial, replace=None):
    start = []
    workers = len(peers) + int(replace is not None)
    ready = threading.Barrier(workers, action=lambda: start.append(time.monotonic_ns()))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pressure = trial.get("number") if replace is None else None
        futures = [pool.submit(traffic, i, peer, start, ready, pressure)
                   for i, peer in enumerate(peers)]
        if replace is not None:
            fresh = pool.submit(traffic, len(peers), None, start, ready, None, replace,
                                trial.get("replacement_tick_ns", TICK_NS))
        rows, pooled = [], {}
        for future in futures:
            row, samples = future.result()
            rows.append(row)
            # One sample per whole batch, even for pipelined requests. Keep
            # raw times only until the pooled distribution has been computed.
            pooled.setdefault(str(row["depth"]), []).extend(samples)
        if replace is not None:
            # A fresh connection pays for close, connect and a first GET.
            # Do not pool that with reads on persistent connections.
            trial["turnover"], _ = fresh.result()
    trial["clients"] = rows
    trial["verified_replies"] = sum(row["verified_replies"] for row in rows)
    trial["by_depth"] = extremes_by_depth([trial])
    for depth, samples in pooled.items():
        trial["by_depth"][depth].update(verified_batches=len(samples),
                                        batch_us=percentiles(samples) if samples else None)
    # Check every connection independently. A large aggregate can hide a stalled client.
    if replace is not None and not all(trial["turnover"]["batches_per_second"]):
        raise AssertionError("no verified replacement in a one-second interval")
    for row in rows:
        if not all(row["batches_per_second"]):
            raise AssertionError(f"no progress in a one-second interval for peer {row['peer']}")
        for second, seen in enumerate(row.get("visibility_us", []), 1):
            for name in ("active", "tail"):
                if name not in seen or seen[name] >= SECOND // 1000:
                    raise AssertionError(f"peer {row['peer']} second {second} missed {name} check")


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
def listener_process(program, folder, count, *args, peer_range="127.0.0.1/32", each=None):
    """Only the child's inherited listener and loopback clients use this port."""
    family, address, _ = _listen.local_endpoint("127.0.0.1:0")
    with _listen.bound_listener(family, address, 0, count) as listener:
        port = listener.getsockname()[1]
        text = _listen.grant_text(listener.fileno(), count, address, port,
                                  _listen.peer_ranges([peer_range], address), count if each is None else each)
        with _listen.start(program, list(args), folder, listener, text, _listen.SERVER_VARIABLE,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            listener.close()
            try:
                yield child, port
            finally:
                if child.poll() is None:
                    child.kill()


@contextmanager
def service(program, folder, count, *args):
    with listener_process(program, folder, count, *args) as (child, port):
        with ExitStack() as stack:
            peers = []
            for _ in range(count):
                peer = stack.enter_context(socket.create_connection(("127.0.0.1", port), timeout=8))
                peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                peers.append(peer)
            yield child, peers


def pressure_window(peers, slow, window):
    """Observe the queued PUT on a different connection before and after the drain."""
    from tests.test_http_service import put

    number = window["number"]
    marker = f"tail-{number}"
    body = str(number).encode()
    check = b"GET /items/%s HTTP/1.1\r\nHost: here\r\n\r\n" % marker.encode()
    missing = oracle.answer(404, oracle.said("no such item"))
    read = b"GET /items/large HTTP/1.1\r\nHost: here\r\n\r\n"
    expected = oracle.answer(200, SLOW_BODY)
    slow.sendall(read * SLOW_REPLIES + put(marker, body))
    # Establish that the first response has started, without draining the socket.
    if slow.recv(1, socket.MSG_PEEK) != expected[:1]:
        raise AssertionError("slow reader did not receive a response")
    start = time.monotonic_ns()
    exchange(peers[0], check, missing)
    window["pending_before"] = True
    # Keep one ordinary write outside the timed read samples. The slow
    # connection's queued PUT must remain pending throughout both probes.
    active = f"active-{number}"
    payload = active_value(number)
    request = put(active, payload)
    created = oracle.answer(201, CREATED)
    sent = time.monotonic_ns()
    exchange(peers[1], request, created)
    window["active_put_us"] = (time.monotonic_ns() - sent) / 1000
    sustained(peers, window)
    readback = b"GET /items/%s HTTP/1.1\r\nHost: here\r\n\r\n" % active.encode()
    exchange(peers[0], readback, oracle.answer(200, payload))
    window["active_visible_before_drain"] = True
    exchange(peers[0], check, missing)
    window["pending_after"] = True
    drain = time.monotonic_ns()
    window["paused_ms"] = round((drain - start) / 1e6, 3)
    window["drained_replies"] = 0
    for _ in range(SLOW_REPLIES):
        receive(slow, expected)
        window["drained_replies"] += 1
    receive(slow, oracle.answer(201, CREATED))
    window["drain_ms"] = round((time.monotonic_ns() - drain) / 1e6, 3)
    window["drained_get_bytes"] = SLOW_REPLIES * len(expected)
    exchange(peers[0], check, oracle.answer(200, body))
    window["visible_after_drain"] = True


def backpressure(program, scenario, checkpoint):
    with tempfile.TemporaryDirectory() as folder:
        run_windows(program, folder, scenario, checkpoint)
        reopen(program, folder, scenario, scenario["expected_windows"])


def run_windows(program, folder, scenario, checkpoint):
    from tests.test_http_service import put

    with service(program, folder, CLIENTS + 1) as (child, connections):
        *peers, slow = connections
        slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 128 * 1024)
        scenario["receive_buffer_bytes"] = slow.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        for i, peer in enumerate(peers):
            exchange(peer, put(str(i), value(i)), oracle.answer(201, CREATED))
        exchange(slow, put("large", SLOW_BODY), oracle.answer(201, CREATED))
        for number in range(1, scenario["expected_windows"] + 1):
            window = {"number": number, "status": "running"}
            scenario["windows"].append(window)
            checkpoint()
            try:
                pressure_window(peers, slow, window)
            except Exception:
                window["status"] = "failed"
                raise
            complete_window(scenario, window, checkpoint)
            print(f"pressure window {number}: {window['verified_replies']} active replies, "
                  f"{window['drained_get_bytes']} bytes drained", flush=True)
        stop(child, connections, scenario)


def confirm_occupancy(peers, window, field):
    """Require a full HTTP response, even on slots that have just connected."""
    window[field] = 0
    for i, peer in enumerate(peers):
        key = i if i < CLIENTS else 0
        exchange(peer, GET % key, oracle.answer(200, value(key)))
        window[field] += 1


def turnover(program, scenario, checkpoint):
    """Replace one occupied slot at a time alongside the usual twelve readers."""
    from tests.test_http_service import put

    with tempfile.TemporaryDirectory() as folder, service(program, folder, scenario["connections"]) as (child, peers):
        for i, peer in enumerate(peers[:CLIENTS]):
            exchange(peer, put(str(i), value(i)), oracle.answer(201, CREATED))
        address = peers[0].getpeername()
        slot = CLIENTS
        replaced = set()
        scenario["verified_replacements"] = 0

        def replace():
            nonlocal slot
            old = peers[slot]
            old.shutdown(socket.SHUT_WR)
            eof(old)
            old.close()
            peer = peers[slot] = socket.create_connection(address, timeout=8)
            peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            replaced.add(slot)
            slot = slot + 1 if slot + 1 < len(peers) else CLIENTS
            return peer

        try:
            for number in range(1, scenario["expected_windows"] + 1):
                window = {"number": number, "status": "running"}
                scenario["windows"].append(window)
                checkpoint()
                try:
                    if len(peers) != scenario["connections"]:
                        raise AssertionError(f"opened {len(peers)} of {scenario['connections']} connections")
                    window["replacement_tick_ns"] = scenario.get("replacement_tick_ns", TICK_NS)
                    confirm_occupancy(peers, window, "verified_before")
                    sustained(peers[:CLIENTS], window, replace)
                    confirm_occupancy(peers, window, "verified_after")
                except Exception:
                    window["status"] = "failed"
                    raise
                fresh = window["turnover"]
                # Count a slot only after every first GET in its window passed.
                # Revisiting a slot cannot stand in for one we never reached.
                scenario["verified_replacements"] += fresh["verified_replies"]
                scenario["distinct_replaced"] = len(replaced)
                complete_window(scenario, window, checkpoint)
                print(f"turnover {len(peers)} slots window {number}: {fresh['verified_replies']} replacements, "
                      f"p99 {fresh['batch_us']['p99']} us", flush=True)
            stop(child, peers, scenario)
        finally:
            # The service context owns only the original sockets.
            for peer in peers[CLIENTS:]:
                peer.close()
        reopen(program, folder, scenario)


def extended_turnover(program, scenario, checkpoint):
    """Cover every rotating slot on a second server with a larger grant."""
    with descriptors(scenario["connections"], scenario):
        checkpoint()
        turnover(program, scenario, checkpoint)
    expected = scenario["connections"] - CLIENTS
    if scenario["distinct_replaced"] != expected:
        raise AssertionError(f"replaced only {scenario['distinct_replaced']} of {expected} rotating slots")


def linux_turnover(program, scenario, checkpoint):
    """Check resources before opening the larger Linux-only HTTP fixture."""
    size = scenario["connections"]
    server_scale_limits.preflight(size, scenario)
    limits = scenario["limits"]
    limits["http_sources"] = 1
    # HTTP uses one loopback address. Reserve a port for every replacement
    # through the last window, even if the kernel reuses none of them.
    ticks = math.ceil(WINDOW_SECONDS * SECOND / scenario["replacement_tick_ns"])
    required = limits["http_port_budget"] = size + ticks * scenario["expected_windows"]
    server_scale_limits.require(limits, "single-address ports", limits["usable_ports"], required)
    if limits["conntrack_available"] is not None:
        server_scale_limits.require(limits, "connection tracking slots", limits["conntrack_available"], required)
    if limits["blockers"]:
        raise Unavailable("; ".join(limits["blockers"]))
    extended_turnover(program, scenario, checkpoint)


def long_turnover(program, scenario, checkpoint):
    """Require a complete receipt for every persistent reader through the restart."""
    linux_turnover(program, scenario, checkpoint)
    if len(scenario["windows"]) != LONG_WINDOWS:
        raise AssertionError("incomplete long turnover run")
    for number, window in enumerate(scenario["windows"], 1):
        if (window["number"] != number or window["status"] != "passed"
                or window["verified_before"] != LINUX_SLOTS or window["verified_after"] != LINUX_SLOTS):
            raise AssertionError(f"incomplete occupancy in window {number}")
        readers = window["clients"]
        if len(readers) != CLIENTS or {row["peer"] for row in readers} != set(range(CLIENTS)):
            raise AssertionError(f"incomplete reader set in window {number}")
        for row in [*readers, window["turnover"]]:
            counts = row["batches_per_second"]
            if len(counts) != WINDOW_SECONDS or min(counts) < 1:
                raise AssertionError(f"missing progress for peer {row['peer']} in window {number}")
    if scenario["idle_closed"] != LINUX_SLOTS - 1 or scenario["reopened_items"] != CLIENTS + 1:
        raise AssertionError("incomplete shutdown or restart verification")


def exercise(program, trial):
    from tests.test_http_service import put

    with tempfile.TemporaryDirectory() as folder:
        with service(program, folder, CLIENTS) as (child, peers):
            for i, peer in enumerate(peers):
                exchange(peer, put(str(i), value(i)), oracle.answer(201, CREATED))
            sustained(peers, trial)
            stop(child, peers, trial)
        reopen(program, folder, trial)


def reopen(program, folder, report, windows=0):
    """Check all acknowledged values in a new process after orderly shutdown."""
    expected = [(str(i), value(i)) for i in range(CLIENTS)]
    expected.append(("last", BODY))
    if windows:
        expected.append(("large", SLOW_BODY))
        expected.extend((f"tail-{i}", str(i).encode()) for i in range(1, windows + 1))
        expected.extend((f"active-{i}", active_value(i)) for i in range(1, windows + 1))
    with service(program, folder, 1, "--clients", "1") as (child, (peer,)):
        for name, body in expected:
            request = b"GET /items/%s HTTP/1.1\r\nHost: here\r\n\r\n" % name.encode()
            exchange(peer, request, oracle.answer(200, body))
        peer.shutdown(socket.SHUT_WR)
        eof(peer)
        clean_exit(child)
    report["reopened_items"] = len(expected)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sustained", action="store_true", help="repeat pressure and turnover windows")
    mode.add_argument("--long-turnover", action="store_true", help="32 HTTP windows at 10,000 slots on Linux")
    args = parser.parse_args(argv)
    if os.environ.get("GITHUB_ACTIONS") != "true":
        parser.error("service measurements run only in GitHub Actions")

    if args.long_turnover and (sys.platform != "linux" or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
                               or os.environ.get("CRANK_SERVICE_RUNNER") != "github-hosted"):
        parser.error("long turnover requires a manual run on GitHub-hosted Linux")

    repeat = args.sustained or args.long_turnover
    scenario = {"expected_windows": SUSTAINED_WINDOWS if repeat else 1, "windows": [],
                "status": "pending", "slow_replies": SLOW_REPLIES, "connections": CLIENTS + 1}
    report = {"schema": "crank.server-service.v2", "backpressure": scenario, "status": "running", "trials": [],
              "window_seconds": WINDOW_SECONDS, "tick_ns": TICK_NS, "expected_trials": TRIALS,
              "clients": CLIENTS, "pipeline": PIPELINE}
    rotation = report["turnover"] = {"status": "pending", "connections": TURNOVER_SLOTS,
                                     "expected_windows": scenario["expected_windows"], "windows": []}
    stages = [(backpressure, scenario), (turnover, rotation)]
    if repeat:
        report["extended_turnover"] = {"status": "pending", "connections": EXTENDED_SLOTS,
                                       "expected_windows": SUSTAINED_WINDOWS, "windows": []}
        stages.append((extended_turnover, report["extended_turnover"]))
        if args.long_turnover:
            # Four times as many windows at a quarter of the replacement rate
            # keeps the same port budget without depending on port reuse.
            report["long_turnover"] = {"status": "pending", "connections": LINUX_SLOTS,
                                       "replacement_tick_ns": TICK_NS,
                                       "expected_windows": LONG_WINDOWS, "windows": []}
            stages.append((long_turnover, report["long_turnover"]))
        elif sys.platform == "linux":
            report["linux_turnover"] = {"status": "pending", "connections": LINUX_SLOTS,
                                        "replacement_tick_ns": LINUX_REPLACE_NS,
                                        "expected_windows": SUSTAINED_WINDOWS, "windows": []}
            stages.append((linux_turnover, report["linux_turnover"]))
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
            for run, stage in stages:
                stage["status"] = "running"
                publish(args.output, report)
                try:
                    with timeout(45 + 10 * stage["expected_windows"]):
                        run(program, stage, lambda: publish(args.output, report))
                except Unavailable:
                    stage["status"] = "unavailable"
                    raise
                except Exception:
                    stage["status"] = "failed"
                    raise
                stage["status"] = "passed"
    except Exception as exc:
        report.update(status="unavailable" if isinstance(exc, Unavailable) else "failed",
                      reason=f"{type(exc).__name__}: {exc}")
        print(report["reason"], file=sys.stderr)
    else:
        report["status"] = "passed"
    publish(args.output, report)
    return int(report["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
