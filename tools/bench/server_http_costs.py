"""Separate connection setup, scheduler accounting and depth-one HTTP exchanges."""
from contextlib import contextmanager
import os
from pathlib import Path
import time


def admission(stage):
    """Summarize only the connection tranches, before seeding and paced GETs."""
    tranches = stage.get("tranches")
    if not tranches:
        return
    connected = 0
    for row in tranches:
        if row["from"] != connected or row["to"] <= connected:
            raise AssertionError("incorrect HTTP admission tranche")
        connected = row["to"]
    if connected != stage["size"]:
        raise AssertionError("incomplete HTTP admission")
    fields = ("elapsed_ms", "bind_ms", "connect_ms", "server_cpu_ms", "driver_user_ms", "driver_system_ms")
    stage["admission"] = {"connections": connected,
                          **{key: round(sum(row[key] for row in tranches), 3) for key in fields}}


def outstanding(starts, results, duration):
    """Time-weighted depth from start of send to complete verification.

    Keep idle time and clip the last reply to the window. An exchange that
    spans the right edge still occupies its slot until that edge.
    """
    events = []
    for offsets, (_, times) in zip(starts, results, strict=True):
        previous = None
        for start, elapsed in zip(offsets, times, strict=True):
            if (previous is not None and start < previous) or start >= duration or elapsed < 0:
                raise AssertionError("incorrect depth-one HTTP exchange timing")
            previous = start + elapsed
            if elapsed and previous > 0:
                # Timers may wake early, even just before the origin.
                events.append((max(start, 0), 1))
                events.append((min(previous, duration), -1))
    # End before start on ties. Use elapsed time at each depth, never
    # a percentile of the depths sampled only when requests arrive.
    elapsed_at = [0] * (len(results) + 1)
    last = depth = 0
    events.sort()
    for now, change in events:
        elapsed_at[depth] += now - last
        depth += change
        last = now
    elapsed_at[0] += duration - last
    cumulative = 0
    for count, ns in enumerate(elapsed_at):
        cumulative += ns
        if cumulative * 100 >= duration * 95:
            break
    return {"mean": round(sum(i * ns for i, ns in enumerate(elapsed_at)) / duration, 6),
            "p95": count, "max": max(i for i, ns in enumerate(elapsed_at) if ns),
            "idle_share": round(elapsed_at[0] / duration, 6)}


def counters(pid):
    """Linux task counters for the main thread. Other hosts may lack them."""
    try:
        runtime, waiting, slices = map(int, Path(f"/proc/{pid}/schedstat").read_text().split())
    except (OSError, ValueError):
        return None
    if runtime <= 0 or waiting < 0 or slices <= 0:
        return None
    return runtime, waiting, slices


def delta(before, after):
    if before is None or after is None or any(b > a for b, a in zip(before, after, strict=True)):
        return None
    return {"cpu_ms": round((after[0] - before[0]) / 1e6, 3),
            # Two lifetime zeros cannot distinguish disabled accounting.
            "runqueue_ms": round((after[1] - before[1]) / 1e6, 3) if after[1] else None,
            "slices": after[2] - before[2]}


@contextmanager
def tasks(window, servers):
    """Exclude the two large /proc/fd walks and all occupancy probes."""
    pids = [os.getpid(), *servers]
    before = [counters(pid) for pid in pids]
    start = time.monotonic_ns()
    yield
    elapsed = time.monotonic_ns() - start
    driver, *services = [delta(old, counters(pid)) for old, pid in zip(before, pids, strict=True)]
    window["tasks"] = {"elapsed_ms": round(elapsed / 1e6, 3), "driver": driver, "servers": services}


def metrics(window):
    """Only total server counters if every shard supplied them."""
    figures = {}
    if "outstanding" in window:
        figures.update({f"outstanding_{name}": value for name, value in window["outstanding"].items()})
    if "tasks" in window:
        tasks = window["tasks"]
        for name, rows in (("driver", [tasks["driver"]]), ("server", tasks["servers"])):
            if rows and all(rows):
                cpu = round(sum(row["cpu_ms"] for row in rows), 3)
                figures[f"{name}_task_cpu_ms"] = cpu
                if window.get("verified_replies"):
                    figures[f"{name}_task_us_per_reply"] = round(1000 * cpu / window["verified_replies"], 6)
                if all(row["runqueue_ms"] is not None for row in rows):
                    figures[f"{name}_runqueue_ms"] = round(sum(row["runqueue_ms"] for row in rows), 3)
                if name == "server":
                    figures["busiest_server_cpu_ms"] = max(row["cpu_ms"] for row in rows)
    return figures
