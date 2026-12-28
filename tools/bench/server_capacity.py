"""Measure the native server fixture on disposable GitHub Actions loopback sockets."""
import argparse
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import platform
import signal
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

STAGE_SECONDS = 300
READ_SECONDS = 30


class Unavailable(Exception):
    """The host cannot supply enough resources to attempt the requested load."""


def command(*args):
    return subprocess.check_output(args, cwd=ROOT, timeout=15, text=True, env={**os.environ, "LC_ALL": "C"}).strip()


def host_info():
    if sys.platform not in ("linux", "darwin"):
        raise Unavailable("requires a native Linux or macOS runner")
    return {
        "sha": command("git", "rev-parse", "HEAD"),
        "os": platform.platform(),
        "architecture": platform.machine(),
        "cpu": (command("sysctl", "-n", "machdep.cpu.brand_string") if sys.platform == "darwin"
                else next((line.partition(":")[2].strip() for line in command("lscpu").splitlines()
                           if line.startswith("Model name:")), platform.machine())),
        "sdk": command("xcrun", "--show-sdk-version") if sys.platform == "darwin" else None,
        "clang": command("clang", "--version").splitlines()[0],
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
    }


@contextmanager
def descriptors(size, stage):
    """Raise the client's soft limit before spawning the server, which inherits it."""
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    needed = size + 200  # Same allowance as tests.test_server.crowd, per process.
    stage.update(soft=soft, hard=hard, effective_soft=soft)
    if hard != resource.RLIM_INFINITY and hard < needed:
        raise Unavailable(f"need {needed} descriptors per process, hard limit {hard}")
    change = soft != resource.RLIM_INFINITY and soft < needed
    if change:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (needed, hard))
        except (ValueError, OSError) as exc:
            raise Unavailable(f"cannot raise soft descriptor limit to {needed}: {exc}") from exc
    try:
        if change:
            stage["effective_soft"] = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        yield
    finally:
        if change:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@contextmanager
def timeout(seconds):
    def expired(*_):
        raise TimeoutError(f"stage exceeded {seconds} seconds")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.alarm(seconds)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


@contextmanager
def build():
    """Build the same unsanitized fixture once for all sizes."""
    from tests import test_server as server

    folder = tempfile.TemporaryDirectory(prefix="server-capacity-")
    with folder:
        server._folder = folder
        try:
            server.BUILDS["capacity"] = server.compiled("lines", "-O2")
            yield descriptor_counter(Path(folder.name))
        finally:
            server.BUILDS.pop("capacity", None)
            server._folder = None


def cpu_seconds(pid):
    if sys.platform == "linux":
        # The command in parentheses may itself contain spaces or parentheses.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    # Darwin ps reports cumulative user and system time as minutes:seconds.hundredths.
    elapsed = 0.0
    for part in command("ps", "-p", str(pid), "-o", "time=").split(":"):
        elapsed = elapsed * 60 + float(part)
    return elapsed


def client(port):
    try:
        return socket.create_connection(("127.0.0.1", port), timeout=READ_SECONDS)
    except OSError as exc:
        if exc.errno in (errno.EMFILE, errno.ENFILE, errno.EADDRNOTAVAIL, errno.EADDRINUSE, errno.ENOBUFS):
            raise Unavailable(f"client socket limit: {exc}") from exc
        raise


def echo_round(peers, tag):
    """Every connection must answer its own unique line while all remain open."""
    from tests.test_server import answer

    for index, peer in enumerate(peers):
        peer.sendall(f"{tag}-{index}\n".encode())
    for index, peer in enumerate(peers):
        if answer(peer) != f"{tag}-{index}".encode():
            raise AssertionError(f"wrong {tag} reply for peer {index}")


def descriptor_counter(folder):
    """Build and load the native Darwin probe once for all stages."""
    if sys.platform == "linux":
        return lambda child: len(os.listdir(f"/proc/{child.pid}/fd"))

    import ctypes

    probe = folder / "server-fds.dylib"
    command("clang", "-dynamiclib", "-Wall", "-Werror", str(ROOT / "tests/support/server-fds.c"), "-o", str(probe))
    count = ctypes.CDLL(str(probe), use_errno=True).server_fd_count
    count.argtypes = [ctypes.c_int]
    count.restype = ctypes.c_int

    def read(child):
        value = count(child.pid)
        if value < 0:
            error = ctypes.get_errno()
            raise OSError(error, f"PROC_PIDLISTFDS for pid {child.pid}: {os.strerror(error)}")
        return value

    return read


def churn(server, child, port, peers, stage, descriptor_count):
    """Turn over every slot once in three waves, keeping the others responsive."""
    size = len(peers)
    full = descriptor_count(child)
    if full < size:
        raise AssertionError(f"only {full} descriptors for {size} peers")
    stage.update(full_descriptors=full, replaced=0, churn=[])
    for offset in range(3):
        slots = range(offset, size, 3)
        wave = {"round": offset + 1, "target": len(slots)}
        stage["churn"].append(wave)
        for index in slots:
            server.reset(peers[index])
        retained = [peer for index, peer in enumerate(peers) if index not in slots]
        echo_round(retained, f"retained-{offset + 1}")
        wave["responsive"] = len(retained)

        def released(record=wave, expected=full - len(slots)):
            record["remaining_descriptors"] = descriptor_count(child)
            return record["remaining_descriptors"] == expected

        try:
            server.until(released)
        except AssertionError as exc:
            raise AssertionError(
                f"round {offset + 1} release: expected {full - len(slots)} descriptors, "
                f"observed {wave['remaining_descriptors']}"
            ) from exc
        # Exclude platform-specific descriptor probes from both intervals.
        wave["reconnected"] = 0
        start = time.monotonic_ns()
        for index in slots:
            # Store each immediately so exercise() can close it on partial failure.
            peers[index] = client(port)
            wave["reconnected"] += 1
        connected = time.monotonic_ns()
        if connected < start:
            raise AssertionError("clock regressed during reconnect")
        wave["reconnect_ms"] = round((connected - start) / 1e6, 3)
        echo_round(peers, f"refilled-{offset + 1}")
        answered = time.monotonic_ns()
        if answered < connected:
            raise AssertionError("clock regressed during refill probe")
        wave["occupied"] = size
        wave["full_descriptors"] = descriptor_count(child)
        if wave["full_descriptors"] != full:
            raise AssertionError(
                f"round {offset + 1} refill: expected {full} descriptors, observed {wave['full_descriptors']}"
            )
        wave["recovery_ms"] = round((answered - start) / 1e6, 3)
        stage["replaced"] += len(slots)


def drain_reply(peer, remaining):
    """Validate a big reply without buffering it in the load generator."""
    while remaining:
        block = peer.recv(min(remaining, 65536))
        if not block or block != b"b" * len(block):
            raise AssertionError(f"invalid or short reply, {remaining} bytes outstanding")
        remaining -= len(block)
    if peer.recv(1) != b"\n":
        raise AssertionError("missing reply terminator")


def fair(child, peers, stage):
    """Queue all requests before the next turn, beside one long writable reply."""
    from tests.test_server import answer, turns

    busy, *others = peers
    before = turns(busy)
    child.send_signal(signal.SIGSTOP)
    try:
        _, status = os.waitpid(child.pid, os.WUNTRACED)
        if not os.WIFSTOPPED(status):
            child.returncode = os.waitstatus_to_exitcode(status)
            raise AssertionError(f"server exited before fairness probe: {child.returncode}")
        # The fixture writes at most 64 KiB per turn. Require the last peer
        # to get a turn before this 256-write response can finish.
        busy.sendall(b"big 16777216\n")
        for peer in others:
            peer.sendall(b"turns\n")
    finally:
        child.send_signal(signal.SIGCONT)
    drain_reply(busy, 16777216)
    delays = [int(answer(peer)) - before for peer in others]
    stage["fairness_turns"] = max(delays)
    if min(delays) < 1 or max(delays) >= 256:
        raise AssertionError(f"unexpected progress in turns: {min(delays)}..{max(delays)}")


def orderly_stop(child, peers, stage):
    """Stop while a response exceeds the receive buffer, then verify every byte."""
    slow = peers[0]
    slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 128 * 1024)
    slow.sendall(b"big 9000000\n")
    if slow.recv(1) != b"b":
        raise AssertionError("pending reply did not start")
    start = time.monotonic()
    child.send_signal(signal.SIGTERM)
    for peer in peers[1:]:
        peer.close()
    drain_reply(slow, 8999999)
    slow.close()
    # wait4 yields this server's peak, excluding the compiler and prior stages.
    _, status, usage = os.wait4(child.pid, 0)
    child.returncode = os.waitstatus_to_exitcode(status)
    stage["stop_ms"] = round((time.monotonic() - start) * 1000, 3)
    stage["peak_rss_bytes"] = usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    if child.returncode or child.stdout.read():
        raise AssertionError(f"unclean server stop, status {child.returncode}")


def exercise(size, stage, descriptor_count):
    from tests import test_server as server

    with server.served("capacity", STAGE_SECONDS * 1000, 64, READ_SECONDS * 1000, places=size) as (child, port):
        peers = []
        try:
            for _ in range(size):
                peers.append(client(port))
                stage["connected"] = len(peers)
            echo_round(peers, "first")
            stage["occupied"] = len(peers)
            before = cpu_seconds(child.pid)
            start = time.monotonic()
            time.sleep(2)
            elapsed = time.monotonic() - start
            stage.update(idle_wall_ms=round(elapsed * 1000, 3),
                         idle_cpu_ms=round((cpu_seconds(child.pid) - before) * 1000, 3))
            echo_round(peers, "after-idle")
            churn(server, child, port, peers, stage, descriptor_count)
            fair(child, peers, stage)
            orderly_stop(child, peers, stage)
        finally:
            for peer in peers:
                peer.close()


def run_stage(size, descriptor_count):
    stage = {"size": size}
    start = time.monotonic()
    try:
        with timeout(STAGE_SECONDS), descriptors(size, stage):
            exercise(size, stage, descriptor_count)
    except Unavailable as exc:
        stage.update(status="unavailable", reason=str(exc))
    except Exception as exc:
        stage.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
    else:
        stage["status"] = "passed"
    stage["elapsed_ms"] = round((time.monotonic() - start) * 1000, 3)
    return stage


def publish(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 5000, 10000])
    args = parser.parse_args(argv)
    if os.environ.get("GITHUB_ACTIONS") != "true":
        parser.error("capacity measurements run only in GitHub Actions")
    if args.sizes != sorted(set(args.sizes)) or not 3 <= args.sizes[0] <= args.sizes[-1] <= 10000:
        parser.error("sizes must be strictly increasing and in 3..10000")

    report = {"schema": "crank.server-capacity.v1", "status": "running", "sizes": args.sizes, "stages": []}
    publish(args.output, report)
    try:
        report["host"] = host_info()
        publish(args.output, report)
        with build() as descriptor_count:
            for size in args.sizes:
                stage = run_stage(size, descriptor_count)
                report["stages"].append(stage)
                publish(args.output, report)
                print(json.dumps(stage, sort_keys=True), flush=True)
                if stage["status"] != "passed":
                    report["status"] = stage["status"]
                    break
            else:
                report["status"] = "passed"
    except Unavailable as exc:
        report.update(status="unavailable", reason=str(exc))
    except Exception as exc:
        report.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
    publish(args.output, report)
    if "reason" in report:
        print(report["reason"], file=sys.stderr)
    return int(report["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
