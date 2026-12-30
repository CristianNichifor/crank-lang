"""Opt-in paired HTTP fill trials on one GitHub-hosted Linux runner."""
import argparse
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile

from tools.bench import server_capacity as capacity
from tools.bench import server_http_costs as costs
from tools.bench import server_http_occupancy as occupancy
from tools.bench import server_scale as scale
from tools.bench import server_scale_limits as limits
from tools.bench import server_service as http
from tools.connected_stream import _listen


SIZES = (1024, 8192)
SOURCES = 32
PAIRS = 4
ARMS = ("scan", "indexed")


def build(folder):
    """Emit the real service once. Change only the runtime experiment switch."""
    from crank_lang.backends.c.backend import CBackend
    from tests.test_http_service import APPLICATION

    typed, _ = _listen.lowered(APPLICATION / "main.crk")
    source = folder / "service.c"
    source.write_text(CBackend(typed).generate()[0])
    for arm in ARMS:
        flags = ["-DUNI_SERVE_INDEXED_QUOTA"] if arm == "indexed" else []
        subprocess.run(["clang", "-std=c11", "-O2", *flags, source, "-lm", "-o", folder / arm], check=True)


def trial(program, row):
    size = row["size"]
    limits.preflight(size, row)
    sources = [f"127.1.0.{i + 1}" for i in range(SOURCES)]
    if row["each"] > row["limits"]["ports_per_source"]:
        raise capacity.Unavailable("not enough loopback ports per address")
    with capacity.descriptors(size, row), tempfile.TemporaryDirectory() as folder:
        peers = []
        with http.listener_process(program, folder, size, peer_range="127.1.0.0/16", each=row["each"]) as (child, port):
            try:
                # A completed connect can still be queued. Require a verified
                # GET on every socket before ending the combined interval.
                with costs.tasks(row, [child.pid]):
                    occupancy.populate(child, port, peers, sources, row, lambda: None)
                    occupancy.verify(peers, row, "verified", 0)
                if row["verified"] != size:
                    raise AssertionError("incomplete HTTP quota verification")
                costs.admission(row)
                row["server"] = scale.snapshot(child.pid)
                http.stop(child, peers, row)
            finally:
                for peer in peers:
                    peer.close()
        http.reopen(program, folder, row)
        if row["idle_closed"] != size - 1 or row["reopened_items"] != http.CLIENTS + 1:
            raise AssertionError("incomplete HTTP quota shutdown or restart")


def comparison(size, rows):
    """Report within-pair differences and preserve run order."""
    changes = []
    for before, after in zip(rows[::2], rows[1::2], strict=True):
        arms = {row["arm"]: row for row in (before, after)}
        if (set(arms) != set(ARMS) or before["pair"] != after["pair"]
                or any(row["status"] != "passed" or row["size"] != size for row in arms.values())):
            raise AssertionError("incomplete HTTP quota pair")
        scan, indexed = arms["scan"], arms["indexed"]
        change = {"pair": before["pair"], "first": before["arm"],
                  "fill_ms": round(indexed["admission"]["elapsed_ms"] - scan["admission"]["elapsed_ms"], 3),
                  "verified_ms": round(indexed["tasks"]["elapsed_ms"] - scan["tasks"]["elapsed_ms"], 3),
                  "rss_bytes": indexed["server"]["rss_bytes"] - scan["server"]["rss_bytes"]}
        left, right = scan["tasks"]["servers"][0], indexed["tasks"]["servers"][0]
        if left and right:
            change["verified_server_cpu_ms"] = round(right["cpu_ms"] - left["cpu_ms"], 3)
        changes.append(change)
    if len(changes) != PAIRS:
        raise AssertionError("missing HTTP quota pairs")
    fields = ("fill_ms", "verified_ms", "rss_bytes", "verified_server_cpu_ms")
    return {"size": size, "indexed_minus_scan": changes,
            "median_difference_by_first": {
                arm: {key: median(row[key] for row in changes if row["first"] == arm)
                      for key in fields if all(key in row for row in changes)}
                for arm in ARMS}}


def run(folder, report, save):
    for size in SIZES:
        start = len(report["runs"])
        for pair in range(1, PAIRS + 1):
            for arm in ARMS if pair % 2 else ARMS[::-1]:
                row = {"size": size, "each": size // SOURCES, "arm": arm, "pair": pair, "status": "pending",
                       "index_bytes": 16 * (size + (size + 1) // 2) if arm == "indexed" else 0}
                report["runs"].append(row)
                save()
                try:
                    trial(folder / arm, row)
                except Exception as exc:
                    row.update(status="unavailable" if isinstance(exc, capacity.Unavailable) else "failed",
                               reason=str(exc))
                    raise
                row["status"] = "passed"
                save()
        report.setdefault("comparisons", []).append(comparison(size, report["runs"][start:]))
        save()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if (sys.platform != "linux" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.environ.get("CRANK_SERVICE_RUNNER") != "github-hosted"
            or os.environ.get("CRANK_HTTP_QUOTA") != "true"):
        parser.error("requires a manual HTTP quota trial on GitHub-hosted Linux")
    report = {"schema": "crank.http-quota.v1", "status": "running", "sources": SOURCES,
              "pairs_per_size": PAIRS, "runs": []}
    try:
        report["host"] = capacity.host_info()
        with tempfile.TemporaryDirectory() as folder, capacity.timeout(300):
            build(Path(folder))
            run(Path(folder), report, lambda: capacity.publish(args.output, report))
        report["status"] = "passed"
    except Exception as exc:
        report.update(status="unavailable" if isinstance(exc, capacity.Unavailable) else "failed",
                      reason=f"{type(exc).__name__}: {exc}")
        print(report["reason"], file=sys.stderr)
    capacity.publish(args.output, report)
    return int(report["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
