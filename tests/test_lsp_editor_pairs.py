"""Interleaved editor comparisons and isolated opening attribution, without starting servers."""
from contextlib import redirect_stdout
from io import StringIO
from itertools import count, permutations
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from crank_lang.frontend.frontend import Checker
from crank_lang.incremental.module_unit import ModuleUnit
from crank_lang.tooling import lsp_server
from tools.bench import profile_lsp_modules as costs
from tools.bench import editor_pairs as pairs, profile_lsp_cold as cold, profile_lsp_open as profile


def sample(opened=500, edit=40):
    return dict(parity="passed", server_exit=0, samples=1, open_ms=opened, open_entry_ms=opened - 10,
                syntax_preview=True, first_entry_ms=40, first_import_ms=3,
                first_reopen_ms=2, reopen_ms=30, reopen_navigation_ms=25,
                open_import_ms=10, edit_ms=edit, navigation_order=list(pairs.bench.NAVIGATION[::-1]),
                definition_ms=10, references_ms=190, navigation_ms=200, undo_edit_ms=75, undo_navigation_ms=20)


class EditorPairs(unittest.TestCase):
    def test_positions_and_predecessors(self):
        for size in (0, 1, 4):
            with self.assertRaises(ValueError): pairs.orders(size)
        self.assertEqual(set(pairs.orders(6)), set(permutations(pairs.ARMS)))
        for position in zip(*pairs.orders(3)):
            self.assertEqual(set(position), set(pairs.ARMS))

    def test_medians_pair_before_aggregating_and_keep_target_edges(self):
        rows = []
        for order, base, candidate, edit in zip(pairs.orders(3), (100, 500, 300), (400, 500, 600), (200, 200, 10)):
            data = dict(base=sample(base), candidate=sample(candidate, edit), control=sample(600))
            rows.append({arm: data[arm] for arm in order})
        result = pairs.summarize(rows)
        self.assertEqual(result["open_ms"]["candidate_over_base"], 2)
        self.assertEqual(result["open_ms"]["control_over_candidate_range"], [1, 1.5])
        self.assertEqual(result["open_ms"]["within_target"], dict(base=3, candidate=2, control=0))
        self.assertEqual(result["navigation_ms"]["within_target"]["control"], 3)
        self.assertEqual(result["undo_edit_ms"]["within_target"]["base"], 3)
        self.assertEqual(result["through_first_navigation_ms"]["median_ms"]["candidate"], 810)

    def test_missing_or_corrupt_control_cannot_pass(self):
        for change in (None, dict(parity="failed"), dict(server_exit=1), dict(open_entry_ms=42),
                       dict(undo_edit_ms=float("nan")), dict(open_import_ms=0)):
            rows = [{arm: sample() for arm in order} for order in pairs.orders(3)]
            if change is None: del rows[1]["control"]
            else: rows[1]["control"].update(change)
            with self.assertRaises(ValueError): pairs.summarize(rows)

    def test_ordinary_arm_rejects_preview_and_reports_slowest_sample_of_six(self):
        rows = [{arm: sample() for arm in order} for order in pairs.orders(6)]
        with self.assertRaisesRegex(ValueError, "preview"):
            pairs.summarize(rows, ordinary=True)
        for row in rows:
            for data in row.values():
                data.update(syntax_preview=False, first_entry_ms=490, first_import_ms=10, first_reopen_ms=30)
        rows[1]["candidate"].update(first_reopen_ms=80, reopen_ms=80)
        summary = pairs.summarize(rows, ordinary=True)["reopen_ms"]
        self.assertEqual(summary["median_ms"]["candidate"], 30)
        self.assertEqual(summary["p95_ms"]["candidate"], 80)

    def test_preview_source_and_order_are_checked_before_comparing(self):
        rows = [{arm: sample() for arm in order} for order in pairs.orders(3)]
        for row in rows:
            row["base"].update(syntax_preview=False, first_entry_ms=490, first_import_ms=10, first_reopen_ms=30)
        result = pairs.summarize(rows)
        self.assertAlmostEqual(result["first_reopen_ms"]["candidate_over_base"], 2 / 30)
        self.assertEqual(result["reopen_ms"]["candidate_over_base"], 1)
        for arm, change in (("base", dict(first_import_ms=9)), ("base", dict(syntax_preview=True)),
                            ("control", dict(first_reopen_ms=31)), ("candidate", dict(syntax_preview=False)),
                            ("control", dict(first_entry_ms=True)), ("candidate", dict(reopen_ms=None))):
            with self.subTest(change=change), patch.dict(rows[1][arm], change), self.assertRaises(ValueError):
                pairs.summarize(rows)

    def test_sessions_bind_both_command_and_cwd_to_selected_compiler(self):
        tree = Path.cwd() / "other"
        with patch.object(pairs.bench, "Client") as client, patch.object(pairs.bench, "edit_before_navigation") as run:
            pairs.session(tree, ())
            options = run.call_args.kwargs
            self.assertTrue(options["references_first"] and options["undo"] and options["opening_detail"])
            options["client_factory"](timeout=60)
            client.assert_called_once_with(cwd=tree, command=[pairs.sys.executable, str(tree / "crank"), "lsp"], timeout=60)

    def test_oracle_rejects_changed_answers_and_empty_references(self):
        project = pairs.bench.ROOT / "applications" / "formatter"
        definition = {"uri": (project / "options.crk").as_uri()}
        use = {"uri": (project / "main.crk").as_uri()}
        valid = dict(zip(pairs.bench.NAVIGATION, ([definition], [definition, use])))
        empty = dict.fromkeys(pairs.bench.NAVIGATION, [])
        for before, after in ((valid, empty), (empty, empty)):
            with patch.object(pairs.bench, "fresh_answers", side_effect=[({}, before), ({}, after), ({}, before)]):
                with self.assertRaises(AssertionError): pairs.oracle(project)

    def test_control_repeats_candidate_in_independent_sessions_using_one_project(self):
        target = pairs.bench.ROOT
        base = target / "base"
        trace = {"inputs": [{"method": "textDocument/didOpen", "timings": {}, "stores": [],
                             "client_wait": {"first_ms": 8, "complete_ms": 30, "before_handler_ms": 7,
                                             "idle_ms": 6, "idle_collect_ms": 5},
                             "files": {"test": {"stat": {"calls": 4}}}}] * 3}

        def session(tree, inputs, preview):
            if preview:
                return sample()
            return dict(sample(480), syntax_preview=False, first_entry_ms=470, first_import_ms=10, first_reopen_ms=30)

        with (patch.dict(pairs.bench.PROJECTS, {"formatter": ("options.crk", "options.parse(")}, clear=True),
              patch.object(pairs.shutil, "copytree"), patch.object(pairs, "oracle", return_value=("shared",)) as oracle,
              patch.object(pairs.subprocess, "check_output", side_effect=["old", "new", "new"]),
              patch.object(pairs, "session", side_effect=session) as sessions,
              patch.object(pairs, "module_costs", return_value={
                  "main.crk": {"Lowerer._lower": {"calls": 1, "ms": 4},
                               "lower/pass/ownership": {"calls": 1, "ms": 3},
                               "Checker.valid_type": {"calls": 2, "ms": 1.5},
                               "Checker.block": {"calls": 1, "ms": 2},
                               "body/Checker.expr": {"calls": 2, "ms": 5}}}) as measured,
              patch.object(pairs, "profile", return_value=trace) as traced):
            result = pairs.compare(base, target, 6, profile_open=True)
        oracle.assert_called_once()
        trees = [base if arm == "base" else target for order in pairs.orders(6) for arm in order]
        modes = [(True, False), (False, True)] * 3
        self.assertEqual([call.args for call in sessions.call_args_list],
                         [(tree, ("shared",), preview) for i, tree in enumerate(trees) for preview in modes[i // 3]])
        self.assertEqual([(call.args[0], call.args[3]) for call in traced.call_args_list],
                         [(tree, mode) for tree in (base, target) for mode in (False, True)])
        data = result["projects"]["formatter"]
        self.assertEqual(data["mode_order"][:2], [["requested", "ordinary"], ["ordinary", "requested"]])
        self.assertEqual(data["requested_over_ordinary"]["open_ms"]["candidate"],
                         {"median_delta_ms": 20, "median_ratio": 500 / 480})
        self.assertEqual(data["ordinary_summary"]["open_ms"]["p95_ms"]["control"], 480)
        self.assertEqual(result["commits"], dict(base="old", candidate="new", control="new"))
        with redirect_stdout(StringIO()) as output:
            pairs.report(result)
        self.assertEqual([call.args[0] for call in measured.call_args_list], [base, target])
        self.assertIn("candidate | main.crk | 7.00 | 4.00 | ownership 3.00", output.getvalue())
        self.assertIn("candidate | other | 1 | 7.00 | 0 | 0.00 | 0 | 0.00", output.getvalue())
        self.assertIn("Checker.valid_type | 2 | 2 | 1.50 | 1.50", output.getvalue())
        self.assertIn("candidate | main.crk | 7.00 | 2.00 | 5.00", output.getvalue())
        self.assertIn("≤500 ms · 6/6/6", output.getvalue())
        self.assertIn("candidate | ordinary | reopen | 0.00 | 0/4 |", output.getvalue())


class OpeningProtocol(unittest.TestCase):
    def replay(self, preview=True, bad=None, *, request_preview=True):
        bench = pairs.bench
        client = object.__new__(bench.Client)
        client.next_id, client.timeout, client.messages, client.published = 0, 1, bench.Queue(), {}
        client.write, client.close, client.stop = Mock(), Mock(return_value=0), Mock()
        capabilities = {"experimental": {"crankSyntaxDiagnostics": True}} if preview else {}
        send = client.messages.put
        send({"id": 1, "result": {"capabilities": capabilities}})

        def publish(uri, version=None):
            if preview and version and not (bad == "missing" and version == 4):
                params = {"uri": uri, "version": version, "diagnostics": []}
                if version == 4 and isinstance(bad, dict):
                    params.update(bad)
                send({"method": "crank/syntaxDiagnostics", "params": params})
            errors = ["error"] if bad == "full" and version == 4 else []
            send({"method": "textDocument/publishDiagnostics", "params": {"uri": uri, "diagnostics": errors}})

        publish("entry", 1)
        publish("import", 1)
        for i in range(4):  # edit, undo, close barrier, reopen
            publish("import", 4 if i == 3 else None)
            send({"id": 2 + i * 2, "result": [2]})
            send({"id": 3 + i * 2, "result": [9 if bad == "navigation" and i == 3 else 1]})
        expected = ({}, dict(zip(bench.NAVIGATION, ([1], [2]))))
        document = bench.open_document("import", "base")
        with patch.object(bench.time, "perf_counter", side_effect=count()):
            result = bench.edit_before_navigation(
                {"capabilities": {}}, bench.open_document("entry", ""), document, "changed", {}, expected, 1,
                client_factory=lambda **kw: client, references_first=True, undo=True, opening_detail=True,
                request_preview=request_preview)
        sent = [call.args[0] for call in client.write.call_args_list]
        capabilities = sent[0]["params"]["capabilities"]
        if request_preview:
            self.assertTrue(capabilities["experimental"]["crankSyntaxDiagnostics"])
        else:
            self.assertNotIn("experimental", capabilities)
        self.assertEqual(sent[-3]["params"]["textDocument"]["version"], 4)
        self.assertEqual(document["textDocument"]["version"], 1)
        self.assertTrue(client.messages.empty())
        return result

    def test_negotiated_preview_and_legacy_full_only(self):
        for preview in (True, False):
            row = self.replay(preview)
            self.assertIs(row["syntax_preview"], preview)
            for first, full in pairs.OPENINGS:
                self.assertEqual((row[first], row[full]), (1000, 2000 if preview else 1000))

    def test_ordinary_client_omits_opt_in_and_keeps_reopen_parity(self):
        self.assertFalse(self.replay(False, request_preview=False)["syntax_preview"])
        with self.assertRaisesRegex(AssertionError, "ordinary client"):
            self.replay(True, request_preview=False)

    def test_reopen_requires_both_diagnostics_and_clean_navigation(self):
        for bad in ("missing", {"version": 1}, {"uri": "entry"}, {"diagnostics": ["error"]}, "full", "navigation"):
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                self.replay(bad=bad)


class ProfileWindows(unittest.TestCase):
    def test_overlap_clips_collection_to_reopen_and_distinguishes_launch(self):
        def ns(ms):
            return ms * 1_000_000

        events = [
            dict(method="initialize", begin_ns=ns(4), end_ns=ns(5)),
            dict(method="initialized", begin_ns=ns(7), end_ns=ns(10),
                 following_idle=dict(begin_ns=ns(10), end_ns=ns(25),
                                     timings={"collect": {"intervals_ns": [(ns(12), ns(22))]}})),
            dict(method="textDocument/didOpen", begin_ns=ns(27), end_ns=ns(50)),
            dict(method="textDocument/references", begin_ns=ns(52), end_ns=ns(53))]
        windows = [
            dict(method="initialize", launch_ns=0, begin_ns=ns(2), first_ns=ns(6), end_ns=ns(6)),
            dict(method="textDocument/didOpen", begin_ns=ns(17), first_ns=ns(28), end_ns=ns(45)),
            dict(method="textDocument/references", begin_ns=ns(46), first_ns=ns(54), end_ns=ns(54))]
        pairs.align_waits(events, windows)
        self.assertEqual(events[0]["client_wait"]["launch_to_ready_ms"], 6)
        wait = events[2]["client_wait"]
        self.assertEqual((wait["first_ms"], wait["complete_ms"], wait["before_handler_ms"]), (11, 28, 10))
        self.assertEqual((wait["idle_ms"], wait["idle_collect_ms"]), (8, 5))
        self.assertEqual(events[3]["client_wait"]["previous_handler_ms"], 4)
        self.assertEqual(events[3]["client_wait"]["idle_collect_ms"], 0)
        for bad in (windows[:-1], windows[::-1], windows + windows[:1],
                    [windows[0], dict(windows[1], first_ns=ns(26)), windows[2]]):
            with self.assertRaisesRegex(ValueError, "unmatched"):
                pairs.align_waits(events, bad)

    def test_preview_then_full_share_one_client_window(self):
        windows = []
        with (patch.object(pairs.bench.Client, "__init__", return_value=None),
              patch.object(pairs.bench.Client, "write"), patch.object(pairs.bench.Client, "_wait_for"),
              patch.object(pairs, "perf_counter_ns", side_effect=count())):
            client = pairs.ProfileClient(windows=windows)
            client.write({"method": "initialized"})
            client.write({"method": "textDocument/didOpen"})
            client._wait_for(None, "syntax")
            client._wait_for(None, "full")
            client.write({"method": "textDocument/didClose"})
        self.assertEqual(windows, [dict(method="textDocument/didOpen", begin_ns=1, first_ns=2, end_ns=3)])


class ModuleCosts(unittest.TestCase):
    def test_bundled_costs_require_a_complete_common_dependency_closure(self):
        def row(slot, source, dependencies=()):
            return dict(bundle=dict(slot=slot, source=source, dependencies=dependencies),
                        other_ms=2, traced=dict(ms=1, inclusive_ms=30))
        first = {"a": row(1, "same"), "b": row(2, "same", ["a"]), "c": row(3, "other"),
                 "d": row(4, "same", ["c"]), "e": row(5, "same", ["absent"]), "main.crk": {}}
        second = dict(first, a=row(7, "same"), c=row(3, "changed"))
        projects = {name: {"cold_modules": {"candidate": modules}}
                    for name, modules in (("x", first), ("y", second))}
        result = pairs.bundled_overlap(projects, "candidate")
        self.assertEqual(result["matching"], dict(paths=["a", "b"], ms=dict(x=6, y=6)))
        self.assertEqual(result["stable_slots"], dict(paths=[], ms=dict(x=0, y=0)))

    def test_specialization_excludes_nested_work_and_substitution_outside_the_pass(self):
        root = Path.cwd() / "project"
        original = costs.Lowerer.node

        def check(store, path):
            if path.name == "main.crk":
                costs.Lowerer._lower(None)
            else:
                costs.Lowerer.subst(None, False)

        def lower(owner):
            with costs.compiler_profile.phase("specialization"):
                costs.Lowerer.node(owner, True)
            costs.Lowerer.subst(owner, False)

        def visit(owner, outer):
            if outer:
                costs.Lowerer.node(owner, False)
                costs.BufferStore._check(None, root / "lib.crk")
            else:
                costs.Lowerer.subst(owner, True)

        def subst(owner, outer):
            if outer:
                costs.Lowerer.subst(owner, False)

        with (patch.object(costs, "perf_counter_ns", side_effect=count(0, 1000000)),
              patch.object(costs.BufferStore, "_check", check), patch.object(costs.Lowerer, "_lower", lower),
              patch.object(costs.Lowerer, "node", visit), patch.object(costs.Lowerer, "subst", subst)):
            with costs.trace_modules(root) as modules:
                costs.BufferStore._check(None, root / "main.crk")
            self.assertIs(costs.Lowerer.node, visit)
            self.assertIs(costs.Lowerer.subst, subst)
        self.assertIs(costs.Lowerer.node, original)
        main = modules["main.crk"]
        self.assertEqual(main["lower/pass/specialization"], dict(ms=2, inclusive_ms=11, calls=1))
        self.assertEqual(main["Lowerer.node"], dict(ms=5, inclusive_ms=14, calls=2))
        self.assertEqual(main["Lowerer.subst"], dict(ms=3, inclusive_ms=4, calls=2))
        self.assertEqual(modules["lib.crk"], {"other_ms": 1})

    def test_consumer_costs_partition_work_by_bundle_evidence(self):
        def work(ms):
            return dict(calls=1, ms=ms, inclusive_ms=1000)

        modules = {"main.crk": {"body/Checker.expr": work(1), "Lowerer.node": work(2)},
                   "dep.crk": {"bundle": {"slot": 1}, "Checker.block": work(5),
                               "lower/Checker.block": work(20), "Lowerer.specialize": work(2),
                               "Lowerer._copy_function": work(3), "Lowerer.subst": work(4),
                               "Lowerer._can_transfer_owned_function": work(6),
                               "Lowerer._attach_function_instance_id": work(7),
                               "lower/pass/specialization": work(8)},
                   "<compiler>/core/other.crk": {"Lowerer.node": work(3)}}
        self.assertEqual(list(pairs.consumer_costs(modules)), [
            ("bundled", 1, 5, 0, 0, 1, 4, 2, 3, 13, 8),
            ("other", 2, 1, 2, 5, 0, 0, 0, 0, 0, 0)])

    def test_lowering_passes_exclude_nested_calls_and_dependency_work(self):
        from crank_lang.ir import enum_lowering
        root = Path.cwd() / "project"
        original = costs.compiler_profile.phase

        def check(store, path):
            with costs.compiler_profile.phase("source check"):
                if path.name == "main.crk":
                    costs.Lowerer._lower(None)
                else:
                    enum_lowering.lower_matches(None)

        def lower(owner):
            with costs.compiler_profile.phase("ownership"):
                costs.Checker.valid_type(None)
                costs.BufferStore._check(None, root / "lib.crk")
                with costs.compiler_profile.phase("inner"):
                    pass
            enum_lowering.lower_matches(None)

        with (patch.object(costs, "perf_counter_ns", side_effect=count(0, 1000000)),
              patch.object(costs.BufferStore, "_check", check),
              patch.object(costs.Lowerer, "_lower", lower),
              patch.object(costs.Checker, "valid_type"),
              patch.object(enum_lowering, "lower_matches") as matches):
            with costs.trace_modules(root) as modules:
                costs.BufferStore._check(None, root / "main.crk")
            self.assertIs(costs.compiler_profile.phase, original)
            self.assertIs(enum_lowering.lower_matches, matches)
            self.assertEqual(matches.call_count, 2)
        main = modules["main.crk"]
        self.assertEqual(main["lower/pass/ownership"], dict(ms=4, inclusive_ms=7, calls=1))
        self.assertEqual(main["lower/Checker.valid_type"]["ms"], 1)
        self.assertEqual(modules["lib.crk"], {"other_ms": 1})
        self.assertEqual(pairs.lowering_costs(modules), [
            ("main.crk", 9, 3, [("ownership", 4), ("inner", 1), ("matches", 1)])])

    def test_body_costs_follow_nested_expressions_modules_and_lowering(self):
        root = Path.cwd() / "project"
        fn = SimpleNamespace(token=SimpleNamespace(file=str(root / "source.crk"), line=4, col=3))
        checker = SimpleNamespace(current=fn)

        def check(store, path):
            if path.name == "main.crk":
                Checker.block(checker, True)
                costs.Lowerer._lower(None)
            else:
                Checker.valid_type(checker)

        def block(owner, outer):
            if outer:
                Checker.block(owner, False)
            else:
                Checker.check_as(owner)

        def call(owner):
            costs.BufferStore._check(None, root / "lib.crk")
            Checker.valid_type(owner)

        with (patch.object(costs, "perf_counter_ns", side_effect=count(0, 1000000)),
              patch.object(costs.BufferStore, "_check", check),
              patch.object(Checker, "block", block),
              patch.object(Checker, "check_as", lambda owner: Checker.expr(owner)),
              patch.object(Checker, "expr", lambda owner: Checker.call(owner)),
              patch.object(Checker, "call", call), patch.object(Checker, "valid_type"),
              patch.object(costs.Lowerer, "_lower", lambda owner: Checker.block(checker, False)),
              costs.trace_modules(root) as modules):
            costs.BufferStore._check(None, root / "main.crk")
        main = modules["main.crk"]
        for prefix in ("", "lower/"):
            self.assertEqual(main[prefix + "Checker.block"]["calls"], 1)
            for name, ms in (("expr", 2), ("call", 3), ("check_as", 2), ("valid_type", 1)):
                row = main[prefix + "body/Checker." + name]
                self.assertEqual(row["functions"], {"source.crk:4:3": {"calls": 1, "ms": ms}})
        self.assertEqual(modules["lib.crk"]["Checker.valid_type"]["calls"], 2)
        self.assertEqual(pairs.body_costs(modules), [("main.crk", 10, 2, 2, 3, 2, 1)])

    def test_exclusive_header_queries_and_function_attribution_by_consumer(self):
        root = Path.cwd() / "project"
        token = SimpleNamespace(file=str(root / "lib.crk"), line=7, col=2)
        fn = SimpleNamespace(token=token)
        lower = SimpleNamespace(checker=SimpleNamespace(functions={"helper": fn}))

        def valid(checker):
            costs.Checker.capability_type(checker)

        def body(checker):
            costs.Checker.valid_type(checker)

        def specialize(lowerer, name):
            costs.Lowerer._copy_function(lowerer, fn)
            costs.Checker.valid_type(None)

        def check(store, path):
            if path.name == "main.crk":
                costs.BufferStore._check(store, root / "lib.crk")
                costs.Checker.valid_type(None)
                self.assertIs(object.__new__(costs.Checker)._unit_variants(fn), fn)
                costs.Checker.block(None)
            costs.Lowerer._lower(lower)

        with (patch.object(costs, "perf_counter_ns", side_effect=count(0, 1000000)),
              patch.object(costs.BufferStore, "_check", check),
              patch.object(costs.Checker, "_unit_variants", staticmethod(lambda decl: decl), create=True),
              patch.object(costs.Checker, "block", body), patch.object(costs.Checker, "valid_type", valid),
              patch.object(costs.Checker, "capability_type"),
              patch.object(costs.Lowerer, "_lower", lambda owner: costs.Lowerer.specialize(owner, "helper")),
              patch.object(costs.Lowerer, "specialize", specialize), patch.object(costs.Lowerer, "_copy_function")):
            with costs.trace_modules(root) as modules:
                costs.BufferStore._check(None, root / "main.crk")
            self.assertIs(costs.Checker.valid_type, valid)
        main = modules["main.crk"]
        self.assertEqual(main["Checker.valid_type"], {"calls": 1, "ms": 2, "inclusive_ms": 3})
        self.assertEqual(main["Checker.block"]["ms"], 2)
        self.assertEqual(main["body/Checker.valid_type"]["ms"], 2)
        self.assertEqual(main["body/Checker.capability_type"]["ms"], 1)
        self.assertEqual(pairs.body_costs(modules), [("main.crk", 5, 2, 0, 0, 0, 3)])
        self.assertEqual(main["Checker._unit_variants"]["calls"], 1)
        self.assertNotIn("Checker.valid_type", modules["lib.crk"])
        for module in modules.values():
            self.assertEqual(module["lower/Checker.valid_type"]["calls"], 1)
            self.assertEqual(module["Lowerer.specialize"]["functions"]["lib.crk:7:2"], {"calls": 1, "ms": 3})
            self.assertEqual(module["Lowerer._copy_function"]["functions"]["lib.crk:7:2"], {"calls": 1, "ms": 1})


class OpeningStages(unittest.TestCase):
    def test_both_traces_share_a_single_entry_parse_with_and_without_preview(self):
        from io import BytesIO
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            main = root / "main.crk"
            (root / "crank.toml").write_text("")
            source = 'import "core:bytes"\nimport "project:worker"\nfn main() { print(worker.value()) }\n'
            main.write_text(source)
            (root / "worker.crk").write_text("pub fn value() -> i32 { return 7 }\n")
            for preview in (False, True):
                server = lsp_server.Server(BytesIO())
                server.handle({"method": "initialize", "params": {"capabilities": {
                    "experimental": {"crankSyntaxDiagnostics": preview}}}})
                with (patch.object(cold, "perf_counter_ns", side_effect=count()),
                      patch.object(profile, "perf_counter_ns", side_effect=count()),
                      cold.trace_opens(root) as opens, profile.trace_inputs(root) as inputs):
                    server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {
                        "uri": main.as_uri(), "version": 1, "text": source}}})
                self.assertFalse(any(server.published[str(main)].values()))
                self.assertEqual(len(opens), 1)
                self.assertEqual(len(inputs), 1)
                event = inputs[0]
                self.assertEqual("_preview_open" in event["timings"], preview)
                self.assertEqual(event["files"]["main.crk"]["program"]["calls"], 1)
                self.assertNotIn("read_bytes", event["files"]["worker.crk"])
                self.assertIn("worker.crk", event["stores"][0]["rechecked"])
                modules = opens[0]["checks"]["notification"]["modules"]
                self.assertIn("worker.crk", modules)
                costs.bundled_inputs(server, root, modules)
                self.assertNotIn("bundle", modules["worker.crk"])
                self.assertNotIn("bundle", modules["main.crk"])
                facts = modules["<compiler>/core/bytes.crk"]["bundle"]
                self.assertIn("<compiler>/core/option.crk", facts["dependencies"])
                self.assertGreater(facts["slot"], 0)

            # The separate module profiler must see both compiler phase
            # marks and the passes imported inside the lowering method.
            server = lsp_server.Server(BytesIO())
            server.handle({"method": "initialize", "params": {"capabilities": {}}})
            with patch.object(costs, "perf_counter_ns", side_effect=count()), costs.trace_modules(root) as modules:
                server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {
                    "uri": main.as_uri(), "version": 1, "text": source}}})
            self.assertFalse(any(server.published[str(main)].values()))
            for name in ("Lowerer.node", "Lowerer.subst", "Lowerer._attach_function_instance_id"):
                self.assertGreater(modules["main.crk"][name]["calls"], 0)
            for name in ("ownership", "liveness", "origins", "allocators", "matches", "captured bases", "key effects"):
                self.assertEqual(modules["main.crk"]["lower/pass/" + name]["calls"], 1)

    def test_idle_collection_after_navigation_is_separate_from_reopen(self):
        message = {"method": "textDocument/definition"}
        inbox = lsp_server.Inbox()
        inbox.current = message
        inbox.put({"method": "textDocument/didOpen"})

        def idle(server, inbox):
            lsp_server.gc.collect()

        with (patch.object(lsp_server.Server, "handle"), patch.object(lsp_server, "_idle", idle),
              patch.object(lsp_server.gc, "collect"),
              patch.object(profile, "perf_counter_ns", side_effect=count(0, 10**6)),
              profile.trace_inputs(Path.cwd()) as rows):
            lsp_server.Server.handle(None, message)
            lsp_server._idle(None, inbox)
            lsp_server.Server.handle(None, inbox.take())
        self.assertEqual(rows[0]["following_idle"]["timings"]["collect"],
                         {"calls": 1, "ms": 1, "intervals_ns": [(3000000, 4000000)]})
        self.assertEqual(rows[0]["following_idle"]["total_ms"], 3)
        for row in rows:
            self.assertNotIn("collect", row["timings"])
            self.assertEqual(row["total_ms"], 1)

    def test_trace_separates_freshness_io_from_other_reads_and_counts_validated_reuse(self):
        from crank_lang.tooling import lsp_freshness
        root = Path.cwd() / "project"
        entry, imported = root / "main.crk", root / "lib.crk"
        store = SimpleNamespace(entry=entry, rechecked=[str(entry)], done={entry, imported})

        def probe(file, documents):
            file.stat()
            file.read_bytes()

        def handle(server, request):
            imported.read_bytes()  # loader read, outside the freshness probe
            lsp_freshness._state(imported, {})
            profile.BufferStore.check_modules(store)
            profile.frontend.Parser.program(SimpleNamespace(tokens=[SimpleNamespace(file=str(entry))]))

        with (patch.object(lsp_server.Server, "handle", handle), patch.object(Path, "read_bytes"),
              patch.object(Path, "stat"), patch.object(profile.BufferStore, "check_modules"),
              patch.object(profile.frontend.Parser, "program"), patch.object(lsp_freshness, "_state", probe),
              patch.object(profile, "perf_counter_ns", side_effect=count(0, 10**6)),
              profile.trace_inputs(root) as rows):
            for method in ("textDocument/didOpen", "textDocument/references"):
                lsp_server.Server.handle(None, {"method": method})
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["files"]["lib.crk"]["read_bytes"], {"calls": 1, "ms": 1})
            self.assertEqual(row["files"]["lib.crk"]["stat"]["calls"], 1)
            self.assertEqual(row["files"]["main.crk"]["program"]["calls"], 1)
            self.assertEqual(row["stores"][0]["rechecked"], ["main.crk"])
            self.assertEqual(row["stores"][0]["reused"], ["lib.crk"])

    def test_outer_block_costs_belong_to_each_consumer_and_phase(self):
        root = Path.cwd() / "project"
        message = {"method": "textDocument/didOpen", "params": {"textDocument": {"uri": (root / "main.crk").as_uri()}}}
        token = SimpleNamespace(file=str(root / "shared.crk"), line=4, col=7)
        checker = SimpleNamespace(current=SimpleNamespace(children=[1], token=token))

        def handle(server, request):
            for name in ("main.crk", "second.crk"):
                cold.BufferStore._check(None, root / name)

        def check(store, path):
            ModuleUnit.discover(None, path)
            ModuleUnit.check(None, None)
            unit._lower_owned_fresh(None)

        def discover(loader, path):
            ModuleUnit._reached(None, [])
            ModuleUnit._take_imports(None, set())

        def block(owner, body):
            if body: Checker.block(owner, [])

        def inspect(*args):
            Checker.block(checker, checker.current.children)

        from crank_lang.incremental import module_unit as unit
        with (patch.object(lsp_server.Server, "handle", handle), patch.object(cold.BufferStore, "_check", check),
              patch.object(ModuleUnit, "discover", discover), patch.object(ModuleUnit, "_reached", lambda *_: None),
              patch.object(ModuleUnit, "_take_imports", lambda *_: None), patch.object(Checker, "block", block),
              patch.object(ModuleUnit, "check", inspect), patch.object(unit, "_lower_owned_fresh", inspect),
              patch.object(cold, "perf_counter_ns", side_effect=count(0, 10**6))):
            with cold.trace_opens(root) as opens:
                lsp_server.Server.handle(None, message)
            self.assertIs(Checker.block, block)
        checks = opens[0]["notification"]["body_checks"]
        details = opens[0]["checks"]["notification"]["details"]
        self.assertEqual(details["load"]["declaration reach"], 2)
        self.assertEqual(details["load"]["import copies"], 2)
        for stage in ("check", "lower"):
            self.assertEqual(details[stage]["function blocks"], 2)
            self.assertEqual(checks[stage]["shared.crk:4:7"],
                             {name: {"calls": 1, "ms": 1} for name in ("main.crk", "second.crk")})
