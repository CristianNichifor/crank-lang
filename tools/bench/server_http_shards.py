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
- The baseline always runs first, with one window per cohort. Host noise and
  order effects are not separated from the effect of sharding.
- Fixed per-process memory and application budgets are repeated per shard.
  Summed RSS counts pages shared between processes more than once.
"""
import asyncio
from contextlib import ExitStack
import os
from pathlib import Path
import socket
import tempfile

from tools.bench import server_capacity as capacity
from tools.bench import server_http_occupancy as occupancy
from tools.bench import server_http_readers as readers
from tools.bench import server_scale as scale
from tools.bench import server_scale_limits as limits
from tools.bench import server_service as http


COUNTS = (2, 4)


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
        row.update(readers=len(group), verified_replies=len(samples), in_window_replies=sum(seconds),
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
        pairs.append(pair)
    return {"shards": sharded["shards"], "available_cpus": sharded["available_cpus"],
            "order": ["single", "sharded"], "cohorts": pairs}
