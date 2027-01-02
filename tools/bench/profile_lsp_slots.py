"""Hosted paired trial of bundled module IDs across projects in one live editor."""
import argparse
from contextlib import ExitStack
from unittest.mock import patch
import json
from math import isclose, isfinite
from pathlib import Path
import shutil
from statistics import median
import sys
import tempfile
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crank_lang.frontend.modules import BUNDLED_CORE, in_bundled_folder
from crank_lang.tooling import lsp_server
from tools.bench import benchmark_lsp as bench, editor_pairs, editor_rotation
from tools.bench.profile_lsp_opener import peak_rss_kib

PAIRS = (("kv", "formatter"), ("formatter", "build_tool"), ("build_tool", "kv"))
PAIRS += tuple((b, a) for a, b in PAIRS)
STAGES = ("donor_ms", "open_entry_ms", "open_import_ms", "open_ms", "navigation_ms",
          "through_navigation_ms", "edit_ms", "edit_navigation_ms", "undo_ms", "undo_navigation_ms",
          "move_ms", "move_navigation_ms", "invalidate_ms", "invalidate_navigation_ms",
          "repair_ms", "repair_navigation_ms", "peak_rss_kib")


def serve(arm, output, rotate=False):
    # Only the benchmark process ever loads the adapter.
    from tools.bench import editor_slots

    extra = {}
    with editor_slots.installed(align=arm != "base") as events, ExitStack() as stack:
        if rotate:
            extra["snapshots"] = []
            factory = editor_rotation.observed_server(extra["snapshots"], events)
            stack.enter_context(patch.object(lsp_server, "Server", factory))
        status = lsp_server.serve()
    peak = peak_rss_kib()
    if rotate:
        extra["shutdown_rss_kib"] = peak
        peak = editor_rotation.session_peak(extra["snapshots"], peak)
    output.write_text(json.dumps(dict(events=events, **extra, peak_rss_kib=peak)))
    return status


def verify(expected, request, target):
    diagnostics, answers = expected
    definitions, references = (answers[m] for m in bench.NAVIGATION)
    if (diagnostics or not definitions or definitions[0]["uri"] != target
            or not references or definitions[0] not in references
            or not any(site["uri"] == request["textDocument"]["uri"] for site in references)):
        raise AssertionError(f"lost clean cross-project navigation for {target}")


def inputs(donor, recipient):
    initial, first, first_import, first_query = bench.project_inputs(donor, *bench.PROJECTS[donor.name])
    _, second, imported, query = bench.project_inputs(recipient, *bench.PROJECTS[recipient.name])
    initial["workspaceFolders"] = [dict(uri=root.as_uri(), name=root.name) for root in (donor, recipient)]
    uri, original = (imported["textDocument"][key] for key in ("uri", "text"))
    changed = bench.semantic_source(recipient.name, original)
    moved = "// Move the declaration in the editor.\n\n" + original
    invalid = moved + "\nfn unfinished(\n"

    def fresh(text, request=query):
        documents = (first, second, bench.open_document(uri, text))
        return bench.fresh_answers(initial, documents, request)

    clean, shifted, broken = fresh(original), fresh(moved), fresh(invalid)
    donor_expected = fresh(original, first_query)
    verify(donor_expected, first_query, first_import["textDocument"]["uri"])
    verify(clean, query, uri)
    verify(shifted, query, uri)
    if clean != fresh(changed) or clean[1][bench.NAVIGATION[0]] == shifted[1][bench.NAVIGATION[0]]:
        raise AssertionError("private edit must preserve answers and the moved definition must shift")
    if uri not in broken[0] or any(broken[1].values()):
        raise AssertionError("broken import must invalidate diagnostics and navigation")
    steps = (("edit", changed, clean), ("undo", original, clean), ("move", moved, shifted),
             ("invalidate", invalid, broken), ("repair", original, clean))
    return initial, first, second, imported, query, clean, steps, first_query, donor_expected


def check_bundled(client, document):
    # Resolve a shared core import independently of the compiler's file numbers.
    text = document["textDocument"]["text"]
    use = text.index("io.write_stream(") + len("io.")
    query = {"textDocument": {"uri": document["textDocument"]["uri"]},
             "position": lsp_server.LineIndex(text).position(use, "utf-16")}
    file = BUNDLED_CORE / "io.crk"
    source = file.read_text()
    start = source.index("export fn write_stream(") + len("export fn ")
    lines = lsp_server.LineIndex(source)
    expected = {"uri": file.as_uri(), "range": {"start": lines.position(start, "utf-16"),
                "end": lines.position(start + len("write_stream"), "utf-16")}}
    response = client.request("textDocument/definition", query)
    if response.get("result") != [expected]:
        raise AssertionError(f"incorrect bundled definition for {query}: {response}")


def replay(client, workload):
    initial, first, second, imported, query, clean, steps, first_query, donor_expected = workload
    response = client.request("initialize", initial)
    if "error" in response:
        raise AssertionError(response["error"])
    client.notify("initialized", {})
    start = perf_counter()
    _, end = bench._open_clean(client, first, False)
    row = bench.time_project_open(client, second, imported)
    row["donor_ms"] = (end - start) * 1000
    row["navigation_ms"] = bench.require_parity(client, query, clean, "opening") * 1000
    row["through_navigation_ms"] = row["open_ms"] + row["navigation_ms"]
    check_bundled(client, second)
    uri = imported["textDocument"]["uri"]
    for version, (stage, text, expected) in enumerate(steps, 2):
        row[stage + "_ms"] = bench.time_change(client, uri, version, text) * 1000
        row[stage + "_navigation_ms"] = bench.require_parity(client, query, expected, stage) * 1000
    check_bundled(client, second)
    check_bundled(client, first)
    bench.require_parity(client, first_query, donor_expected, "donor after repair")
    return row


def session(arm, workload, output, *, rotate=False):
    command = [sys.executable, str(Path(__file__).resolve()), "--rotate" if rotate else "--serve", arm, str(output)]
    client = bench.Client(command=command, timeout=60)
    try:
        row = editor_rotation.replay(client, workload, check_bundled) if rotate else replay(client, workload)
        if client.close():
            raise AssertionError("editor trial server failed")
    finally:
        client.stop()
    return dict(row, parity="passed", **json.loads(output.read_text()))


def check_event(event, entry, arm):
    if (event["entry"] != str(entry) or type(event["aligned"]) is not int or event["aligned"] < 0
            or (arm == "base" and event["aligned"]) or len(set(event["reused"])) != len(event["reused"])
            or any(not in_bundled_folder(Path(file)) for file in event["reused"])):
        raise ValueError("unexpected bundled reuse event")


def summarize(rounds, entry):
    for order, group in zip(editor_pairs.orders(len(rounds)), rounds, strict=True):
        if tuple(group) != order:
            raise ValueError("unbalanced live editor comparison")
        for arm, row in group.items():
            if (row["parity"] != "passed" or any(type(row[k]) not in (int, float)
                    or not isfinite(row[k]) or row[k] <= 0 for k in STAGES)
                    or not isclose(row["open_entry_ms"] + row["open_import_ms"], row["open_ms"], abs_tol=.001001)
                    or not isclose(row["through_navigation_ms"], row["open_ms"] + row["navigation_ms"])):
                raise ValueError("invalid editor sample")
            for event in row["events"]:
                check_event(event, entry, arm)
    result = {}
    for key in STAGES:
        columns = {arm: [r[arm][key] for r in rounds] for arm in editor_pairs.ARMS}
        paired = [r["candidate"][key] / r["base"][key] for r in rounds]
        noise = [r["control"][key] / r["candidate"][key] for r in rounds]
        result[key] = dict(medians={a: median(v) for a, v in columns.items()},
                           candidate_over_base=median(paired), control_range=[min(noise), max(noise)])
    for arm in editor_pairs.ARMS:
        events = [r[arm]["events"] for r in rounds]
        result[arm] = dict(events=sum(map(len, events)),
                           aligned=[sum(e["aligned"] for e in row) for row in events],
                           reused=[sum(len(e["reused"]) for e in row) for row in events])
    return result


def compare(samples, *, sustained=False):
    orders = editor_pairs.orders(samples)
    pairs = {}
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        for name in bench.PROJECTS:
            shutil.copytree(bench.ROOT / "applications" / name, root / name)
        for donor, recipient in PAIRS:
            workload = inputs(root / donor, root / recipient)
            rounds = [{arm: session(arm, workload, root / f"{donor}-{recipient}-{index}-{arm}.json")
                       for arm in order} for index, order in enumerate(orders)]
            pairs[f"{donor} → {recipient}"] = dict(rounds=rounds, summary=summarize(rounds, root / recipient / "main.crk"))
        data = dict(format="crank.editor-slots.v1", samples=samples, projects=pairs)
        if sustained:
            workload = editor_rotation.inputs(root, verify)
            rounds = [{arm: session(arm, workload, root / f"rotation-{index}-{arm}.json", rotate=True)
                       for arm in order} for index, order in enumerate(orders)]
            data["rotation"] = dict(rounds=rounds, summary=editor_rotation.summarize(rounds, root, check_event))
        return data


def report(data):
    print("### Live editor slots")
    print(f"{data['samples']} paired rounds. Base uses ordinary slots. Control independently repeats alignment.")
    print("Opening covers the second project and import. Through navigation includes both lookups.")
    print("| Pair | Stage | Base | Candidate | Control | Candidate/base | Control/candidate range |")
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: |")
    for pair, project in data["projects"].items():
        for key in STAGES:
            # Earlier v1 reports retained the move and later lookups only in raw rounds.
            if key not in project["summary"]: continue
            row = project["summary"][key]
            values = " | ".join(f"{row['medians'][a]:.2f}" for a in editor_pairs.ARMS)
            lo, hi = row["control_range"]
            print(f"| {pair} | {key} | {values} | {row['candidate_over_base']:.3f} | {lo:.3f}–{hi:.3f} |")
    print()
    print("| Pair | Arm | Borrow events | Aligned per round | Reused per round |")
    print("| --- | --- | ---: | --- | --- |")
    for pair, project in data["projects"].items():
        for arm in editor_pairs.ARMS:
            row = project["summary"][arm]
            print(f"| {pair} | {arm} | {row['events']} | {row['aligned']} | {row['reused']} |")
    if "rotation" in data:
        editor_rotation.report(data["rotation"]["summary"])


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] in ("--serve", "--rotate"):
        raise SystemExit(serve(sys.argv[2], Path(sys.argv[3]), sys.argv[1] == "--rotate"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sustained", action="store_true")
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = compare(args.samples, sustained=args.sustained)
    args.output.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    report(data)
