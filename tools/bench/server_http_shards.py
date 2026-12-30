"""Split the paced HTTP reader trial across independent service processes.

Only server_http_readers starts this, on its opted-in hosted Linux run. The
combined occupancy, readers, sources and connection grants match the single
process baseline. The baseline's descriptor ceiling is divided among the shards.

Limits of the comparison:
- Every shard has its own loopback port and its own items. The driver assigns
  each peer to a shard. There is no shared port, balancing or shared state.
- One Python event loop drives all readers and competes for the same CPUs. A
  high driver_core_share means the driver may hide a server difference.
- Readers are paced, so equal reply counts do not show equal capacity.
- By default the baseline runs first, with one window per cohort. Host noise
  and order effects are not separated from the effect of sharding.
- Repeated pairs alternate which side runs first, with a fresh service each
  time. This balances run position and linear drift over an even number of
  pairs. It does not remove host noise or uneven carryover between runs, and
  two or four pairs are too few for a significance claim.
- Fixed per-process memory and application budgets are repeated per shard.
  Summed RSS counts pages shared between processes more than once.

Reading the driver in a paired summary:
- Latency runs from the actual send to the reply. A reader can miss a
  tick during an exchange or wake too late to send before the window ends.
- CPU share alone cannot establish saturation. A run with no skipped tick
  sent the whole paced load however busy the loop was.
- With send_schedule, the pair verdict names where ticks were missed.
  late_sends means ticks elapsed before a send. unsent_final_only means
  readers woke after the window ended. outstanding_exchange means ticks
  elapsed between send and reply, even for a short exchange starting just
  before the next tick. A single loop cannot separate server delay from a
  late read. mixed_shortfall covers more than one of these across the pair.
- Older reports lack send_schedule. Keep the half-tick heuristic for these
  runs. It infers late sends for fast exchanges and leaves slower ones
  unattributed. An inferred late send could be a missed final timer.
- The conclusion names why a set of pairs is inconclusive. It is a reading of
  the recorded figures, never a pass threshold or a significance claim.
"""
import asyncio
from contextlib import ExitStack
import os
from pathlib import Path
import socket
from statistics import median
import tempfile

from tools.bench import server_capacity as capacity
from tools.bench import server_http_costs as costs
from tools.bench import server_http_occupancy as occupancy
from tools.bench import server_http_readers as readers
from tools.bench import server_scale as scale
from tools.bench import server_scale_limits as limits
from tools.bench import server_service as http


COUNTS = (2, 4)
PAIR_READERS = readers.READERS[-1:]
SIDES = ("single", "sharded")
# Diagnostic label only. It never gates a run or changes a status.
DRIVER_BUSY_SHARE = 0.9
USABLE = ("clean", "driver_busy")
LEGACY_VERDICTS = USABLE + ("driver_limited", "unattributed_shortfall")
PRIMARY = "latency_p99_us"


def share_of(size, shards):
    """Whole tranches per shard keep the baseline's live headroom checks."""
    share = size // shards
    if share * shards != size or share % limits.TRANCHE:
        raise ValueError(f"cannot split {size} peers into {shards} shards of whole tranches")
    return share


def restrict(child, ceiling):
    """Lower only our own child's limit, so all shards together match the baseline."""
    import resource

    resource.prlimit(child.pid, resource.RLIMIT_NOFILE, (ceiling, ceiling))
    return ceiling


def populate(services, peers, sources, stage, save):
    from tests.test_http_service import put

    share = share_of(stage["size"], len(services))
    stage.update(status="running", connected=0, tranches=[])
    save()
    while len(peers) < stage["size"]:
        shard = len(peers) // share
        child, port = services[shard]
        # fill checks headroom for the combined target before each tranche.
        scale.fill(child, port, peers, sources, stage)
        stage["tranches"][-1]["shard"] = shard
        save()
    for shard in range(len(services)):
        for key in range(http.CLIENTS):
            peer = peers[shard * share + key]
            peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            http.exchange(peer, put(str(key), http.value(key)), http.oracle.answer(201, http.CREATED))


def verify(peers, window, field, offset):
    """Count complete replies per shard. One shard cannot stand in for another."""
    share = window["by_shard"][0]["size"]
    for row in window["by_shard"]:
        start = row["shard"] * share
        try:
            occupancy.verify(peers[start:start + share], row, field, offset)
        except (AssertionError, OSError) as exc:
            raise AssertionError(f"shard {row['shard']}: {exc}") from exc
        if row[field] != share:
            raise AssertionError(f"shard {row['shard']}: incomplete HTTP occupancy verification")
    window[field] = sum(row[field] for row in window["by_shard"])


def attribute(window, results):
    """Give every reader's replies to the process that holds its connection."""
    rows = window["by_shard"]
    for row in rows:
        group = [(reader, times) for reader, times in results if reader["peer"] // row["size"] == row["shard"]]
        if len(group) * len(rows) != window["readers"]:
            raise AssertionError(f"shard {row['shard']}: {len(group)} of {window['readers']} readers")
        samples = [elapsed for _, times in group for elapsed in times]
        seconds = [sum(counts) for counts in zip(*(reader["replies_per_second"] for reader, _ in group))]
        opportunities = len(group) * http.WINDOW_SECONDS * http.SECOND // readers.TICK_NS
        row.update(readers=len(group), verified_replies=len(samples), in_window_replies=sum(seconds),
                   skipped_ticks=opportunities - len(samples), late_replies=len(samples) - sum(seconds),
                   replies_per_second=seconds, latency_us=http.percentiles(samples))
        try:
            row["resources"] = readers.resource_changes(row, "server", row["size"])
        except AssertionError as exc:
            raise AssertionError(f"shard {row['shard']}: {exc}") from exc


def measure_window(services, peers, window, save):
    limits.recheck(window, len(peers))
    share = share_of(window["size"], len(services))
    rows = window["by_shard"] = [{"shard": shard, "size": share} for shard in range(len(services))]
    verify(peers, window, "verified_before", 0)
    save()
    for row, (child, _) in zip(rows, services):
        row["server_before"] = scale.snapshot(child.pid)
    window["driver_before"] = scale.snapshot(os.getpid())
    with costs.tasks(window, [child.pid for child, _ in services]):
        results = asyncio.run(readers.traffic(peers, window["readers"]))
    for row, (child, _) in zip(rows, services):
        row["server_after"] = scale.snapshot(child.pid)
    window["driver_after"] = scale.snapshot(os.getpid())
    for edge in ("server_before", "server_after"):
        window[edge] = {field: sum(row[edge][field] for row in rows)
                        for field in ("rss_bytes", "descriptors", "cpu_seconds")}
    readers.summarize(window, results)
    attribute(window, results)
    window["resources"] = {name: readers.resource_changes(window, name) for name in ("server", "driver")}
    save()
    verify(peers, window, "verified_after", 1)


def measure(services, peers, sources, stage, save):
    populate(services, peers, sources, stage, save)
    costs.admission(stage)
    readers.run_cohorts(stage, save, lambda window: measure_window(services, peers, window, save))
    share = share_of(stage["size"], len(services))
    for row, (child, _) in zip(stage["by_shard"], services):
        start = row["shard"] * share
        http.stop(child, peers[start:start + share], row)
        save()


def sweep(program, stage, save):
    shards = stage["shards"]
    share = share_of(stage["size"], shards)
    sources = [f"127.1.{i // 256}.{i % 256}" for i in range(1, stage["limits"]["sources"] + 1)]
    stage["available_cpus"] = len(os.sched_getaffinity(0))
    try:
        with tempfile.TemporaryDirectory() as root, capacity.descriptors(stage["size"], stage):
            folders = [Path(root) / str(shard) for shard in range(shards)]
            for folder in folders:
                folder.mkdir()
            with ExitStack() as stack:
                services = [stack.enter_context(http.listener_process(program, folder, share,
                                                                      peer_range="127.1.0.0/16"))
                            for folder in folders]
                # Same total as the baseline's size + 200 for its one process.
                ceiling = (stage["size"] + 200) // shards
                stage["by_shard"] = [{"shard": shard, "size": share, "port": port,
                                      "descriptor_limit": restrict(child, ceiling)}
                                     for shard, (child, port) in enumerate(services)]
                peers = []
                try:
                    measure(services, peers, sources, stage, save)
                finally:
                    for peer in peers:
                        peer.close()
            for row, folder in zip(stage["by_shard"], folders):
                http.reopen(program, folder, row)
                if row["idle_closed"] != share - 1 or row["reopened_items"] != http.CLIENTS + 1:
                    raise AssertionError(f"shard {row['shard']}: incomplete HTTP shutdown or restart")
    except Exception as exc:
        stage.update(status="unavailable" if isinstance(exc, capacity.Unavailable) else "failed", reason=str(exc))
        raise
    stage.update(status="passed", occupied=share * shards)
    save()


def compare(single, sharded):
    """Pair completed cohorts. Report measurements without a pass threshold."""
    pairs = []
    for before, after in zip(single["cohorts"], sharded["cohorts"], strict=True):
        if (before["readers"], before["windows"]) != (after["readers"], after["windows"]):
            raise AssertionError("cannot compare different reader loads")
        pair = {"readers": before["readers"], "windows": before["windows"]}
        for name, cohort in (("single", before), ("sharded", after)):
            available_ms = cohort["windows"] * http.WINDOW_SECONDS * 1000
            pair[name] = {"in_window_replies": cohort["in_window_replies"], "skipped_ticks": cohort["skipped_ticks"],
                          "median_window_p99_us": cohort["median_window_p99_us"],
                          "server_cpu_ms": cohort["server"]["cpu_ms"],
                          "server_rss_bytes": cohort["server"]["max_observed_rss_bytes"],
                          "driver_core_share": round(cohort["driver"]["cpu_ms"] / available_ms, 4)}
            for key in ("median_window_costs", "median_window_p95_us", "median_window_replies_per_second"):
                if key in cohort:
                    pair[name][key] = cohort[key]
            if "send_schedule" in cohort:
                pair[name]["send_schedule"] = cohort["send_schedule"]
        pairs.append(pair)
    return {"shards": sharded["shards"], "available_cpus": sharded["available_cpus"],
            "order": ["single", "sharded"], "cohorts": pairs}


def pair_stages(pairs, shards):
    """Single first in odd pairs, sharded first in even pairs."""
    stages = []
    for pair in range(1, pairs + 1):
        for side in SIDES if pair % 2 else SIDES[::-1]:
            stage = {"size": readers.SIZE, "status": "pending", "windows_per_cohort": 1,
                     "reader_counts": PAIR_READERS, "pair": pair, "side": side}
            if side == "sharded":
                stage["shards"] = shards
            stages.append(stage)
    return stages


def observe(stage):
    """The figures of one run, from its only window."""
    if stage["status"] != "passed":
        raise AssertionError(f"pair {stage['pair']}: {stage['side']} run did not pass")
    (window,), (cohort,) = stage["windows"], stage["cohorts"]
    if (window["readers"],) != PAIR_READERS:
        raise AssertionError("cannot compare different reader loads")
    window_ms = http.WINDOW_SECONDS * 1000
    opportunities = window["readers"] * http.WINDOW_SECONDS * http.SECOND // readers.TICK_NS
    latency = window["latency_us"]
    run = {"latency_p50_us": latency["p50"], "latency_p95_us": latency["p95"],
           "latency_p99_us": latency["p99"], "latency_max_us": latency["p100"],
           "in_window_replies": window["in_window_replies"], "late_replies": window["late_replies"],
           "skipped_ticks": window["skipped_ticks"],
           "skipped_share": round(window["skipped_ticks"] / opportunities, 6),
           "server_cpu_ms": cohort["server"]["cpu_ms"],
           "server_rss_bytes": cohort["server"]["max_observed_rss_bytes"],
           "driver_core_share": round(cohort["driver"]["cpu_ms"] / window_ms, 4),
           "driver_rss_bytes": cohort["driver"]["max_observed_rss_bytes"]}
    run.update(costs.metrics(window))
    if "replies_per_second" in window:
        run["replies_per_second"] = window["replies_per_second"]
    if "admission" in stage:
        run.update({f"admission_{key}": value for key, value in stage["admission"].items()})
    timing = window.get("send_schedule")
    if timing and timing["late_us"]:
        # Measured send lateness, apart from the latency figures above.
        run.update(send_late_p50_us=timing["late_us"]["p50"], send_late_p99_us=timing["late_us"]["p99"],
                   send_late_max_us=timing["late_us"]["p100"],
                   **{field: timing[field] for field in SCHEDULE_TICKS})
    if "paced" in window:
        paced = window["paced"]
        run.update(paced_p99_us=paced["latency_us"]["p99"],
                   paced_tail_send_delay_longer_share=round(paced["tail_send_delay_longer"] / paced["tail_replies"], 6))
    return run


SCHEDULE_VERDICTS = {
    "late_send_ticks": "late_sends",
    "unsent_final_ticks": "unsent_final_only",
    "exchange_ticks": "outstanding_exchange",
}
SCHEDULE_TICKS = tuple(SCHEDULE_VERDICTS)


def diagnose_driver(run):
    """Classify the driver of one run from the figures observe already reports."""
    tick_us = readers.TICK_NS // 1000
    busy = run["driver_core_share"] >= DRIVER_BUSY_SHARE
    skipped = run["skipped_ticks"] > 0
    if not skipped:
        state = "on_schedule"
    elif "exchange_ticks" in run:
        state = "unattributed_shortfall" if run["exchange_ticks"] else "late_sends"
    elif 2 * run["latency_max_us"] <= tick_us:
        # Legacy inference when the scheduled send times were not measured.
        state = "late_sends"
    else:
        state = "unattributed_shortfall"
    driver = {"state": state, "near_one_core": busy, "core_share": run["driver_core_share"],
              "skipped_share": run["skipped_share"]}
    if "send_late_p99_us" in run:
        driver["send_schedule"] = {"late_p99_us": run["send_late_p99_us"], "late_max_us": run["send_late_max_us"],
                                   **{field: run[field] for field in SCHEDULE_TICKS}}
    return driver


def pair_verdict(drivers):
    """Whether the driver lets the two runs of one pair be compared."""
    missed = [drivers[side] for side in SIDES if drivers[side]["state"] != "on_schedule"]
    if any("send_schedule" in run for run in missed):
        # A partial schedule cannot explain all skips across the pair.
        if not all("send_schedule" in run for run in missed):
            return "unattributed_shortfall"
        causes = {field for run in missed for field in SCHEDULE_TICKS if run["send_schedule"][field]}
        if len(causes) == 1:
            return SCHEDULE_VERDICTS[causes.pop()]
        return "mixed_shortfall"
    states = {drivers[side]["state"] for side in SIDES}
    if "late_sends" in states:
        return "driver_limited"
    if "unattributed_shortfall" in states:
        return "unattributed_shortfall"
    return "driver_busy" if any(drivers[side]["near_one_core"] for side in SIDES) else "clean"


def conclude(pairs, balanced):
    """Say why the pairs are inconclusive, or which way every usable pair points."""
    verdicts = [pair["driver"]["verdict"] for pair in pairs]
    usable = [pair for pair in pairs if pair["driver"]["verdict"] in USABLE]
    changes = [pair["difference"][PRIMARY] for pair in usable]
    lower, higher = sum(change < 0 for change in changes), sum(change > 0 for change in changes)
    # Keep the original four counters on reports without measured timing.
    counts = dict.fromkeys(LEGACY_VERDICTS, 0)
    for verdict in verdicts:
        counts[verdict] = counts.get(verdict, 0) + 1
    reasons = [f"{verdict}_pairs" for verdict, count in counts.items() if count and verdict not in USABLE]
    if not balanced:
        reasons.append("unbalanced_order")
    if usable and len(changes) not in (lower, higher):
        reasons.append("mixed_direction")
    direction = None if reasons else "sharded_lower" if lower else "sharded_higher"
    cautions = []
    if any(pair["driver"]["verdict"] == "driver_busy" for pair in usable):
        cautions.append("driver_near_one_core")
    # Keep the original send-to-reply comparison. Show when including the
    # delay before each send would reverse its direction within a pair.
    if any(pair["difference"].get("paced_p99_us", 0) * pair["difference"][PRIMARY] < 0 for pair in usable):
        cautions.append("paced_p99_reversal")
    return {"metric": PRIMARY, "status": "inconclusive" if reasons else "consistent_direction",
            "reasons": reasons, "direction": direction,
            "cautions": cautions,
            "pair_verdicts": counts,
            "usable_pairs": [pair["pair"] for pair in usable]}


def spread(values):
    return {"minimum": min(values), "median": median(values), "maximum": max(values)}


def aggregate(stages):
    """Summarize complete pairs. Percentiles stay per run and are never pooled."""
    pairs = []
    for first, second in zip(stages[::2], stages[1::2], strict=True):
        sides = {stage["side"]: observe(stage) for stage in (first, second)}
        if first["pair"] != second["pair"] or set(sides) != set(SIDES):
            raise AssertionError("incomplete single and sharded pair")
        drivers = {side: diagnose_driver(sides[side]) for side in SIDES}
        pairs.append({"pair": first["pair"], "order": [first["side"], second["side"]], **sides,
                      "difference": {name: round(sides["sharded"][name] - sides["single"][name], 6)
                                     for name in sides["single"] if name in sides["sharded"]},
                      "driver": {**drivers, "verdict": pair_verdict(drivers)}})
    metrics = {}
    # Send timing joins the metrics only when every pair measured it.
    for name in [name for name in pairs[0]["difference"] if all(name in pair["difference"] for pair in pairs)]:
        changes = [pair["difference"][name] for pair in pairs]
        metrics[name] = {side: spread([pair[side][name] for pair in pairs]) for side in SIDES}
        metrics[name].update(
            difference=spread(changes),
            pairs_lower=sum(change < 0 for change in changes), pairs_higher=sum(change > 0 for change in changes),
            # A gap between these two is evidence of an order effect or noise.
            median_difference_by_first={
                side: median(group) if (group := [pair["difference"][name] for pair in pairs
                                                  if pair["order"][0] == side]) else None
                for side in SIDES})
    firsts = [pair["order"][0] for pair in pairs]
    sharded = [stage for stage in stages if stage["side"] == "sharded"]
    if len({stage["shards"] for stage in sharded}) != 1:
        raise AssertionError("cannot combine different shard counts")
    balanced = firsts.count("single") == firsts.count("sharded")
    return {"shards": sharded[0]["shards"], "available_cpus": sharded[0]["available_cpus"],
            "readers": PAIR_READERS[0], "completed_pairs": len(pairs), "balanced_order": balanced,
            "difference": "sharded minus single", "conclusion": conclude(pairs, balanced),
            "pairs": pairs, "metrics": metrics}


def run_pairs(program, report, save):
    """Run one service set at a time. The caller's deadline covers every pair."""
    stages = report["stages"]
    for position, stage in enumerate(stages, 1):
        if stage["side"] == "sharded":
            sweep(program, stage, save)
        else:
            # Each baseline keeps its own shutdown and restart evidence.
            service = stage["service"] = {}
            try:
                occupancy.sweep(program, [stage], service, save, measure_stage=readers.measure)
            except Exception as exc:
                # Shutdown and restart can fail after measure marked the stage passed.
                stage.update(status="unavailable" if isinstance(exc, capacity.Unavailable) else "failed",
                             reason=str(exc))
                raise
        if position % 2 == 0:
            report["comparison"] = aggregate(stages[:position])
        save()
