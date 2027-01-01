"""Diagnostic latency of python3 crank lsp after an edit.

Copies examples/compiler-workload to a private directory, opens main.crk and
alternates a type-breaking and a repairing full-text edit. Each sample is the
wall time from writing didChange to reading its publishDiagnostics for the
edited document, so it includes JSON-RPC framing and pipe transfer.

    python3 tools/bench/benchmark_lsp.py --samples 20 --output outputs/lsp-latency.json

Opt in to replay three application projects. Each sample is a round with a
valid edit, an invalid edit and a repair in an imported module.

    python3 tools/bench/benchmark_lsp.py --projects --samples 3 --output outputs/lsp-projects.json

The project report groups diagnostic latency by edit kind and records the
samples, median and nearest-rank p95 for each, with the first sample and
statistics for later samples reported separately. Each open runs from didOpen
through diagnostics for that document, first the entry, then its import.
open_ms covers both intervals. Navigation is timed separately.
A second server per project gets one valid edit before any navigation.
It reuses the same fresh answers and reports timings under before_navigation.
With --semantic-edit fresh servers get the same literal change before
navigation, once with definition first and once per round with references first.
Answers must match fresh analysis of the changed source
and preserve the original definition and reference spans. All edit-first
sessions record each JSON-RPC round trip and their combined duration.
Either first query can warm the other. References-first repetitions start
new processes, so the first query never reuses a previous round's index.
Time the next edit and navigation pair after undo as well to expose work
deferred until the following request.
Definition, references and all diagnostics must match fresh analysis at every
step, including after closing an invalid buffer. The navigation requests and
oracle checks are outside the diagnostic interval. A parity failure exits nonzero.
"""
from __future__ import annotations

import argparse
import io
import json
from math import ceil, isclose, isfinite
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


# These project-root imports are editable. Named collection modules are pinned
# by the applications' lockfiles, which the copies retain.
PROJECTS = {
    "formatter": ("options.crk", "options.parse("),
    "build_tool": ("messages.crk", "messages.add("),
    "kv": ("commands.crk", "commands.from_line("),
}
# Equal widths keep locations stable. These literals affect a command-line
# switch, a diagnostic and a batch command respectively.
SEMANTIC_EDITS = {
    "formatter": ('"--skip-invalid"', '"--skip-refused"'),
    "build_tool": ('"a control character"', '"a control codepoint"'),
    "kv": ('"delete "', '"remove "'),
}
NAVIGATION = ("textDocument/definition", "textDocument/references")


def remember_diagnostics(message, published):
    if message.get("method") == "textDocument/publishDiagnostics":
        params = message["params"]
        published[params["uri"]] = params["diagnostics"]


class Client:
    """Minimal scripted JSON-RPC client over the server's stdio."""
    def __init__(self, cwd=ROOT, timeout=30, *, command=None):
        self.process = subprocess.Popen(command or [sys.executable, str(ROOT / "crank"), "lsp"], cwd=cwd,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.next_id = 0
        self.timeout = timeout
        self.messages = Queue()
        self.published = {}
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
            remember_diagnostics(message, self.published)
            if matches(message):
                return message
            if message.get("method") == "crank/syntaxDiagnostics":
                raise AssertionError("unexpected syntax diagnostics outside negotiated opening")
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


def open_document(uri, text):
    return {"textDocument": {"uri": uri, "languageId": "crank", "version": 1, "text": text}}


def active_diagnostics(published):
    return {uri: items for uri, items in published.items() if items}


def fresh_answers(initialize, documents, navigation):
    from crank_lang.tooling.lsp_server import Server, read_message

    output = io.BytesIO()
    server = Server(output, stores=0)
    server.handle({"method": "initialize", "params": initialize})
    for document in documents:
        server.handle({"method": "textDocument/didOpen", "params": document})
    answers = {method: server.handle({"method": method, "params": navigation})
               for method in NAVIGATION}
    output.seek(0)
    published = {}
    for message in iter(lambda: read_message(output), None):
        remember_diagnostics(message, published)
    return active_diagnostics(published), answers


def require_parity(client, navigation, expected, label, *, requests_ms=None, references_first=False):
    diagnostics, answers = expected
    navigation_seconds = 0.0
    for method in (NAVIGATION[::-1] if references_first else NAVIGATION):
        start = time.perf_counter()
        response = client.request(method, navigation)
        elapsed = time.perf_counter() - start
        navigation_seconds += elapsed
        if requests_ms is not None:
            requests_ms[method] = round(elapsed * 1000, 3)
        if "error" in response:
            raise AssertionError(f"{label}: {method} failed: {response['error']}")
        if response["result"] != answers[method]:
            raise AssertionError(f"{label}: {method} differs from fresh analysis: "
                                 f"{response['result']!r} != {answers[method]!r}")
    # The replies arrive after every diagnostic notification for the edit,
    # including diagnostics in files other than the one the client changed.
    found = active_diagnostics(client.published)
    if found != diagnostics:
        raise AssertionError(f"{label}: diagnostics differ from fresh analysis: {found!r} != {diagnostics!r}")
    return navigation_seconds


def distribution(timings):
    milliseconds = sorted(seconds * 1000 for seconds in timings)
    count = len(milliseconds)
    return {"samples": count,
            "median_ms": round(statistics.median(milliseconds), 3) if count else None,
            "p95_ms": round(milliseconds[ceil(0.95 * count) - 1], 3) if count else None}


def timing_summary(timings, *, series="edits_ms"):
    samples = [round(seconds * 1000, 3) for seconds in timings]
    return {**distribution(timings), series: samples, "first_ms": samples[0],
            "later": distribution(timings[1:])}


def _open_clean(client, params, syntax):
    doc = params["textDocument"]
    uri = doc["uri"]
    client.notify("textDocument/didOpen", params)
    if syntax:
        # Never skip a full publication while waiting for the earlier preview.
        first = client._wait_for(
            lambda m: m.get("method") == "crank/syntaxDiagnostics"
            or (m.get("method") == "textDocument/publishDiagnostics" and m["params"]["uri"] == uri),
            f"syntax diagnostics for {uri}")
        preview = time.perf_counter()
        data = first["params"]
        if (first["method"] != "crank/syntaxDiagnostics" or data["uri"] != uri
                or data["version"] != doc["version"] or data["diagnostics"] != []):
            raise AssertionError(f"unexpected syntax diagnostics for {uri}: {first!r}")
    diagnostics = client.diagnostics_for(uri)
    end = time.perf_counter()
    if diagnostics != []:
        raise AssertionError(f"unexpected open diagnostics for {uri}: {diagnostics!r}")
    return preview if syntax else end, end


def time_project_open(client, entry, imported, *, syntax=None):
    """Split one continuous interval at the first full entry diagnostics."""
    start = time.perf_counter()
    first, split = _open_clean(client, entry, syntax)
    second, end = _open_clean(client, imported, syntax)
    timings = {"open_entry_ms": round((split - start) * 1000, 3),
               "open_import_ms": round((end - split) * 1000, 3),
               "open_ms": round((end - start) * 1000, 3)}
    if syntax is not None:
        timings.update(syntax_preview=syntax, first_entry_ms=round((first - start) * 1000, 3),
                       first_import_ms=round((second - split) * 1000, 3))
    return timings


def start_project(client, initialize, entry, imported, *, preview=None):
    if preview:
        initialize = {**initialize, "capabilities": {**initialize["capabilities"],
                      "experimental": {"crankSyntaxDiagnostics": True}}}
    initialized = client.request("initialize", initialize)
    if "error" in initialized:
        raise AssertionError(initialized["error"])
    syntax = None
    if preview is not None:
        capabilities = initialized["result"]["capabilities"]
        syntax = (capabilities.get("experimental") or {}).get("crankSyntaxDiagnostics") is True
        if not preview and syntax:
            raise AssertionError("ordinary client was opted into syntax diagnostics")
    client.notify("initialized", {})
    return time_project_open(client, entry, imported, syntax=syntax)


def _reopen_import(client, imported, navigation, expected, syntax):
    doc = {**imported["textDocument"], "version": 4}
    uri = doc["uri"]
    client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
    # Drain close publications before timing the next open of this same URI.
    require_parity(client, navigation, expected, f"{uri} close", references_first=True)
    params = {"textDocument": doc}
    start = time.perf_counter()
    first, end = _open_clean(client, params, syntax)
    queries = require_parity(client, navigation, expected, f"{uri} reopen", references_first=True)
    return {"first_reopen_ms": round((first - start) * 1000, 3),
            "reopen_ms": round((end - start) * 1000, 3),
            "reopen_navigation_ms": round(queries * 1000, 3)}


def time_change(client, uri, version, text):
    start = time.perf_counter()
    client.notify("textDocument/didChange", {
        "textDocument": {"uri": uri, "version": version},
        "contentChanges": [{"text": text}],
    })
    client.diagnostics_for(uri)
    return time.perf_counter() - start


def edit_before_navigation(initialize, entry, imported, moved, navigation, expected, timeout, *,
                           client_factory=None, references_first=False, undo=False, opening_detail=False,
                           request_preview=True):
    """Use a fresh server once, with no request to warm the importer after opening."""
    client = (client_factory or Client)(timeout=timeout)
    try:
        opened = start_project(client, initialize, entry, imported, preview=request_preview if opening_detail else None)
        uri = imported["textDocument"]["uri"]
        edit = time_change(client, uri, 2, moved)
        requests_ms = {}
        queries = require_parity(client, navigation, expected, f"{uri} edit before navigation",
                                 requests_ms=requests_ms, references_first=references_first)
        following = {}
        if undo:
            # The semantic_edit oracle already checked the original answers
            # against the edited ones. Keep both pairs on the same server.
            restored = time_change(client, uri, 3, imported["textDocument"]["text"])
            again = require_parity(client, navigation, expected, f"{uri} undo",
                                   references_first=references_first)
            following = {"undo_edit_ms": round(restored * 1000, 3),
                         "undo_navigation_ms": round(again * 1000, 3)}
        if opening_detail:
            following.update(_reopen_import(client, imported, navigation, expected, opened["syntax_preview"]))
        exit_code = client.close()
    finally:
        client.stop()
    if exit_code:
        raise AssertionError(f"{uri}: language server exited with {exit_code}")
    return {**opened, **following, "samples": 1, "navigation_order": list(requests_ms),
            "edit_ms": round(edit * 1000, 3),
            "definition_ms": requests_ms["textDocument/definition"],
            "references_ms": requests_ms["textDocument/references"],
            "navigation_ms": round(queries * 1000, 3),
            "parity": "passed", "server_exit": exit_code}


def semantic_source(name, text):
    old, new = SEMANTIC_EDITS[name]
    if text.count(old) != 1:
        raise ValueError(f"{name}: expected one semantic edit anchor {old}")
    return text.replace(old, new)


def semantic_edit(name, initialize, entry, imported, navigation, original_answers, timeout, *, rounds=1):
    document = imported["textDocument"]
    changed = semantic_source(name, document["text"])
    # Check the edited text independently of both the measured server and
    # the original answers. The literal must leave navigation unchanged.
    expected = fresh_answers(initialize, (entry, open_document(document["uri"], changed)), navigation)
    if expected[0] or expected != original_answers:
        raise AssertionError(f"{name}: semantic edit changed diagnostics or navigation")
    args = initialize, entry, imported, changed, navigation, expected, timeout
    result = {"semantic_before_navigation": edit_before_navigation(*args),
              "semantic_references_first": edit_before_navigation(*args, references_first=True, undo=True)}
    if rounds > 1:
        result["references_first_repeats"] = [
            edit_before_navigation(*args, references_first=True, undo=True) for _ in range(rounds - 1)]
    return result


def project_inputs(workload, edited_name, anchor):
    from crank_lang.tooling.lsp_server import LineIndex, uri_from_path

    entry, edited = workload / "main.crk", workload / edited_name
    entry_text, original = entry.read_text(), edited.read_text()
    entry_uri, edited_uri = map(uri_from_path, (entry, edited))
    entry_document = open_document(entry_uri, entry_text)
    navigation = {"textDocument": {"uri": entry_uri},
                  "position": LineIndex(entry_text).position(
                      entry_text.index(anchor) + anchor.rindex(".") + 1, "utf-16"),
                  "context": {"includeDeclaration": True}}
    initialize = {"processId": None, "rootUri": uri_from_path(workload),
                  "capabilities": {"textDocument": {"publishDiagnostics": {"relatedInformation": True}}}}
    return initialize, entry_document, open_document(edited_uri, original), navigation


def replay_project(workload, edited_name, anchor, samples, timeout, *, profile_cold=False, semantic=False):
    initialize, entry_document, imported, navigation = project_inputs(workload, edited_name, anchor)
    entry_uri = entry_document["textDocument"]["uri"]
    edited_uri, original = imported["textDocument"]["uri"], imported["textDocument"]["text"]
    moved = "// Move the declaration in the editor.\n\n" + original
    edits = {"valid": moved, "invalid": moved + "\nfn unfinished(\n", "repair": original}

    # Every round applies the same texts. Compute each whole-analysis answer
    # once, away from the timed client's process.
    expected = {kind: fresh_answers(initialize, (entry_document, open_document(edited_uri, text)), navigation)
                for kind, text in edits.items()}
    closed = fresh_answers(initialize, (entry_document,), navigation)
    for kind, (diagnostics, answers) in {**expected, "close": closed}.items():
        if kind == "invalid":
            if edited_uri not in diagnostics or any(answers.values()):
                raise AssertionError(f"{workload.name}: invalid edit must break the imported module and navigation")
        else:
            definition = answers["textDocument/definition"]
            references = answers["textDocument/references"] or []
            if (diagnostics or not definition or definition[0]["uri"] != edited_uri
                    or definition[0] not in references
                    or not any(site["uri"] == entry_uri for site in references)):
                raise AssertionError(f"{workload.name}: {kind} must resolve to {edited_name} and its uses "
                                     "without diagnostics")
    if expected["valid"][1]["textDocument/definition"] == expected["repair"][1]["textDocument/definition"]:
        raise AssertionError(f"{workload.name}: valid edit must move the definition")

    timings = {kind: [] for kind in edits}
    navigation_timings = {kind: [] for kind in edits}
    client = Client(timeout=timeout)
    try:
        opened = start_project(client, initialize, entry_document, imported)
        open_navigation_seconds = require_parity(client, navigation, expected["repair"], f"{workload.name} open")
        version = 1
        for sample in range(1, samples + 1):
            for kind, text in edits.items():
                version += 1
                timings[kind].append(time_change(client, edited_uri, version, text))
                navigation_timings[kind].append(
                    require_parity(client, navigation, expected[kind], f"{workload.name} round {sample} {kind}"))
        # Close with an invalid unsaved buffer so the final check exercises
        # reverting to disk as well as an explicit repair.
        client.notify("textDocument/didChange", {
            "textDocument": {"uri": edited_uri, "version": version + 1},
            "contentChanges": [{"text": edits["invalid"]}],
        })
        client.diagnostics_for(edited_uri)
        require_parity(client, navigation, expected["invalid"], f"{workload.name} before close")
        client.notify("textDocument/didClose", {"textDocument": {"uri": edited_uri}})
        require_parity(client, navigation, closed, f"{workload.name} close")
        exit_code = client.close()
    finally:
        client.stop()
    if exit_code:
        raise AssertionError(f"{workload.name}: language server exited with {exit_code}")
    cold = edit_before_navigation(initialize, entry_document, imported, moved, navigation, expected["valid"], timeout)
    extra = {}
    if semantic:
        extra.update(semantic_edit(
            workload.name, initialize, entry_document, imported, navigation, expected["repair"], timeout, rounds=samples))
    if profile_cold:
        from tools.bench.profile_lsp_cold import profile
        # Profile the literal when requested, keeping both traces out of timing samples.
        # semantic_edit already checked its fresh answers against the original.
        text = semantic_source(workload.name, original) if semantic else moved
        answers = expected["repair" if semantic else "valid"]
        extra["cold_profile"] = profile(workload, initialize, entry_document, imported, text,
                                        navigation, answers)
        extra["cold_profile"]["edit_kind"] = "literal" if semantic else "comment"
        if semantic:
            from tools.bench.profile_lsp_cold import profile_stdio
            extra["cold_profile"]["stdio"] = profile_stdio(
                workload, initialize, entry_document, imported, text, navigation, answers, timeout)
            # One extra formatter replay. No definition can warm this references query.
            extra["cold_profile"]["stdio_references_first"] = profile_stdio(
                workload, initialize, entry_document, imported, text, navigation, answers, timeout,
                references_first=True)
    return {"edited_file": edited_name, "parity": "passed", "before_navigation": cold, **extra,
            **opened, "open_navigation_ms": round(open_navigation_seconds * 1000, 3),
            **{kind: timing_summary(values) for kind, values in timings.items()},
            "navigation": {kind: timing_summary(values, series="requests_ms")
                           for kind, values in navigation_timings.items()},
            "server_exit": exit_code}


def measure_projects(samples, timeout, *, profile_formatter=False, semantic=False):
    with tempfile.TemporaryDirectory() as directory:
        projects = {}
        for name, (edited, anchor) in PROJECTS.items():
            workload = Path(directory).resolve() / name
            shutil.copytree(ROOT / "applications" / name, workload)
            projects[name] = replay_project(workload, edited, anchor, samples, timeout,
                                            profile_cold=profile_formatter and name == "formatter",
                                            semantic=semantic)
    return {"format": "crank.lsp-project-replay.v1", "rounds_per_project": samples, "projects": projects}


def compare_projects(base, candidate):
    """Match diagnostic and navigation samples by round before taking medians."""
    rounds = base["rounds_per_project"]
    if (rounds < 2 or candidate["rounds_per_project"] != rounds
            or base["projects"].keys() != candidate["projects"].keys()):
        raise ValueError("editor comparisons need matching projects and at least two matching rounds")
    for name, old in base["projects"].items():
        new = candidate["projects"][name]
        if old["edited_file"] != new["edited_file"]:
            raise ValueError(f"{name}: mismatched edit targets")
        for kind in ("valid", "invalid", "repair"):
            results = []
            for project in (old, new):
                edits = project[kind]["edits_ms"]
                queries = project["navigation"][kind]["requests_ms"]
                if (project["parity"] != "passed" or project["server_exit"] != 0
                        or len(edits) != rounds or len(queries) != rounds):
                    raise ValueError(f"{name}: incomplete {kind} replay")
                combined = [edit + query for edit, query in zip(edits, queries)]
                results.append((edits[0], combined[0], statistics.median(combined[1:])))
            yield name, kind, *results


def compare_startup(base, candidate):
    """Count work moved between the open and first edit in either direction."""
    for name, kind, before, after in compare_projects(base, candidate):
        if kind != "valid":
            continue
        totals = []
        for replay, (_, first, _) in ((base, before), (candidate, after)):
            project = replay["projects"][name]
            opened = project["open_ms"] + project["open_navigation_ms"]
            totals.append((opened, first, opened + first))
        yield name, *totals


def _cold_timings(name, cold, label, *, split=False, order=NAVIGATION):
    if cold["parity"] != "passed" or cold["server_exit"] != 0:
        raise ValueError(f"{name}: incomplete {label} before navigation")
    opened, edit, queries = cold["open_ms"], cold["edit_ms"], cold["navigation_ms"]
    parts = ()
    if split:
        parts = cold.get("definition_ms"), cold.get("references_ms")
        # Each part and the total were rounded separately to 0.001 ms.
        if (cold.get("samples") != 1 or cold.get("navigation_order") != list(order)
                or any(value is None or not isfinite(value) or value < 0 for value in parts)
                or not isclose(sum(parts), queries, rel_tol=0, abs_tol=0.0010001)):
            raise ValueError(f"{name}: inconsistent {label} navigation timings")
    return edit, opened, *parts, queries, opened + edit + queries


def _references_first_timings(name, project, rounds):
    """Combine timings within each fresh process before computing column medians."""
    sessions = [project["semantic_references_first"], *project.get("references_first_repeats", [])]
    if len(sessions) != rounds:
        raise ValueError(f"{name}: expected {rounds} references-first sessions")
    timings = [_cold_timings(name, session, "references first", split=True, order=NAVIGATION[::-1])
               for session in sessions]
    if any(not isfinite(value) or value < 0 for row in timings for value in row):
        raise ValueError(f"{name}: invalid references-first timing")
    return timings


def references_first_medians(name, project, rounds):
    timings = _references_first_timings(name, project, rounds)
    return tuple(statistics.median(column) for column in zip(*timings))


def first_navigation_coverage(name, project, rounds):
    """Count complete navigation pairs within 200 ms, excluding open and edit."""
    values = [row[4] for row in _references_first_timings(name, project, rounds)]
    return sum(value <= 200 for value in values), max(values)


def _undo_timings(name, project, rounds):
    """Match the first and following edit in each process before taking medians."""
    first = _references_first_timings(name, project, rounds)
    sessions = [project["semantic_references_first"], *project.get("references_first_repeats", [])]
    rows = []
    for (edit, _, _, _, navigation, _), session in zip(first, sessions, strict=True):
        undo, again = session.get("undo_edit_ms"), session.get("undo_navigation_ms")
        if any(value is None or not isfinite(value) or value < 0 for value in (undo, again)):
            raise ValueError(f"{name}: invalid undo timing")
        rows.append((undo, again, edit + navigation + undo + again))
    return rows


def navigation_and_undo(name, project, rounds):
    rows = _undo_timings(name, project, rounds)
    return tuple(statistics.median(column) for column in zip(*rows))


def undo_coverage(name, project, rounds):
    """Count undo diagnostics delivered within 75 ms, excluding navigation."""
    values = [row[0] for row in _undo_timings(name, project, rounds)]
    return sum(value <= 75 for value in values), max(values)


def compare_first_edits(base, candidate, *, semantic=False, split=False, references_first=False):
    """Compare the comment after and before navigation, or two cold edits."""
    for name, kind, before, after in compare_projects(base, candidate):
        if kind != "valid":
            continue
        rows = []
        for replay, (warm, _, _) in ((base, before), (candidate, after)):
            project = replay["projects"][name]
            comment = _cold_timings(name, project["before_navigation"], "edit", split=split and not semantic)
            if semantic:
                key = "semantic_references_first" if references_first else "semantic_before_navigation"
                literal = _cold_timings(name, project[key], "semantic edit", split=split,
                                        order=NAVIGATION[::-1] if references_first else NAVIGATION)
                rows.append((comment[0], *literal))
            else:
                rows.append((warm, *comment))
        yield name, *rows


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--samples", type=int, help="edit samples, or rounds per project with --projects")
    parser.add_argument("--projects", action="store_true", help="replay formatter, build_tool and kv")
    parser.add_argument("--semantic-edit", action="store_true",
                        help="also measure one literal edit before navigation per project with --projects")
    parser.add_argument("--profile-formatter", action="store_true",
                        help="profile a cold formatter edit (also trace stdio with --semantic-edit)")
    parser.add_argument("--timeout", type=float, default=120, help="seconds per response for --projects")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    samples = args.samples if args.samples is not None else (3 if args.projects else 20)
    if samples < 1:
        parser.error("--samples must be positive")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.profile_formatter and not args.projects:
        parser.error("--profile-formatter requires --projects")
    if args.semantic_edit and not args.projects:
        parser.error("--semantic-edit requires --projects")
    report = (measure_projects(samples, args.timeout, profile_formatter=args.profile_formatter,
                               semantic=args.semantic_edit)
              if args.projects else measure(samples))
    text = json.dumps(report, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
