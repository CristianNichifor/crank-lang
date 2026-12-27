"""Observe two specialization inputs during independent module checks of KV.

Run with python3 -m tools.profiling.trace_kv_specialization. The report covers
imported arena provenance summaries read by concrete imported generics and
literal closure lifting in imported calls from store.crk. It samples two
compiler paths. The trace is evidence for the dependency stop rule in
docs/design/private-edit-design.md, and cannot certify a reuse key.
"""

from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from crank_lang.frontend import closures
from crank_lang.frontend.frontend import Fault
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.incremental.module_unit import CheckedModule, WholeProgram
from crank_lang.ir.stable_names import StableNames
from crank_lang.semantics.arena_provenance import ArenaProvenance, describe
from crank_lang.semantics.interface_facts import borrow_facts
from crank_lang.semantics.module_interface import PlainData, digest, encoded

ROOT = Path(__file__).resolve().parents[2]
COMPARISON = "precedes(names[a.start..a.end], names[b.start..b.end])"
REVERSED = "precedes(names[b.start..b.end], names[a.start..a.end])"
CAPTURE = "fn [ref names](a, b)"


def snapshot(module, value):
    data = PlainData()
    data.names = StableNames(module.names.modules)
    data.files, data.placed = module.files, {}
    return data.data(value)


class SummaryReads(dict):
    """Observe the imported summary objects fetched while analyzing one function."""

    def __init__(self, summaries, observe):
        super().__init__(summaries)
        self.observe = observe

    def __getitem__(self, name):
        summary = super().__getitem__(name)
        self.observe(name, summary)
        return summary


@contextmanager
def observe_store(path):
    report = {"imported_memory_reads": [], "closure_literals": []}
    check = CheckedModule.check
    take = CheckedModule.take
    analyze = ArenaProvenance.function
    specialize = closures.specialise_call
    lift = closures._lift
    declarations = {}
    memory_reads = set()
    active_module = None
    active_closure = None

    def check_module(module, unit, permissions):
        nonlocal active_module
        if module.path != path:
            return check(module, unit, permissions)
        active_module = module
        try:
            return check(module, unit, permissions)
        finally:
            active_module = None

    def take_declaration(module, name):
        form = take(module, name)
        if active_module is not None:
            declarations[name] = module
        return form

    def analyze_function(provenance, function):
        instance = function.attrs.get("specialization_identity")
        if active_module is None or instance is None or function.token.file == str(path):
            return analyze(provenance, function)
        summaries = provenance.summaries

        def observe(name, summary):
            if name not in provenance.ir.imported:
                return
            module = declarations[name]
            identity = instance, name
            if identity in memory_reads:
                return
            memory_reads.add(identity)
            # Reuse the compiler's representation of memory facts, adding the
            # effects tracked by the same summary. Other ImportedFunction
            # fields (origins, brands, host uses, etc.) are outside this probe.
            facts = borrow_facts(None, summary, {}, (), ())
            del facts["view_of"], facts["ids"]
            facts.update(allocates_from=describe({(): summary.allocates_from})[0]["roots"],
                         constructs=sorted(summary.constructs), unknown_foreign=summary.unknown_foreign)
            form = module.forms[name]
            report["imported_memory_reads"].append({
                "instance": snapshot(active_module, instance),
                "template_file": Path(function.token.file).name,
                "callee": snapshot(module, name),
                "callee_file": module.path.name,
                "declaration_sha256": digest(snapshot(module, form)),
                "memory": snapshot(module, facts),
            })

        provenance.summaries = SummaryReads(summaries, observe)
        try:
            return analyze(provenance, function)
        finally:
            provenance.summaries = summaries

    def specialize_call(checker, call, expected=None):
        nonlocal active_closure
        previous, active_closure = active_closure, None
        try:
            name = call.children[0].value
            if (active_module is None or name not in declarations
                    or checker.current.token.file != str(path)):
                return specialize(checker, call, expected)
            module = declarations[name]
            active_closure = {
                "caller": checker.current.value,
                "template": snapshot(module, name),
                "template_file": module.path.name,
                "template_sha256": digest(snapshot(module, module.forms[name])),
                "literals": [],
            }
            result = specialize(checker, call, expected)
            if active_closure["literals"]:
                instance = call.children[0].value
                active_closure["instance"] = instance
                active_closure["arguments"] = [str(arg) for arg in checker.chains.links[instance].arguments]
            return result
        finally:
            if active_closure is not None and active_closure["literals"]:
                report["closure_literals"].append(active_closure)
            active_closure = previous

    def lift_literal(checker, literal, want, number, nth=0):
        if active_closure is None:
            return lift(checker, literal, want, number, nth)
        entry = {
            "body_sha256": digest(snapshot(active_module, literal.children)),
            "written_captures": [{"name": node.value, "mode": node.attrs["mode"]}
                                 for node in literal.attrs["captures"]],
            "callback_type": str(want),
        }
        active_closure["literals"].append(entry)
        try:
            target, captures = lift(checker, literal, want, number, nth)
        except Fault as fault:
            entry["diagnostic"] = fault.diagnostic.code
            raise
        entry.update(target=target.value, resolved_captures=[
            {"name": node.value, "mode": node.attrs["mode"], "type": str(ty)}
            for node, ty in captures
        ])
        return target, captures

    with (patch.object(CheckedModule, "check", check_module),
          patch.object(CheckedModule, "take", take_declaration),
          patch.object(ArenaProvenance, "function", analyze_function),
          patch.object(closures, "specialise_call", specialize_call),
          patch.object(closures, "_lift", lift_literal)):
        yield report
    for entries in report.values():
        entries.sort(key=encoded)


def trace_check(store, importer):
    """Trace one check of the selected importer, including on an existing store."""
    with observe_store(Path(importer).resolve()) as report:
        try:
            store.check_modules()
        except WholeProgram as reason:
            if not isinstance(reason.__cause__, Fault):
                raise
            code = reason.__cause__.diagnostic.code
        else:
            code = None
    return {"diagnostic": code, **report}


def trace_project(entry):
    """Run a new store with instrumentation scoped to the project's store.crk."""
    entry = Path(entry).resolve()
    return trace_check(ModuleStore(entry), entry.with_name("store.crk"))


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"Expected one occurrence of {old!r} in KV store.crk")
    return source.replace(old, new)


def trace_edits():
    with tempfile.TemporaryDirectory(prefix="crank-kv-specialization-") as directory:
        project = Path(directory) / "kv"
        shutil.copytree(ROOT / "applications" / "kv", project)
        store = project / "store.crk"
        baseline = store.read_text(encoding="utf-8")
        reversed_comparison = replace_once(baseline, COMPARISON, REVERSED)
        cases = {
            "baseline": baseline,
            "unrelated": replace_once(baseline, "if byte != 0 { return false }",
                                      "if 0 != byte { return false }"),
            "reversed": reversed_comparison,
            "missing_capture": replace_once(reversed_comparison, CAPTURE, "fn [ref missing](a, b)"),
            "restored": baseline,
        }
        results = {}
        for case, source in cases.items():
            store.write_text(source, encoding="utf-8")
            results[case] = trace_project(project / "main.crk")
    return {"format": "crank.kv-specialization-trace.v1", "cases": results}


if __name__ == "__main__":
    print(json.dumps(trace_edits(), indent=2))
