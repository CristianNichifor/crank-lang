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
from tools.bench import server_http_costs as costs
from tools.bench import server_http_occupancy as occupancy
from tools.bench import server_scale as scale
from tools.bench import server_scale_limits as limits
from tools.bench import server_service as http


SIZE = 100_000
READERS = (64, 256, 1024)
TICK_NS = 50_000_000


async def reader(loop, index, peer, origin, phase, probes, *, trace_schedule=False):
    """Skip missed ticks. Only count responses completed inside the window."""
    end = origin + http.WINDOW_SECONDS * http.SECOND
    first = due = origin + phase
    counts = [0] * http.WINDOW_SECONDS
    samples = []
    # Send lateness reuses the clock reading taken for latency. It is kept
    # apart from latency, which still runs from the actual send to the reply.
    behind = []
    starts = []
    attempts = [] if trace_schedule else None
    late_ticks = unsent = 0
    unsent_late = None
    timeout = peer.gettimeout()
    peer.setblocking(False)
    try:
        while due < end:
            now = resumed = time.monotonic_ns()
            if now < due:
                await asyncio.sleep((due - now) / http.SECOND)
                if trace_schedule:
                    resumed = time.monotonic_ns()
            request, expected = probes[(index + len(samples)) % len(probes)]
            start = time.monotonic_ns()
            if start >= end:
                if trace_schedule:
                    attempts.append((due, now, resumed, start))
                # The wake came after the window: this tick and any left were never sent.
                unsent = (end - 1 - due) // TICK_NS + 1
                unsent_late = start - due
                break
            late = start - due if start > due else 0
            starts.append(start - origin)
            behind.append(late)
            if late >= TICK_NS:
                late_ticks += late // TICK_NS
            await loop.sock_sendall(peer, request)
            offset = 0
            while offset < len(expected):
                block = await loop.sock_recv(peer, len(expected) - offset)
                if not block or block != expected[offset:offset + len(block)]:
                    raise AssertionError(f"reader {index} incorrect HTTP response at byte {offset}")
                offset += len(block)
            finished = time.monotonic_ns()
            if trace_schedule:
                attempts.append((due, now, resumed, start))
            samples.append(finished - start)
            if finished < end:
                counts[(finished - origin) // http.SECOND] += 1
            # Even an early timer followed by an immediate reply consumes its tick.
            due = max(due + TICK_NS, first + ((finished - first) // TICK_NS + 1) * TICK_NS)
    finally:
        peer.settimeout(timeout)
    row = {"peer": index, "replies_per_second": counts, "verified_replies": len(samples),
            "latency_us": http.percentiles(samples) if samples else None,
            "late_send_ticks": late_ticks, "unsent_final_ticks": unsent,
            "unsent_final_late_us": None if unsent_late is None else round(unsent_late / 1000, 3),
            # Raw values for the window's pooled figures. summarize removes them.
            RAW_LATE: behind, RAW_START: starts}
    if trace_schedule:
        row[RAW_ATTEMPTS] = attempts
    return row, samples


RAW_LATE = "send_late_ns"
RAW_START = "send_start_ns"
RAW_ATTEMPTS = "attempts_ns"


def send_schedule(rows, raw, skipped):
    """Driver send timing against the scheduled tick, or None for rows without it.

    Every skipped tick has one cause: late_send_ticks passed between a
    scheduled tick and its late send, unsent_final_ticks were due inside the
    window but the wake came after it, and exchange_ticks passed while a
    request was outstanding. Only the last kind can involve the server.
    """
    if any(late is None for late in raw) or any("unsent_final_ticks" not in row for row in rows):
        return None
    pooled = [late for group in raw for late in group]
    late_ticks = sum(row["late_send_ticks"] for row in rows)
    unsent = sum(row["unsent_final_ticks"] for row in rows)
    missed = [row["unsent_final_late_us"] for row in rows if row.get("unsent_final_late_us") is not None]
    return {"sends": len(pooled), "late_us": http.percentiles(pooled) if pooled else None,
            "late_send_ticks": late_ticks, "unsent_final_ticks": unsent,
            "readers_with_unsent_final_tick": sum(row["unsent_final_ticks"] > 0 for row in rows),
            "unsent_final_late_us": {"minimum": min(missed), "maximum": max(missed)} if missed else None,
            "exchange_ticks": skipped - late_ticks - unsent}


def paced_latency(raw, results):
    """Match send lateness to its own exchange after the timed window.

    A scheduled send can wake a little early. As in send_schedule, give
    that send zero delay. A skipped send has no exchange to measure.
    """
    paced = [delay + elapsed for delays, (_, times) in zip(raw, results, strict=True)
             for delay, elapsed in zip(delays, times, strict=True)]
    if not paced:
        return None
    latency = http.percentiles(paced)
    # percentiles retains nanosecond precision. Include ties at the cutoff.
    cutoff = round(latency["p99"] * 1000)
    tail = delayed = 0
    for delays, (_, times) in zip(raw, results, strict=True):
        for delay, elapsed in zip(delays, times, strict=True):
            if delay + elapsed >= cutoff:
                tail += 1
                delayed += delay > elapsed
    return {"latency_us": latency, "tail_replies": tail, "tail_send_delay_longer": delayed}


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
    # Taken out before any check can fail, so a report never holds the raw values.
    raw = [row.pop(RAW_LATE, None) for row, _ in results]
    starts = [row.pop(RAW_START, None) for row, _ in results]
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
    if all(group is not None for group in starts):
        window["outstanding"] = costs.outstanding(starts, results, http.WINDOW_SECONDS * http.SECOND)
    schedule = send_schedule(rows, raw, window["skipped_ticks"])
    if schedule is not None:
        # Evidence only. It never fails a window or changes its counts.
        window["send_schedule"] = schedule
        paced = paced_latency(raw, results)
        if paced is not None:
            window["paced"] = paced
    for row, times in results:
        counts = row["replies_per_second"]
        if len(counts) != http.WINDOW_SECONDS or min(counts) < 1:
            raise AssertionError(f"missing progress for HTTP peer {row['peer']}")
        if (not sum(counts) <= len(times) <= sum(counts) + 1 or len(times) != row["verified_replies"]
                or len(times) > http.WINDOW_SECONDS * http.SECOND // TICK_NS):
            raise AssertionError(f"incorrect HTTP reply accounting for peer {row['peer']}")


def resource_changes(window, process, occupied=None):
    before = window[f"{process}_before"]
    after = window[f"{process}_after"]
    if min(before["descriptors"], after["descriptors"]) < (SIZE if occupied is None else occupied):
        raise AssertionError(f"{process} descriptor count below HTTP occupancy")
    if after["cpu_seconds"] < before["cpu_seconds"]:
        raise AssertionError(f"{process} CPU counter decreased")
    return {"cpu_ms": round(1000 * (after["cpu_seconds"] - before["cpu_seconds"]), 3),
            "rss_delta_bytes": after["rss_bytes"] - before["rss_bytes"],
            "descriptor_delta": after["descriptors"] - before["descriptors"]}


def measure_window(child, peers, window, save):
    limits.recheck(window, len(peers))
    occupancy.verify(peers, window, "verified_before", 0)
    save()
    window["server_before"] = scale.snapshot(child.pid)
    window["driver_before"] = scale.snapshot(os.getpid())
    with costs.tasks(window, [child.pid]):
        results = asyncio.run(traffic(peers, window["readers"]))
    window["server_after"] = scale.snapshot(child.pid)
    window["driver_after"] = scale.snapshot(os.getpid())
    summarize(window, results)
    window["resources"] = {name: resource_changes(window, name) for name in ("server", "driver")}
    save()
    occupancy.verify(peers, window, "verified_after", 1)
    if window["verified_before"] != SIZE or window["verified_after"] != SIZE:
        raise AssertionError("incomplete HTTP occupancy verification")


def cohort_summary(count, windows, expected):
    """Keep window identities so a brief slowdown is visible in the report."""
    if len(windows) != expected or any(
            row["number"] != i or row["readers"] != count or row["status"] != "passed"
            for i, row in enumerate(windows, 1)):
        raise AssertionError(f"incomplete windows for {count} readers")
    worst = max(windows, key=lambda row: row["latency_us"]["p99"])
    weakest = min(windows, key=lambda row: row["fairness"]["minimum_to_median"])
    summary = {"readers": count, "windows": expected,
               "median_window_p99_us": median(row["latency_us"]["p99"] for row in windows),
               "worst_p99": {"window": worst["number"], "us": worst["latency_us"]["p99"]},
               "lowest_fairness": {"window": weakest["number"], **weakest["fairness"]}}
    for field in ("verified_replies", "in_window_replies", "late_replies", "skipped_ticks"):
        summary[field] = sum(row[field] for row in windows)
    if all("p95" in row["latency_us"] and "replies_per_second" in row for row in windows):
        summary["median_window_p95_us"] = median(row["latency_us"]["p95"] for row in windows)
        summary["median_window_replies_per_second"] = median(row["replies_per_second"] for row in windows)
    measured = [costs.metrics(row) for row in windows]
    medians = {key: median(row[key] for row in measured)
               for key in measured[0] if all(key in row for row in measured)}
    if medians:
        summary["median_window_costs"] = medians
    # Absent from reports written before send lateness was measured.
    if all(row.get("send_schedule") and row["send_schedule"]["late_us"] for row in windows):
        timing = [row["send_schedule"] for row in windows]
        latest = max(windows, key=lambda row: row["send_schedule"]["late_us"]["p99"])
        summary["send_schedule"] = {
            "median_window_late_p99_us": median(each["late_us"]["p99"] for each in timing),
            "worst_late_p99": {"window": latest["number"], "us": latest["send_schedule"]["late_us"]["p99"]},
            "max_late_us": max(each["late_us"]["p100"] for each in timing),
            **{field: sum(each[field] for each in timing)
               for field in ("late_send_ticks", "unsent_final_ticks", "exchange_ticks")}}
    if all("paced" in row for row in windows):
        summary["median_window_paced_p99_us"] = median(row["paced"]["latency_us"]["p99"] for row in windows)
    for name in ("server", "driver"):
        summary[name] = {
            "cpu_ms": round(sum(row["resources"][name]["cpu_ms"] for row in windows), 3),
            "max_observed_rss_bytes": max(row[f"{name}_{edge}"]["rss_bytes"]
                                          for row in windows for edge in ("before", "after")),
        }
    return summary


def run_cohorts(stage, save, measure_one):
    stage["windows"] = []
    stage["cohorts"] = []
    expected = stage.get("windows_per_cohort", 1)
    for count in stage.get("reader_counts", READERS):
        start = len(stage["windows"])
        for number in range(1, expected + 1):
            window = {"size": SIZE, "readers": count, "number": number, "status": "running"}
            stage["windows"].append(window)
            save()
            try:
                measure_one(window)
            except Exception as exc:
                window.update(status="unavailable" if isinstance(exc, capacity.Unavailable) else "failed",
                              reason=str(exc))
                raise
            window["status"] = "passed"
            save()
        stage["cohorts"].append(cohort_summary(count, stage["windows"][start:], expected))


def measure(child, port, peers, sources, stage, save):
    occupancy.populate(child, port, peers, sources, stage, save)
    costs.admission(stage)
    run_cohorts(stage, save, lambda window: measure_window(child, peers, window, save))
    stage.update(status="passed", occupied=len(peers))
    save()


def admit(stage):
    try:
        limits.preflight(SIZE, stage)
        # One epoll registration per active reader in the driver in addition
        # to each server's watches and the event loop wakeup descriptor.
        ceiling = stage["limits"]
        loops = 2 if stage.get("compare_drivers") else 1
        ceiling["required_epoll_watches"] = SIZE + max(READERS) + 2 * stage.get("shards", 1) + loops
        limits.require(ceiling, "combined epoll watches", ceiling["epoll_max_user_watches"],
                       ceiling["required_epoll_watches"])
        if ceiling["blockers"]:
            raise capacity.Unavailable("; ".join(ceiling["blockers"]))
    except capacity.Unavailable as exc:
        stage.update(status="unavailable", reason=str(exc))
        raise


def run(report, save):
    from tests.test_http_service import compile_service

    report["host"] = capacity.host_info()
    stage, *sharded = report["stages"]
    for each in report["stages"]:
        admit(each)
    save()
    # The optional comparison shares this deadline with the baseline.
    with tempfile.TemporaryDirectory() as build, capacity.timeout(600):
        program = compile_service(Path(build))
        if stage.get("compare_drivers"):
            from tools.bench import server_http_drivers as drivers

            occupancy.sweep(program, [stage], report, save, measure_stage=drivers.measure)
        elif report.get("pairs", 1) > 1:
            from tools.bench import server_http_shards as shards

            shards.run_pairs(program, report, save)
        else:
            occupancy.sweep(program, [stage], report, save, measure_stage=measure)
            for other in sharded:
                from tools.bench import server_http_shards as shards

                shards.sweep(program, other, save)
                report["comparison"] = shards.compare(stage, other)
    report["status"] = "passed"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--windows", choices=("1", "8", "drivers"), default="1",
                        help="windows per cohort or compare one and two driver processes")
    parser.add_argument("--shards", type=int, choices=(1, 2, 4), default=1,
                        help="also run the same load across this many service processes, one window per cohort")
    parser.add_argument("--pairs", type=int, choices=(1, 2, 4), default=1,
                        help="repeat the --shards comparison in alternating order with only the largest cohort")
    args = parser.parse_args(argv)
    if args.shards > 1 and args.windows != "1":
        parser.error("the sharded comparison supports one window per cohort")
    if args.pairs > 1 and args.shards == 1:
        parser.error("repeated pairs require a sharded comparison")
    if (sys.platform != "linux" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.environ.get("CRANK_SERVICE_RUNNER") != "github-hosted"
            or os.environ.get("CRANK_HTTP_READERS") != "true"):
        parser.error("requires a manual HTTP reader run on GitHub-hosted Linux")
    windows = 4 if args.windows == "drivers" else int(args.windows)
    report = {"schema": "crank.http-readers.v1", "status": "running",
              "stages": [{"size": SIZE, "status": "pending", "windows_per_cohort": windows}],
              "reader_counts": READERS,
              "window_seconds": http.WINDOW_SECONDS, "tick_ns": TICK_NS, "pipeline": 1}
    if args.windows == "drivers":
        report["schema"] = "crank.http-reader-drivers.v1"
        report["stages"][0]["compare_drivers"] = True
    elif args.pairs > 1:
        from tools.bench import server_http_shards as shards

        report.update(pairs=args.pairs, reader_counts=shards.PAIR_READERS,
                      stages=shards.pair_stages(args.pairs, args.shards))
    elif args.shards > 1:
        report["stages"].append({"size": SIZE, "status": "pending", "shards": args.shards,
                                 "windows_per_cohort": windows})

    def save():
        capacity.publish(args.output, report)

    save()
    try:
        run(report, save)
    except Exception as exc:
        report.update(status="unavailable" if isinstance(exc, capacity.Unavailable) else "failed",
                      reason=f"{type(exc).__name__}: {exc}")
        for stage in report["stages"][1:]:
            if stage["status"] == "pending":
                stage.update(status="skipped", reason=report["reason"])
        print(report["reason"], file=sys.stderr)
    save()
    return int(report["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
