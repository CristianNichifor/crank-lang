"""Loopback smoke comparison with fresh seed clones and mandatory conformance."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess as sp
import tempfile
import time
import uuid

HOST = "127.0.0.1"
KEY = "million-users-challenge"  # upstream public fixture key
TEMPLATES = {"feed": "feed_seed", "conduit": "conduit_dev"}
CASES = [(app, workers) for app in TEMPLATES for workers in (1, 4)]


@contextmanager
def database(app, admin_env):
    # Only create/drop our own unique clones. Never serve a seed directly.
    port = int(os.environ["PGPORT"])
    if (os.environ["PGHOST"] != HOST or os.environ["PGUSER"] != "postgres"
            or not 1024 <= port <= 65535 or port == 5432):
        raise SystemExit("Expected a disposable loopback cluster on a non-default port")
    name = "reactor_" + uuid.uuid4().hex
    admin = ["psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-h", HOST, "-p", str(port),
             "-U", "postgres", "-d", "postgres", "-c"]
    sp.run([*admin, f"CREATE DATABASE {name} TEMPLATE {TEMPLATES[app]}"],
           env=admin_env, check=True)
    try:
        yield f"postgres://{app}:{app}@{HOST}:{port}/{name}?sslmode=disable"
    finally:
        sp.run([*admin, f"DROP DATABASE {name}"], env=admin_env, check=True)


def ports():
    with socket.socket() as a, socket.socket() as b:
        a.bind((HOST, 0))
        b.bind((HOST, 0))
        return str(a.getsockname()[1]), str(b.getsockname()[1])


def ready(proc, port, app):
    for _ in range(100):
        if proc.poll() is not None:
            raise RuntimeError(f"server exited with {proc.returncode}")
        conn = http.client.HTTPConnection(HOST, port, timeout=1)
        try:
            conn.request("GET", "/health" if app == "feed" else "/api/tags")
            if conn.getresponse().status == 200:
                return
        except OSError:
            pass
        finally:
            conn.close()
        time.sleep(0.1)
    raise RuntimeError(f"server failed readiness on {port}")


@contextmanager
def serve(args, app, workers, log):
    port, extra = ports()
    with database(app, args.admin_env) as url, log.open("w") as stream:
        env = dict(os.environ, HOST=HOST, PORT=port, EXTRA_PORT=extra, WORKERS=str(workers),
                   JWT_SECRET=KEY, DATABASE_URL=url, REACTOR_APP=app)
        with sp.Popen([args.server], env=env, stdout=stream, stderr=sp.STDOUT) as proc:
            try:
                ready(proc, port, app)
                ready(proc, extra, app)
                yield f"http://{HOST}:{port}", f"{port},{extra}"
                if proc.poll() is not None:
                    raise RuntimeError("server exited during run")
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except sp.TimeoutExpired:
                    proc.kill()


def build(path, output, package):
    sp.run(["go", "build", "-o", output, package], cwd=path, check=True)


def check(args, tools, app, base, log):
    if app == "feed":
        command = ["bash", args.feed / "test/test.sh", base]
        expected = "passed=42 failed=0"
    else:
        command = [tools / "conformance", "-base", base, "-q"]
        expected = "197 steps, 197 passed, 0 failed"
    with log.open("w") as stream:
        result = sp.run(command, env=dict(os.environ, JWT_SECRET=KEY, NO_PROXY=HOST, no_proxy=HOST),
                        stdout=stream, stderr=sp.STDOUT, timeout=120)
    if result.returncode or expected not in log.read_text():
        raise RuntimeError(f"conformance failed, see {log}")


def measure(args, tools, app, base, pair, prefix):
    output = args.output / f"{prefix}.json"
    shared = ["-users", str(args.users), "-ramp", "2s", "-think-scale", "0.1"]
    if app == "feed":
        sp.run([tools / "mload", *shared, "-target", HOST, "-ports", pair, "-hold", f"{args.seconds}s",
                "-gzip", "-tokens", args.feed / "seed/tokens.json", "-out", output],
               check=True, timeout=args.seconds + 92)
        row = json.loads(output.read_text())
        stats = dict(count=row["reqs"], errors=row["fails"], rps=row["req_per_s"],
                     p95_ms=row["p95_ms"], p99_ms=row["p99_ms"], passed=row["pass"])
    else:
        raw = args.output / f"{prefix}-raw.json"
        sp.run([tools / "loadgen", "run", *shared, "-target", base, "-secret", KEY,
                "-measure", f"{args.seconds}s", "-tail", "2s", "-articles", "500000" if args.full_seed else "10000", "-out", raw],
               check=True, timeout=args.seconds + 92)
        merged = sp.run([tools / "loadgen", "merge", "-o", output, raw], timeout=30)
        if merged.returncode not in (0, 3):
            merged.check_returncode()
        row = json.loads(output.read_text())
        stats = {k: row["overall"][k] for k in ("count", "errors", "rps", "p95_ms", "p99_ms")}
        stats.update(passed=row["verdict"]["pass"] and merged.returncode == 0,
                     load_generator_limited=row["verdict"]["lg_limited"])
    if stats["count"] <= 0:
        raise RuntimeError("load generator recorded no requests")
    return stats


def idle_reuse(pair, count):
    """Keep both listeners busy without assigning a worker to each idle peer."""
    ports = [int(port) for port in pair.split(",")]

    def health(client):
        client.request("GET", "/health")
        response = client.getresponse()
        if response.status != 200 or json.loads(response.read()).get("db") != "ok":
            raise RuntimeError("health check failed")
        if client.sock is None:
            raise RuntimeError("server closed a keep-alive connection")
        return client.sock

    with ExitStack() as cleanup, ThreadPoolExecutor(24) as pool:
        clients = [http.client.HTTPConnection(HOST, ports[i % len(ports)], timeout=15)
                   for i in range(count)]
        for client in clients:
            cleanup.callback(client.close)
        original = list(pool.map(health, clients))
        time.sleep(45)
        for before, after in zip(original, pool.map(health, clients)):
            if before is not after:
                raise RuntimeError("idle connection was replaced")
    return {"reused": count, "idle_seconds": 45}


def compare(args, tools):
    build(args.conduit / "bench", tools / "conformance", "./cmd/conformance")
    for app, workers in CASES:
        prefix = f"check-{app}-{workers}"
        print(prefix, flush=True)
        with serve(args, app, workers, args.output / f"{prefix}-server.log") as (base, _):
            check(args, tools, app, base, args.output / f"{prefix}.log")
    if args.check_only:
        return
    if args.idle_connections:
        print("idle reuse", flush=True)
        with serve(args, "feed", 4, args.output / "idle-server.log") as (_, pair):
            reuse = idle_reuse(pair, args.idle_connections)
        (args.output / "idle.json").write_text(json.dumps(reuse) + "\n")
    build(args.feed / "bench/mload", tools / "mload", ".")
    build(args.conduit / "bench", tools / "loadgen", "./cmd/loadgen")
    results = {}
    for app, workers in CASES:
        prefix = f"{app}-{workers}"
        print(prefix, flush=True)
        with serve(args, app, workers, args.output / f"{prefix}-server.log") as (base, pair):
            results[prefix] = measure(args, tools, app, base, pair, prefix)
    summary = json.dumps(results, indent=2)
    print(summary)
    (args.output / "summary.json").write_text(summary + "\n")
    if not all(row["passed"] for row in results.values()):
        raise SystemExit("upstream load thresholds failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("server", "feed", "conduit", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--full-seed", action="store_true")
    parser.add_argument("--idle-connections", type=int, default=0)
    parser.add_argument("--users", type=int, default=64)
    parser.add_argument("--seconds", type=int, default=8)
    args = parser.parse_args()
    if args.idle_connections < 0 or (args.check_only and args.idle_connections):
        parser.error("--idle-connections needs a nonnegative count and a load run")
    if args.users < 1 or args.seconds < 1:
        parser.error("--users and --seconds must be positive")
    if args.full_seed:
        TEMPLATES["conduit"] = "conduit_seed"
    args.admin_env = os.environ.copy()
    os.environ.pop("PGPASSWORD", None)
    args.server = args.server.resolve(strict=True)
    args.output.mkdir()
    manifest = {"idle_connections": args.idle_connections, "users": args.users, "seconds": args.seconds, "seed_templates": TEMPLATES, "server_sha256": hashlib.sha256(args.server.read_bytes()).hexdigest()}
    for app in TEMPLATES:
        manifest[app] = sp.check_output(["git", "rev-parse", "HEAD"], cwd=getattr(args, app),
                                        text=True).strip()
    (args.output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    with tempfile.TemporaryDirectory() as tmp:
        compare(args, Path(tmp))


if __name__ == "__main__":
    main()
