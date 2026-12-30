"""Opt-in Linux HTTP occupancy sweep on one disposable loopback listener."""
import argparse
import os
from pathlib import Path
import socket
import sys
import tempfile

from tools.bench import server_capacity as capacity
from tools.bench import server_scale as scale
from tools.bench import server_scale_limits as limits
from tools.bench import server_service as http


SIZES = (25_000, 50_000, 100_000)
BATCH = 256


def verify(peers, stage, field, offset):
    """Bound in-flight requests and match the complete reply on each socket."""
    stage[field] = 0
    if len(peers) != stage["size"]:
        raise AssertionError(f"opened {len(peers)} of {stage['size']} HTTP peers")
    probes = [(http.GET % key, http.oracle.answer(200, http.value(key))) for key in range(http.CLIENTS)]
    for start in range(0, len(peers), BATCH):
        batch = peers[start:start + BATCH]
        for index, peer in enumerate(batch, start):
            peer.sendall(probes[(index + offset) % len(probes)][0])
        for index, peer in enumerate(batch, start):
            try:
                http.receive(peer, probes[(index + offset) % len(probes)][1])
            except (OSError, AssertionError) as exc:
                raise AssertionError(f"{field} HTTP peer {index}: {exc}") from exc
            stage[field] += 1


def populate(child, port, peers, sources, stage, save):
    from tests.test_http_service import put

    first = len(peers)
    stage.update(status="running", connected=first, tranches=[])
    save()
    while len(peers) < stage["size"]:
        # fill checks live headroom before each tranche, including the first.
        scale.fill(child, port, peers, sources, stage)
        save()
    if not first:
        for i, peer in enumerate(peers[:http.CLIENTS]):
            peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            http.exchange(peer, put(str(i), http.value(i)), http.oracle.answer(201, http.CREATED))


def measure(child, port, peers, sources, stage, save):
    populate(child, port, peers, sources, stage, save)
    verify(peers, stage, "verified_before", 0)
    save()
    http.sustained(peers[:http.CLIENTS], stage)
    rows = stage["clients"]
    if len(rows) != http.CLIENTS or {row["peer"] for row in rows} != set(range(http.CLIENTS)):
        raise AssertionError("incomplete HTTP reader set")
    for row in rows:
        counts = row["batches_per_second"]
        if len(counts) != http.WINDOW_SECONDS or min(counts) < 1:
            raise AssertionError(f"missing progress for HTTP peer {row['peer']}")
    save()
    verify(peers, stage, "verified_after", 1)
    stage["server"] = scale.snapshot(child.pid)
    if stage["server"]["descriptors"] < stage["size"]:
        raise AssertionError("server descriptor count below HTTP occupancy")
    stage.update(status="passed", occupied=len(peers))
    save()


def sweep(program, stages, report, save, *, measure_stage=measure):
    target = stages[-1]["size"]
    count = stages[-1]["limits"]["sources"]
    sources = [f"127.1.{i // 256}.{i % 256}" for i in range(1, count + 1)]
    report.update(target=target, sources=count)
    with tempfile.TemporaryDirectory() as folder, capacity.descriptors(target, report):
        with http.listener_process(program, folder, target, peer_range="127.1.0.0/16") as (child, port):
            peers = []
            try:
                for stage in stages:
                    try:
                        measure_stage(child, port, peers, sources, stage, save)
                    except Exception as exc:
                        stage.update(status="unavailable" if isinstance(exc, capacity.Unavailable) else "failed",
                                     reason=str(exc))
                        raise
                http.stop(child, peers, report)
            finally:
                for peer in peers:
                    peer.close()
        http.reopen(program, folder, report)
        if report["idle_closed"] != target - 1 or report["reopened_items"] != http.CLIENTS + 1:
            raise AssertionError("incomplete HTTP shutdown or restart")


def run(report, save):
    from tests.test_http_service import compile_service

    report["host"] = capacity.host_info()
    eligible = []
    for stage in report["stages"]:
        try:
            limits.preflight(stage["size"], stage)
        except capacity.Unavailable as exc:
            stage.update(status="unavailable", reason=str(exc))
            break
        stage["status"] = "ready"
        eligible.append(stage)
    save()
    if eligible:
        with tempfile.TemporaryDirectory() as build, capacity.timeout(600):
            sweep(compile_service(Path(build)), eligible, report, save)
    report["status"] = "passed" if len(eligible) == len(report["stages"]) else "unavailable"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if (sys.platform != "linux" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.environ.get("CRANK_SERVICE_RUNNER") != "github-hosted"
            or os.environ.get("CRANK_HTTP_OCCUPANCY") != "true"):
        parser.error("requires a manual HTTP occupancy run on GitHub-hosted Linux")
    report = {"schema": "crank.http-occupancy.v1", "status": "running",
              "stages": [{"size": size, "status": "pending"} for size in SIZES],
              "readers": http.CLIENTS, "window_seconds": http.WINDOW_SECONDS, "tick_ns": http.TICK_NS}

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
