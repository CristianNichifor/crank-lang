"""Opt-in Linux Actions sweep on one disposable loopback-only Crank server."""
import argparse
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import signal
import socket
import sys
import tempfile
import time

from tools.bench import server_capacity as capacity
from tools.bench import server_scale_limits as limits


SIZES = (10_000, 50_000, 100_000, 250_000, 500_000, 1_000_000)
SECONDS = 1500
BATCH = 1024


def allowed():
    env = os.environ
    event = env.get("GITHUB_EVENT_NAME")
    return (sys.platform == "linux" and env.get("GITHUB_ACTIONS") == "true"
            and env.get("RUNNER_OS") == "Linux"
            and env.get("RUNNER_ENVIRONMENT", env.get("CRANK_SCALE_RUNNER")) == "github-hosted"
            and env.get("CRANK_SERVER_SCALE") == "1"
            and event == "workflow_dispatch")


@contextmanager
def build():
    from tests import test_server as server

    folder = tempfile.TemporaryDirectory(prefix="server-scale-")
    with folder:
        server._folder = folder
        try:
            server.BUILDS["scale"] = server.compiled("scale", "-O2")
            yield server
        finally:
            server.BUILDS.pop("scale", None)
            server._folder = None


def connect(port, source):
    peer = None
    try:
        peer = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        peer.settimeout(capacity.READ_SECONDS)
        peer.bind((source, 0))
        peer.connect(("127.0.0.1", port))
        return peer
    except OSError as exc:
        if peer is not None:
            peer.close()
        if exc.errno in (errno.EMFILE, errno.ENFILE, errno.EADDRNOTAVAIL, errno.EADDRINUSE,
                         errno.ENOBUFS, errno.ENOMEM):
            raise capacity.Unavailable(f"client socket limit: {exc}") from exc
        raise


def snapshot(pid):
    fields = {}
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        key, _, value = line.partition(":")
        if key in ("VmRSS", "VmHWM"):
            fields[key] = int(value.split()[0]) * 1024
    with os.scandir(f"/proc/{pid}/fd") as files:
        descriptors = sum(1 for _ in files)
    return {"rss_bytes": fields["VmRSS"], "peak_rss_bytes": fields["VmHWM"],
            "descriptors": descriptors, "cpu_seconds": capacity.cpu_seconds(pid)}


def measure(child, port, peers, sources, stage, save):
    size = stage["size"]
    started = time.monotonic()
    stage.update(status="running", connected=len(peers), replies=0)
    save()
    while len(peers) < size:
        limits.recheck(stage, len(peers))
        for index in range(len(peers), min(size, len(peers) + limits.TRANCHE)):
            peers.append(connect(port, sources[index % len(sources)]))
            stage["connected"] = len(peers)
        save()
    ready = time.monotonic()
    stage["connect_ms"] = round((ready - started) * 1000, 3)
    # Keep every descriptor open. Bound queued reply memory, including on the client.
    for offset in range(0, size, BATCH):
        batch = peers[offset:offset + BATCH]
        capacity.echo_round(batch, f"{size:x}-{offset // BATCH:x}")
        stage["replies"] += len(batch)
        if stage["replies"] % (32 * BATCH) == 0:
            save()
    stage["echo_ms"] = round((time.monotonic() - ready) * 1000, 3)
    stage["server"] = snapshot(child.pid)
    stage["driver"] = snapshot(os.getpid())
    expected = stage["expected_server_descriptors"]
    observed = stage["server"]["descriptors"]
    if observed != expected:
        raise AssertionError(f"expected {expected} server descriptors after full echo, observed {observed}")
    if stage["driver"]["descriptors"] < size:
        raise AssertionError(f"driver descriptor count below {size} after full echo")
    stage.update(status="passed", occupied=size)
    print(json.dumps(stage, sort_keys=True), flush=True)
    save()


def sweep(server, stages, report, save):
    target = stages[-1]["size"]
    count = stages[-1]["limits"]["sources"]
    if not 1 <= count <= 65534:
        raise capacity.Unavailable(f"unsupported loopback source count: {count}")
    sources = [f"127.1.{i // 256}.{i % 256}" for i in range(1, count + 1)]
    report.update(target=target, sources=count)
    with capacity.descriptors(target, report), server.served(
        "scale", SECONDS * 1000, 256, 30_000, places=target,
        local="127.0.0.1", ranges=("127.0.0.0/8",),
    ) as (child, port):
        report["server_pid"] = child.pid
        peers = []
        try:
            for stage in stages:
                stage["expected_server_descriptors"] = server.EMPTY + stage["size"]
                measure(child, port, peers, sources, stage, save)
            started = time.monotonic()
            child.send_signal(signal.SIGTERM)
            while peers:
                server.reset(peers.pop())
            output, _ = child.communicate(timeout=60)
            report["stop_ms"] = round((time.monotonic() - started) * 1000, 3)
            if child.returncode or output:
                raise AssertionError(f"unclean server stop, status {child.returncode}: {output[:200]!r}")
        finally:
            for peer in peers:
                peer.close()


def run(report, save):
    report["host"] = capacity.host_info()
    eligible = []
    blocked = False
    for stage in report["stages"]:
        stage["status"] = "checking"
        try:
            limits.preflight(stage["size"], stage)
        except capacity.Unavailable as exc:
            stage.update(status="unavailable", reason=str(exc))
            blocked = True
        else:
            stage["status"] = "ready"
            if not blocked:
                eligible.append(stage)
    save()
    if eligible:
        with build() as server, capacity.timeout(SECONDS):
            sweep(server, eligible, report, save)
    report["status"] = "passed" if len(eligible) == len(report["stages"]) else "unavailable"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sizes", type=int, nargs="+", default=list(SIZES))
    args = parser.parse_args(argv)
    if not allowed():
        parser.error("requires an opted-in GitHub-hosted Linux scale run")
    if args.sizes != sorted(set(args.sizes)) or not set(args.sizes).issubset(SIZES):
        parser.error(f"sizes must be a strictly increasing subset of {SIZES}")
    report = {"schema": "crank.server-scale.v1", "status": "running",
              "stages": [{"size": size, "status": "pending"} for size in args.sizes]}

    def save():
        capacity.publish(args.output, report)

    save()
    try:
        run(report, save)
    except Exception as exc:
        status = "unavailable" if isinstance(exc, capacity.Unavailable) else "failed"
        reason = f"{type(exc).__name__}: {exc}"
        report.update(status=status, reason=reason)
        for stage in report["stages"]:
            if stage["status"] in ("running", "checking"):
                stage.update(status=status, reason=reason)
    for stage in report["stages"]:
        if stage["status"] in ("ready", "pending"):
            stage.update(status="skipped", reason=report.get("reason", "smaller stage unavailable"))
    save()
    print(json.dumps({"status": report["status"], "reason": report.get("reason"),
                      "stages": [[s["size"], s["status"], s.get("reason")] for s in report["stages"]]}))
    return int(report["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
