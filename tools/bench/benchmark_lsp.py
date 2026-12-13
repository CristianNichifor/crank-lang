"""Diagnostic latency of python3 crank lsp after an edit.

Copies examples/compiler-workload to a private directory, opens main.crk and
alternates a type-breaking and a repairing full-text edit. Each sample is the
wall time from writing didChange to reading its publishDiagnostics for the
edited document, so it includes JSON-RPC framing and pipe transfer.

    python3 tools/bench/benchmark_lsp.py --samples 20 --output outputs/lsp-latency.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

ROOT = Path(__file__).resolve().parents[2]
WORKLOAD = ROOT / "examples" / "compiler-workload"
CLEAN = "fn evaluated(nodes: []Node) -> Error!u64 { return (try evaluate(nodes)) + 4 }"
BROKEN = "fn evaluated(nodes: []Node) -> Error!u64 { return (try evaluate(nodes)) + true }"


class Client:
    """Minimal scripted JSON-RPC client over the server's stdio."""
    def __init__(self, cwd=ROOT):
        self.process = subprocess.Popen([sys.executable, str(ROOT / "crank"), "lsp"], cwd=cwd,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.next_id = 0

    def write(self, message):
        data = json.dumps({"jsonrpc": "2.0", **message}).encode("utf-8")
        self.process.stdin.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
        self.process.stdin.flush()

    def read(self):
        length = None
        while True:
            line = self.process.stdout.readline()
            if not line:
                raise EOFError("server closed its output")
            if not line.strip():
                break
            name, _, value = line.decode("ascii").partition(":")
            if name.lower() == "content-length":
                length = int(value)
        return json.loads(self.process.stdout.read(length))

    def request(self, method, params):
        self.next_id += 1
        self.write({"id": self.next_id, "method": method, "params": params})
        while True:
            message = self.read()
            if message.get("id") == self.next_id:
                return message

    def notify(self, method, params):
        self.write({"method": method, "params": params})

    def diagnostics_for(self, uri):
        while True:
            message = self.read()
            if message.get("method") == "textDocument/publishDiagnostics" and message["params"]["uri"] == uri:
                return message["params"]["diagnostics"]

    def close(self):
        self.request("shutdown", None)
        self.notify("exit", None)
        return self.process.wait(timeout=30)


def copy_workload(directory):
    target = Path(directory) / "workload"
    shutil.copytree(WORKLOAD, target)
    return target


def measure(samples):
    from crank_lang.tooling.lsp_server import uri_from_path
    with tempfile.TemporaryDirectory() as directory:
        workload = copy_workload(directory)
        main = (workload / "main.crk").resolve()
        clean = main.read_text()
        broken = clean.replace(CLEAN, BROKEN)
        if broken == clean:
            raise ValueError("edit anchor missing from the workload")
        uri = uri_from_path(main)
        client = Client()
        client.request("initialize", {"processId": None, "rootUri": uri_from_path(workload), "capabilities": {}})
        client.notify("initialized", {})
        start = time.perf_counter()
        client.notify("textDocument/didOpen", {"textDocument": {"uri": uri, "languageId": "crank", "version": 1, "text": clean}})
        if client.diagnostics_for(uri):
            raise AssertionError("clean workload reported diagnostics")
        open_seconds = time.perf_counter() - start
        timings = []
        for version in range(2, samples + 2):
            text = broken if version % 2 == 0 else clean
            start = time.perf_counter()
            client.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": version},
                                                    "contentChanges": [{"text": text}]})
            found = client.diagnostics_for(uri)
            timings.append(time.perf_counter() - start)
            if bool(found) != (text is broken):
                raise AssertionError(f"edit {version}: unexpected diagnostics {found}")
        exit_code = client.close()
    milliseconds = [t * 1000 for t in timings]
    return {"format": "crank.lsp-latency.v1", "workload": "examples/compiler-workload/main.crk",
            "samples": samples, "open_ms": round(open_seconds * 1000, 3),
            "median_ms": round(statistics.median(milliseconds), 3),
            "min_ms": round(min(milliseconds), 3), "max_ms": round(max(milliseconds), 3),
            "edits_ms": [round(t, 3) for t in milliseconds], "server_exit": exit_code}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = measure(args.samples)
    text = json.dumps(report, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
