"""One HTTP service, paired one- and two-process load generators.

Only the hosted reader trial enters this module. The coordinator retains
all 100,000 sockets. Spawned workers receive just their disjoint active
subset. Result transfer starts after every worker has stopped timing.
"""
import asyncio
from contextlib import contextmanager, ExitStack
import multiprocessing
import os
from statistics import median
import time

from tools.bench import server_capacity as capacity
from tools.bench import server_http_costs as costs
from tools.bench import server_http_occupancy as occupancy
from tools.bench import server_http_readers as readers
from tools.bench import server_scale as scale
from tools.bench import server_scale_limits as limits
from tools.bench import server_service as http


ORDER = (1, 2, 2, 1)
LEAD_NS = 100_000_000


def assignments(peers, count, drivers):
    """Keep global phases and request keys even when splitting readers."""
    if drivers not in (1, 2) or count not in readers.READERS or count % drivers:
        raise ValueError("unsupported HTTP reader split")
    rows = [(index, peers[index], peers[index].gettimeout(), i * readers.TICK_NS // count)
            for i, index in enumerate(readers.slots(count))]
    return [rows[part::drivers] for part in range(drivers)]


async def drive(channel, group):
    loop = asyncio.get_running_loop()
    probes = [(http.GET % key, http.oracle.answer(200, http.value(key))) for key in range(http.CLIENTS)]
    for _, peer, timeout, _ in group:
        # Spawn reconstructs the Python wrapper without its timeout. File
        # status flags are shared with the coordinator's socket descriptor.
        peer.settimeout(timeout)
    channel.send(("ready", None))
    origin = channel.recv()
    before = costs.counters(os.getpid())
    if time.monotonic_ns() >= origin:
        raise TimeoutError("driver missed the common HTTP start")
    cpu = time.process_time_ns()
    tasks = [readers.reader(loop, index, peer, origin, phase, probes, trace_schedule=True) for index, peer, _, phase in group]
    results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=http.WINDOW_SECONDS + 3)
    elapsed_cpu = time.process_time_ns() - cpu
    return results, elapsed_cpu, costs.delta(before, costs.counters(os.getpid()))


def worker(channel, group):
    with channel:
        try:
            results, cpu, task = asyncio.run(drive(channel, group))
            channel.send(("finished", (cpu, task)))
            if channel.recv() != "collect":
                raise AssertionError("incorrect HTTP driver handshake")
            channel.send(("results", (scale.snapshot(os.getpid())["rss_bytes"], results)))
        except Exception as exc:
            channel.send(("error", f"{type(exc).__name__}: {exc}"))
            raise


@contextmanager
def process(context, group):
    parent, child = context.Pipe()
    with parent, child:
        task = context.Process(target=worker, args=(child, group))
        task.start()
        child.close()
        try:
            yield parent
            task.join(5)
            if task.exitcode != 0:
                raise RuntimeError(f"HTTP driver exited with status {task.exitcode}")
        finally:
            if task.is_alive():
                task.kill()
            task.join()
            task.close()


def receive(channel, expected):
    if not channel.poll(15):
        raise TimeoutError(f"HTTP driver timeout waiting for {expected}")
    try:
        kind, data = channel.recv()
    except EOFError as exc:
        raise RuntimeError(f"HTTP driver exited before {expected}") from exc
    if kind != expected:
        raise RuntimeError(f"HTTP driver expected {expected}, received {kind}: {data}")
    return data


MISS_COUNTS = ("late_send_ticks", "exchange_ticks", "unsent_final_ticks")
CUTOFFS = ("already_late", "timer", "after_resume")


def schedule(group, rows, origin):
    """Reconcile each driver's assigned phases with its sends and final wakes.

    Count ticks during exchanges directly, clipping late replies to the
    window. A final wake can account for several opportunities but is just
    one attempt. The coordinator does this work after the timed interval.
    """
    end = origin + http.WINDOW_SECONDS * http.SECOND
    tick = readers.TICK_NS
    totals = dict.fromkeys(MISS_COUNTS, 0)
    wake, overdue, preparation, overrun = [], [], [], []
    final = dict.fromkeys(CUTOFFS, 0)
    for (_, _, _, phase), (row, times) in zip(group, rows, strict=True):
        attempts = row.pop(readers.RAW_ATTEMPTS)
        first = due = origin + phase
        late = exchange = unsent = sent = 0
        # At every earlier tick the same phase has the same time left
        # before the next 50 ms boundary as it has before the cutoff.
        budget = tick - phase
        crossings = 0
        for expected, entry, resumed, start in attempts:
            if expected != due or due >= end or not entry <= resumed <= start:
                raise AssertionError("incorrect HTTP driver attempt")
            if entry < due:
                wake.append(max(0, resumed - due))
            else:
                overdue.append(entry - due)
            preparation.append(start - resumed)
            if start >= end:
                unsent = 1 + (end - 1 - due) // tick
                overrun.append(start - end)
                kind = "already_late" if entry >= end else "timer" if resumed >= end else "after_resume"
                final[kind] += unsent
                due = end
                continue
            if sent >= len(times) or start - origin != row[readers.RAW_START][sent]:
                raise AssertionError("incorrect HTTP driver send")
            if due + tick < end and start - due >= budget:
                crossings += 1
            finished = start + times[sent]
            sent += 1
            crossed = max(0, (start - due) // tick)
            late += crossed
            passed = max(0, (min(finished, end - 1) - due) // tick)
            exchange += passed - crossed
            due += (passed + 1) * tick
        opportunities = 1 + (end - 1 - first) // tick
        if (sent != len(times) or sent + late + exchange + unsent != opportunities
                or late != row["late_send_ticks"] or unsent != row["unsent_final_ticks"]):
            raise AssertionError("incorrect HTTP driver tick accounting")
        # Save only the last attempt and a count. No extra clock reads
        # on the timed path. The last attempt can precede the final tick.
        last, entry, resumed, start = attempts[-1]
        row["edge"] = dict(earlier_crossings=crossings, ticks_before_final=(end - 1 - last) // tick,
                           entry_ns=entry - last, resumed_ns=resumed - last, decision_ns=start - last)
        totals["late_send_ticks"] += late
        totals["exchange_ticks"] += exchange
        totals["unsent_final_ticks"] += unsent
    totals.update(final_by_cutoff=final, timer_waits=len(wake), already_due=len(overdue))
    for name, samples in (("timer_late_us", wake), ("entry_late_us", overdue),
                          ("pre_send_us", preparation), ("cutoff_overrun_us", overrun)):
        totals[name] = http.percentiles(samples) if samples else None
    return totals


def traffic(pid, peers, window):
    context = multiprocessing.get_context("spawn")
    groups = assignments(peers, window["readers"], window["drivers"])
    with ExitStack() as stack:
        channels = [stack.enter_context(process(context, group)) for group in groups]
        for channel in channels:
            receive(channel, "ready")
        before = costs.counters(pid)
        origin = time.monotonic_ns() + LEAD_NS
        for channel in channels:
            channel.send(origin)
        timings = [receive(channel, "finished") for channel in channels]
        window["elapsed_ms"] = round((time.monotonic_ns() - origin + LEAD_NS) / 1e6, 3)
        window["service_task"] = costs.delta(before, costs.counters(pid))
        window["generators"] = []
        results = []
        for channel, group, (cpu, task) in zip(channels, groups, timings, strict=True):
            channel.send("collect")
            rss, rows = receive(channel, "results")
            if [row["peer"] for row, _ in rows] != [index for index, *_ in group]:
                raise AssertionError("incorrect HTTP driver assignment")
            window["generators"].append({
                "schedule": schedule(group, rows, origin),
                "readers": len(group), "verified_replies": sum(len(times) for _, times in rows),
                "cpu_ms": round(cpu / 1e6, 3), "task": task, "rss_bytes": rss,
                "core_share": round(cpu / (http.WINDOW_SECONDS * http.SECOND), 6)})
            results.extend(rows)
    return sorted(results, key=lambda result: result[0]["peer"])


def measure_window(child, peers, window, save):
    limits.recheck(window, len(peers))
    occupancy.verify(peers, window, "verified_before", 0)
    save()
    window["server_before"] = scale.snapshot(child.pid)
    results = traffic(child.pid, peers, window)
    window["server_after"] = scale.snapshot(child.pid)
    readers.summarize(window, results)
    window["resources"] = {"server": readers.resource_changes(window, "server")}
    save()
    occupancy.verify(peers, window, "verified_after", 1)
    if window["verified_before"] != readers.SIZE or window["verified_after"] != readers.SIZE:
        raise AssertionError("incomplete HTTP occupancy verification")


def edge_state(row, budget):
    """Classify the last scheduled opportunity, including one never attempted."""
    edge = row["edge"]
    before, entry, resumed, start, crossings = (
        edge[key] for key in ("ticks_before_final", "entry_ns", "resumed_ns", "decision_ns", "earlier_crossings"))
    ticks = http.WINDOW_SECONDS * http.SECOND // readers.TICK_NS
    suffix = row["unsent_final_ticks"]
    sent = row["verified_replies"]
    if (any(type(x) is not int for x in (before, entry, resumed, start, crossings, suffix, sent))
            or not 0 <= before < ticks or not entry <= resumed <= start or (entry >= 0 and entry != resumed)
            or not 0 <= crossings <= sent - int(not before and not suffix)
            or sent > ticks - before - int(bool(suffix))):
        raise AssertionError("incorrect HTTP edge timing")
    final_due = before * readers.TICK_NS
    if start >= final_due + budget:
        if suffix != before + 1 or row["unsent_final_late_us"] != round(start / 1000, 3):
            raise AssertionError("incorrect HTTP edge cutoff")
        return "unsent_final_ticks"
    if suffix or row["unsent_final_late_us"] is not None:
        raise AssertionError("unexpected HTTP edge cutoff")
    if not before:
        return "sent"
    # The last attempt was sent before the cutoff. The final opportunity
    # passed either before that send or before its reply was verified.
    delayed = row["late_send_ticks"]
    crossed = max(0, start // readers.TICK_NS)
    if (not crossings and start >= budget) or crossed > delayed or before - crossed > ticks - sent - delayed:
        raise AssertionError("incorrect HTTP edge loss attribution")
    return "late_send_ticks" if start >= final_due else "exchange_ticks"


def boundaries(window):
    """Group by time remaining, pooling the two drivers in global phase order."""
    rows = window["clients"]
    n = window["readers"]
    if [row["peer"] for row in rows] != readers.slots(n) or not all("edge" in row for row in rows):
        raise AssertionError("incomplete HTTP edge timings")
    groups = {}
    for i, row in enumerate(rows):
        budget = readers.TICK_NS - i * readers.TICK_NS // n
        limit = next(x for x in (250_000, 500_000, 1_000_000, 2_000_000, readers.TICK_NS) if budget <= x)
        group = groups.setdefault(limit, dict(through_ns=limit, earlier_sent=0, earlier_crossings=0,
                                             sent=0, **dict.fromkeys(MISS_COUNTS, 0), decisions=[]))
        outcome = edge_state(row, budget)
        group[outcome] += 1
        group["earlier_sent"] += row["verified_replies"] - int(outcome == "sent")
        group["earlier_crossings"] += row["edge"]["earlier_crossings"]
        if not row["edge"]["ticks_before_final"]:
            group["decisions"].append(max(0, row["edge"]["decision_ns"]))
    result = []
    for _, group in sorted(groups.items()):
        samples = group.pop("decisions")
        group["final_attempts"] = len(samples)
        group["final_decision_late_us"] = http.percentiles(samples) if samples else None
        result.append(group)
    return result


def observe(window):
    """Signed unused CPU budget of the busiest generator, excluding the coordinator."""
    drivers = window["generators"]
    ticks = window["readers"] * http.WINDOW_SECONDS * http.SECOND // readers.TICK_NS
    if (window["status"] != "passed" or len(drivers) != window["drivers"]
            or any(d["readers"] * len(drivers) != window["readers"] for d in drivers)
            or window["verified_before"] != readers.SIZE or window["verified_after"] != readers.SIZE
            or sum(d["verified_replies"] for d in drivers) != window["verified_replies"]
            or window["verified_replies"] + window["skipped_ticks"] != ticks
            or window["replies_per_second"] * http.WINDOW_SECONDS + window["late_replies"] != window["verified_replies"]):
        raise AssertionError("incomplete HTTP driver receipts")
    metrics = {
        "verified_replies": window["verified_replies"], "replies_per_second": window["replies_per_second"],
        "skipped_ticks": window["skipped_ticks"], "late_replies": window["late_replies"],
        "exchange_p95_us": window["latency_us"]["p95"], "paced_p95_us": window["paced"]["latency_us"]["p95"],
        "send_late_p95_us": window["send_schedule"]["late_us"]["p95"],
        "driver_cpu_ms": round(sum(d["cpu_ms"] for d in drivers), 3),
        "driver_headroom_pct": round(100 * (1 - max(d["core_share"] for d in drivers)), 3),
        "driver_rss_bytes": sum(d["rss_bytes"] for d in drivers),
        "server_rss_bytes": max(window[f"server_{edge}"]["rss_bytes"] for edge in ("before", "after")),
    }
    if all(d["task"] is not None and d["task"]["runqueue_ms"] is not None for d in drivers):
        metrics["max_driver_runqueue_ms"] = max(d["task"]["runqueue_ms"] for d in drivers)
    if window["service_task"] is not None:
        metrics["server_task_cpu_ms"] = window["service_task"]["cpu_ms"]
        if window["service_task"]["runqueue_ms"] is not None:
            metrics["server_runqueue_ms"] = window["service_task"]["runqueue_ms"]
    # Earlier v1 reports such as #532 predate per-driver scheduling data.
    if not any("schedule" in d for d in drivers):
        return metrics
    if not all("schedule" in d for d in drivers):
        raise AssertionError("incomplete HTTP driver schedules")
    for driver in drivers:
        timing = driver["schedule"]
        missed = sum(timing[key] for key in MISS_COUNTS)
        if driver["verified_replies"] + missed != ticks // len(drivers):
            raise AssertionError("incorrect HTTP driver miss totals")
        if sum(timing["final_by_cutoff"][key] for key in CUTOFFS) != timing["unsent_final_ticks"]:
            raise AssertionError("incorrect HTTP driver cutoff totals")
    for field in MISS_COUNTS:
        count = sum(d["schedule"][field] for d in drivers)
        if count != window["send_schedule"][field]:
            raise AssertionError("incorrect HTTP driver miss totals")
        metrics[field] = count
    if any("edge" in row for row in window.get("clients", ())):
        groups = boundaries(window)
        for key in ("earlier_sent", "earlier_crossings", "final_attempts"):
            metrics[key] = sum(group[key] for group in groups)
        metrics["final_skipped"] = window["readers"] - sum(group["sent"] for group in groups)
        if any(sum(group[key] for group in groups) > metrics[key] for key in MISS_COUNTS):
            raise AssertionError("incorrect HTTP edge loss totals")
        if (metrics["earlier_sent"] + window["readers"] - metrics["final_skipped"] != window["verified_replies"]
                or sum(group["unsent_final_ticks"] for group in groups)
                != window["send_schedule"]["readers_with_unsent_final_tick"]):
            raise AssertionError("incorrect HTTP edge send totals")
    for kind in CUTOFFS:
        metrics[f"unsent_{kind}"] = sum(d["schedule"]["final_by_cutoff"][kind] for d in drivers)
    for field in ("timer_late", "pre_send"):
        if all(d["schedule"][field + "_us"] is not None for d in drivers):
            metrics[f"max_driver_{field}_p95_us"] = max(d["schedule"][field + "_us"]["p95"] for d in drivers)
    return metrics


def compare(count, windows):
    """Keep the two orders visible. Equal paced reply counts do not measure capacity."""
    if (tuple(row["drivers"] for row in windows) != ORDER
            or any(row["readers"] != count or row["number"] != i for i, row in enumerate(windows, 1))):
        raise AssertionError("incomplete or mismatched HTTP driver windows")
    pairs = []
    for first, last in zip(windows[::2], windows[1::2], strict=True):
        arms = {row["drivers"]: observe(row) for row in (first, last)}
        one, two = arms[1], arms[2]
        pairs.append({"first_drivers": first["drivers"], "one": one, "two": two,
                      "two_minus_one": {key: round(two[key] - one[key], 6) for key in one if key in two}})
    changes = [pair["two_minus_one"] for pair in pairs]
    summary = {}
    for key in changes[0]:
        if all(key in row for row in changes):
            values = [row[key] for row in changes]
            summary[key] = {"min": min(values), "median": median(values), "max": max(values)}
    return {"readers": count, "pairs": pairs, "difference": summary,
            "fewer_skips_in_both_orders": all(change["skipped_ticks"] < 0 for change in changes),
            "all_sends_with_two_drivers": all(pair["two"]["skipped_ticks"] == 0 for pair in pairs)}


def measure(child, port, peers, sources, stage, save):
    occupancy.populate(child, port, peers, sources, stage, save)
    costs.admission(stage)
    stage.update(available_cpus=len(os.sched_getaffinity(0)), windows=[], comparisons=[])
    for count in readers.READERS:
        start = len(stage["windows"])
        for number, drivers in enumerate(ORDER, 1):
            window = {"size": readers.SIZE, "number": number, "readers": count,
                      "drivers": drivers, "status": "running"}
            stage["windows"].append(window)
            try:
                measure_window(child, peers, window, save)
            except Exception as exc:
                window.update(status="unavailable" if isinstance(exc, capacity.Unavailable) else "failed",
                              reason=f"{type(exc).__name__}: {exc}")
                raise
            window["status"] = "passed"
            save()
        stage["comparisons"].append(compare(count, stage["windows"][start:]))
        save()
    stage.update(status="passed", occupied=len(peers))
    save()
