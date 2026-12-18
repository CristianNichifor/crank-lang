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
from queue import Empty, Queue
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

ROOT = Path(__file__).resolve().parents[2]
WORKLOAD = ROOT / "examples" / "compiler-workload"
CLEAN = "fn evaluated(nodes: []Node) -> Error!u64 { return (try evaluate(nodes)) + 4 }"
BROKEN = "fn evaluated(nodes: []Node) -> Error!u64 { return (try evaluate(nodes)) + true }"


class Client:
    """Minimal scripted JSON-RPC client over the server's stdio."""
    def __init__(self, cwd=ROOT, timeout=30):
        self.process = subprocess.Popen([sys.executable, str(ROOT / "crank"), "lsp"], cwd=cwd,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.next_id = 0
        self.timeout = timeout
        self.messages = Queue()
        self.reader = threading.Thread(target=self._receive, daemon=True)
        self.reader.start()

    def write(self, message):
        data = json.dumps({"jsonrpc": "2.0", **message}).encode("utf-8")
        self.process.stdin.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
        self.process.stdin.flush()

    def _receive(self):
        # Pipe reads block on Windows as well as Unix. Keep them off the waiting
        # client's thread so a lost response fails with a bounded timeout.
        try:
            while True:
                self.messages.put(self._read_frame())
        except Exception as error:
            self.messages.put(error)

    def _read_frame(self):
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
        if length is None:
            raise ValueError("LSP response without Content-Length")
        data = self.process.stdout.read(length)
        if len(data) != length:
            raise EOFError("server closed its output mid-response")
        return json.loads(data)

    def _wait_for(self, matches, description):
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            try:
                message = self.messages.get(timeout=max(0, deadline - time.monotonic()))
            except Empty:
                break
            if isinstance(message, Exception):
                raise message
            if matches(message):
                return message
        raise TimeoutError(f"LSP server did not send {description} in {self.timeout} s")

    def request(self, method, params):
        self.next_id += 1
        self.write({"id": self.next_id, "method": method, "params": params})
        return self._wait_for(lambda message: message.get("id") == self.next_id,
                             f"a response to {method}")

    def notify(self, method, params):
        self.write({"method": method, "params": params})

    def diagnostics_for(self, uri):
        message = self._wait_for(lambda message: message.get("method") == "textDocument/publishDiagnostics"
                                and message["params"]["uri"] == uri, f"diagnostics for {uri}")
        return message["params"]["diagnostics"]

    def stop(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=30)
        self.reader.join(timeout=30)
        if self.reader.is_alive():
            raise TimeoutError("LSP reader did not stop after the server ended")
        self.process.stdin.close()
        self.process.stdout.close()

    def close(self):
        try:
            self.request("shutdown", None)
            self.notify("exit", None)
            return self.process.wait(timeout=self.timeout)
        finally:
            self.stop()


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
        try:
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
        finally:
            client.stop()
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
