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
HOLD_SECONDS = 60
TURNOVER_SIZE = 1_000_000
TURNOVER_STRIDE = 100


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


def connect(port, source, timing):
    peer = None
    try:
        peer = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        peer.settimeout(capacity.READ_SECONDS)
        start = time.monotonic_ns()
        peer.bind((source, 0))
        bound = time.monotonic_ns()
        peer.connect(("127.0.0.1", port))
        connected = time.monotonic_ns()
        timing["bind_ns"] += bound - start
        timing["connect_ns"] += connected - bound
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


def kernel_memory():
    """Host counters include unrelated users. Only TCP inuse is namespace-local."""
    host = {}
    for line in limits.read("/proc/meminfo").splitlines():
        key, _, value = line.partition(":")
        if key in ("MemAvailable", "Slab", "SReclaimable", "SUnreclaim"):
            host[key] = int(value.split()[0]) * 1024
    tcp = next(line for line in limits.read("/proc/net/sockstat").splitlines() if line.startswith("TCP:"))
    fields = tcp.split()[1:]
    counters = dict(zip(fields[::2], fields[1::2]))
    host["tcp_mem"] = int(counters["mem"]) * os.sysconf("SC_PAGE_SIZE")
    return {"host_bytes": host, "netns_tcp_inuse": int(counters["inuse"])}


def fill(child, port, peers, sources, stage):
    first = len(peers)
    limits.recheck(stage, first)
    timing = {"bind_ns": 0, "connect_ns": 0}
    cpu = capacity.cpu_seconds(child.pid)
    driver = os.times()
    start = time.monotonic()
    for index in range(first, min(stage["size"], first + limits.TRANCHE)):
        peers.append(connect(port, sources[index % len(sources)], timing))
        stage["connected"] = len(peers)
    elapsed = time.monotonic() - start
    finished = os.times()
    stage["tranches"].append({
        "from": first, "to": len(peers), "elapsed_ms": round(elapsed * 1000, 3),
        "bind_ms": round(timing["bind_ns"] / 1e6, 3),
        "connect_ms": round(timing["connect_ns"] / 1e6, 3),
        "driver_user_ms": round((finished.user - driver.user) * 1000, 3),
        "driver_system_ms": round((finished.system - driver.system) * 1000, 3),
        "server_cpu_ms": round((capacity.cpu_seconds(child.pid) - cpu) * 1000, 3),
    })


def verify(child, peers, expected, result, separator, save):
    size = len(peers)
    started = time.monotonic()
    # Each sweep has its own separator. At most five hex digits for size,
    # three for batch, four decimal digits for peer, two separators and LF.
    for offset in range(0, size, BATCH):
        batch = peers[offset:offset + BATCH]
        capacity.echo_round(batch, f"{size:x}{separator}{offset // BATCH:x}")
        result["replies"] += len(batch)
        if result["replies"] % (32 * BATCH) == 0:
            save()
    result["echo_ms"] = round((time.monotonic() - started) * 1000, 3)
    result["after_echo"] = kernel_memory()
    result["server"] = snapshot(child.pid)
    result["driver"] = snapshot(os.getpid())
    observed = result["server"]["descriptors"]
    if observed != expected:
        raise AssertionError(f"expected {expected} server descriptors after full echo, observed {observed}")
    if result["driver"]["descriptors"] < size:
        raise AssertionError(f"driver descriptor count below {size} after full echo")


def turnover(server, child, port, peers, sources, stage, save):
    """Replace disjoint client positions, including the first and last, at maximum occupancy."""
    size = len(peers)
    expected = stage["expected_server_descriptors"]
    stage.update(churn=[], replaced=0)
    stride = TURNOVER_STRIDE
    for number, first in enumerate((0, stride // 2, stride - 1), 1):
        slots = range(first, size, stride)
        wave = {"round": number, "first": first, "stride": stride, "target": len(slots),
                "released": 0, "reconnected": 0, "replies": 0}
        stage["churn"].append(wave)
        save()
        start = time.monotonic()
        for index in slots:
            server.reset(peers[index])
            wave["released"] += 1
        # Probe neighbors while the table is short, without copying the whole peer list.
        retained = [peers[(index + 1) % size] for index in slots[:BATCH]]
        capacity.echo_round(retained, f"live{number}")
        wave["responsive"] = len(retained)

        def released():
            wave["remaining_descriptors"] = snapshot(child.pid)["descriptors"]
            return wave["remaining_descriptors"] == expected - len(slots)

        try:
            server.until(released)
        except AssertionError as exc:
            raise AssertionError(f"round {number} release: expected {expected - len(slots)} descriptors, "
                                 f"observed {wave['remaining_descriptors']}") from exc
        wave["release_check_ms"] = round((time.monotonic() - start) * 1000, 3)
        limits.recheck(stage, size - len(slots))
        timing = {"bind_ns": 0, "connect_ns": 0}
        start = time.monotonic()
        for index in slots:
            # Keep the original source distribution. A partial failure leaves
            # every live socket reachable by the sweep's cleanup.
            peers[index] = connect(port, sources[index % len(sources)], timing)
            wave["reconnected"] += 1
        wave.update(reconnect_ms=round((time.monotonic() - start) * 1000, 3),
                    bind_ms=round(timing["bind_ns"] / 1e6, 3), connect_ms=round(timing["connect_ns"] / 1e6, 3))
        save()
        verify(child, peers, expected, wave, "xyz"[number - 1], save)
        wave["occupied"] = size
        stage["replaced"] += len(slots)
        save()


def measure(server, child, port, peers, sources, stage, save, final):
    size = stage["size"]
    started = time.monotonic()
    stage.update(status="running", connected=len(peers), replies=0, tranches=[])
    save()
    while len(peers) < size:
        fill(child, port, peers, sources, stage)
        save()
    stage["connect_ms"] = round((time.monotonic() - started) * 1000, 3)
    stage["after_connect"] = kernel_memory()
    expected = stage["expected_server_descriptors"]
    verify(child, peers, expected, stage, "-", save)
    if final:
        hold = stage["hold"] = {"seconds": HOLD_SECONDS, "replies": 0}
        save()
        cpu = capacity.cpu_seconds(child.pid)
        start = time.monotonic()
        time.sleep(HOLD_SECONDS)
        elapsed = time.monotonic() - start
        hold["elapsed_ms"] = round(elapsed * 1000, 3)
        hold["idle_cpu_ms"] = round((capacity.cpu_seconds(child.pid) - cpu) * 1000, 3)
        if elapsed < HOLD_SECONDS:
            raise AssertionError("short occupancy hold")
        hold["before_echo"] = kernel_memory()
        verify(child, peers, expected, hold, ":", save)
        if size == TURNOVER_SIZE:
            turnover(server, child, port, peers, sources, stage, save)
    stage.update(status="passed", occupied=size)
    print(json.dumps(stage, sort_keys=True), flush=True)
    save()


def sweep(server, stages, report, save):
    target = stages[-1]["size"]
    count = stages[-1]["limits"]["sources"]
    if not 1 <= count <= 65534:
        raise capacity.Unavailable(f"unsupported loopback source count: {count}")
    sources = [f"127.1.{i // 256}.{i % 256}" for i in range(1, count + 1)]
    report.update(target=target, sources=count, before_start=kernel_memory())
    with capacity.descriptors(target, report), server.served(
        "scale", SECONDS * 1000, 256, 30_000, places=target,
        local="127.0.0.1", ranges=("127.0.0.0/8",),
    ) as (child, port):
        report["server_pid"] = child.pid
        peers = []
        try:
            for stage in stages:
                stage["expected_server_descriptors"] = server.EMPTY + stage["size"]
                measure(server, child, port, peers, sources, stage, save, final=stage["size"] == target)
            started = time.monotonic()
            child.send_signal(signal.SIGTERM)
            while peers:
                server.reset(peers.pop())
            output, _ = child.communicate(timeout=60)
            report["stop_ms"] = round((time.monotonic() - started) * 1000, 3)
            report["after_stop"] = kernel_memory()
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
