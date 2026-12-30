"""One paced, depth-one HTTP reader per selected socket on hosted Linux."""
import argparse
import asyncio
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
import time

from tools.bench import server_capacity as capacity
from tools.bench import server_http_occupancy as occupancy
from tools.bench import server_scale as scale
from tools.bench import server_scale_limits as limits
from tools.bench import server_service as http


SIZE = 100_000
READERS = (64, 256, 1024)
TICK_NS = 50_000_000


async def reader(loop, index, peer, origin, phase, probes):
    """Skip missed ticks. Only count responses completed inside the window."""
    end = origin + http.WINDOW_SECONDS * http.SECOND
    first = due = origin + phase
    counts = [0] * http.WINDOW_SECONDS
    samples = []
    timeout = peer.gettimeout()
    peer.setblocking(False)
    try:
        while due < end:
            now = time.monotonic_ns()
            if now < due:
                await asyncio.sleep((due - now) / http.SECOND)
            request, expected = probes[(index + len(samples)) % len(probes)]
            start = time.monotonic_ns()
            if start >= end:
                break
            await loop.sock_sendall(peer, request)
            offset = 0
            while offset < len(expected):
                block = await loop.sock_recv(peer, len(expected) - offset)
                if not block or block != expected[offset:offset + len(block)]:
                    raise AssertionError(f"reader {index} incorrect HTTP response at byte {offset}")
                offset += len(block)
            finished = time.monotonic_ns()
            samples.append(finished - start)
            if finished < end:
                counts[(finished - origin) // http.SECOND] += 1
            due = first + ((finished - first) // TICK_NS + 1) * TICK_NS
    finally:
        peer.settimeout(timeout)
    return {"peer": index, "replies_per_second": counts, "verified_replies": len(samples),
            "latency_us": http.percentiles(samples) if samples else None}, samples


def slots(count):
    # Larger cohorts retain the smaller cohort and add peers between them.
    return [i * SIZE // count for i in range(count)]


async def traffic(peers, count):
    loop = asyncio.get_running_loop()
    probes = [(http.GET % key, http.oracle.answer(200, http.value(key))) for key in range(http.CLIENTS)]
    origin = time.monotonic_ns() + 100_000_000
    tasks = [reader(loop, index, peers[index], origin, i * TICK_NS // count, probes)
             for i, index in enumerate(slots(count))]
    return await asyncio.wait_for(asyncio.gather(*tasks), timeout=http.WINDOW_SECONDS + 3)


def summarize(window, results):
    rows = window["clients"] = [row for row, _ in results]
    if [row["peer"] for row in rows] != slots(window["readers"]):
        raise AssertionError("incorrect HTTP reader set")
    samples = [elapsed for _, times in results for elapsed in times]
    totals = [sum(row["replies_per_second"]) for row in rows]
    middle = median(totals)
    opportunities = window["readers"] * http.WINDOW_SECONDS * http.SECOND // TICK_NS
    window.update(verified_replies=len(samples), in_window_replies=sum(totals),
                  late_replies=len(samples) - sum(totals), skipped_ticks=opportunities - len(samples),
                  replies_per_second=sum(totals) / http.WINDOW_SECONDS,
                  latency_us=http.percentiles(samples) if samples else None,
                  fairness={"minimum": min(totals), "median": middle, "maximum": max(totals),
                            "weakest_peer": rows[totals.index(min(totals))]["peer"],
                            "minimum_to_median": min(totals) / middle if middle else None})
    for row, times in results:
        counts = row["replies_per_second"]
        if len(counts) != http.WINDOW_SECONDS or min(counts) < 1:
            raise AssertionError(f"missing progress for HTTP peer {row['peer']}")
        if not sum(counts) <= len(times) <= sum(counts) + 1 or len(times) != row["verified_replies"]:
            raise AssertionError(f"incorrect HTTP reply accounting for peer {row['peer']}")


def measure(child, port, peers, sources, stage, save):
    occupancy.populate(child, port, peers, sources, stage, save)
    stage["windows"] = []
    for count in READERS:
        window = {"size": SIZE, "readers": count, "status": "running"}
        stage["windows"].append(window)
        save()
        try:
            limits.recheck(window, len(peers))
            occupancy.verify(peers, window, "verified_before", 0)
            save()
            window["server_before"] = scale.snapshot(child.pid)
            window["driver_before"] = scale.snapshot(os.getpid())
            summarize(window, asyncio.run(traffic(peers, count)))
            window["server_after"] = scale.snapshot(child.pid)
            window["driver_after"] = scale.snapshot(os.getpid())
            save()
            occupancy.verify(peers, window, "verified_after", 1)
            if window["server_after"]["descriptors"] < SIZE:
                raise AssertionError("server descriptor count below HTTP occupancy")
        except Exception as exc:
            window.update(status="unavailable" if isinstance(exc, capacity.Unavailable) else "failed",
                          reason=str(exc))
            raise
        window["status"] = "passed"
        save()
    stage.update(status="passed", occupied=len(peers))
    save()


def run(report, save):
    from tests.test_http_service import compile_service

    report["host"] = capacity.host_info()
    stage = report["stages"][0]
    try:
        limits.preflight(SIZE, stage)
        # One epoll registration per active reader in the driver in addition
        # to the server's watches and the event loop wakeup descriptor.
        ceiling = stage["limits"]
        ceiling["required_epoll_watches"] = SIZE + max(READERS) + 3
        limits.require(ceiling, "combined epoll watches", ceiling["epoll_max_user_watches"],
                       ceiling["required_epoll_watches"])
        if ceiling["blockers"]:
            raise capacity.Unavailable("; ".join(ceiling["blockers"]))
    except capacity.Unavailable as exc:
        stage.update(status="unavailable", reason=str(exc))
        raise
    save()
    with tempfile.TemporaryDirectory() as build, capacity.timeout(600):
        occupancy.sweep(compile_service(Path(build)), [stage], report, save, measure_stage=measure)
    report["status"] = "passed"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if (sys.platform != "linux" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.environ.get("CRANK_SERVICE_RUNNER") != "github-hosted"
            or os.environ.get("CRANK_HTTP_READERS") != "true"):
        parser.error("requires a manual HTTP reader run on GitHub-hosted Linux")
    report = {"schema": "crank.http-readers.v1", "status": "running",
              "stages": [{"size": SIZE, "status": "pending"}], "reader_counts": READERS,
              "window_seconds": http.WINDOW_SECONDS, "tick_ns": TICK_NS, "pipeline": 1}

    def save():
        capacity.publish(args.output, report)

    save()
    try:
        run(report, save)
    except Exception as exc:
        report.update(status="unavailable" if isinstance(exc, capacity.Unavailable) else "failed",
                      reason=f"{type(exc).__name__}: {exc}")
        print(report["reason"], file=sys.stderr)
    save()
    return int(report["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
