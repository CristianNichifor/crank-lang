"""Native object identities and isolated watch attribution, without a compiler."""
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build
from tools.bench import benchmark_build_watch as bench


class NativeWatchStageTests(unittest.TestCase):
    def test_exact_key_for_each_source_and_each_new_build_identity(self):
        for tool in ("cc", "clang"):
            base = {"tool": {"target": "abc", "path": tool}, "command": ["-I", "a,b"],
                    "dependencies": [("header", "a" * 64), ("日本語", "b" * 64)]}
            unit_key = native_build._unit_keys(base)
            for name, body in (("x", ""), ("x", "}"), ('a"b', '\n☃\\'), ("x", "")):
                serialized = json.dumps({"source": body, "name": name, "base": base},
                                        sort_keys=True, separators=(",", ":")).encode()
                self.assertEqual(unit_key(name, body), sha256(serialized).hexdigest())

    def test_stage_totals_are_inclusive_and_separate_from_save_stats(self):
        stats = {"objects_reused": 2}
        def install(output):
            return output
        arm = SimpleNamespace(watch=SimpleNamespace(install=install))

        def sample(number, *, saved):
            self.assertEqual((number, saved), (7, ("edit",)))
            self.assertEqual(native_build.cached_object_valid("a"), ("a", "a"))
            return "answer", stats
        arm.sample = sample

        def validate(file):
            return arm.watch.install(file), arm.watch.install(file)

        with (patch.object(native_build, "cached_object_valid", validate),
              patch.object(bench, "perf_counter_ns", side_effect=[10, 11, 13, 14, 17, 18])):
            answer, profiled = bench.profile_save(arm, 7, saved=("edit",))
            self.assertIs(native_build.cached_object_valid, validate)
        self.assertIs(arm.watch.install, install)
        self.assertEqual(answer, "answer")
        self.assertNotIn("stages", stats)
        self.assertEqual(profiled["objects_reused"], 2)
        stages = profiled["stages"]
        self.assertEqual(stages["install"], {"calls": 2, "inclusive_ns": 5})
        self.assertEqual(stages["cached_object_valid"], {"calls": 1, "inclusive_ns": 8})
        self.assertEqual(stages["publish_cache"], {"calls": 0, "inclusive_ns": 0})
        window = stages["link_and_identity"]
        self.assertEqual((window["calls"], window["inclusive_ns"]), (0, 0))
        self.assertEqual(window["trace_mode"], "none")
        self.assertIsNone(window["overlap_ns"])

    def test_profile_parity_is_checked_outside_the_timed_schedule(self):
        def sample(number, edit=None):
            value = 0 if edit is None else edit[1]
            return bench.Snapshot({}, {}, (0, f"{value}\n".encode(), b""), ""), {"save_to_running_ms": number}
        fake = SimpleNamespace(watch=SimpleNamespace(install=None), sample=sample)
        work = SimpleNamespace(source=Path("entry"), lines=5, expected=0)
        with (patch.object(bench, "generate_workload", return_value=work),
              patch.object(bench, "Arm", return_value=fake),
              patch.object(Path, "read_text", return_value="original"),
              patch.object(bench, "edit_source", side_effect=lambda _, amount: amount) as edit):
            boundaries = []
            report = bench.benchmark(Path("."), samples=2, lines=5, modules=1, before_save=boundaries.append)
            self.assertEqual(boundaries, [0, 1, 2, 3])
            self.assertEqual(len(report["samples"]), 2)
            self.assertEqual(report["parity_comparisons"], 3)
            self.assertEqual(report["profiled_edit"]["edit"], 3)
            self.assertNotIn("profiled_linked", report)
            with patch.object(bench, "profile_linked", return_value={"evidence": True}) as linked:
                extra = bench.benchmark(Path("."), samples=2, lines=5, modules=1, linked=True)
                linked.assert_called_once_with(Path("."))
                self.assertEqual(extra["profiled_linked"], {"evidence": True})
                self.assertEqual(extra["samples"], report["samples"])
            for name in bench.ARMS:
                self.assertIn("stages", report["profiled_edit"][name])
                self.assertNotIn("stages", report["samples"][0][name])
            edit.side_effect = lambda _, amount: 0 if amount == 3 else amount
            with self.assertRaisesRegex(ValueError, "executable gave"):
                bench.benchmark(Path("."), samples=2, lines=5, modules=1)

    def test_failing_save_always_uninstalls_probes(self):
        def install():
            raise ValueError("publication failed")
        arm = SimpleNamespace(watch=SimpleNamespace(install=install))
        arm.sample = lambda n: arm.watch.install()
        original = native_build.tool_identity
        with self.assertRaisesRegex(ValueError, "publication failed"):
            bench.profile_save(arm, 1)
        self.assertIs(native_build.tool_identity, original)
        self.assertIs(arm.watch.install, install)

    def test_driver_invocations_are_separate_from_link_checks_and_probes_restore(self):
        def link(cached):
            if not cached:
                bench.backend.compiler_process.run(["driver", "-o", "program"])
        def sample(number):
            bench.shutil.which("clang")
            bench.backend._link_reusing(True)
            bench.backend._link_reusing(False)
            native_build.link_tool_identity(["driver"])
            return "answer", {}
        arm = SimpleNamespace(watch=SimpleNamespace(install=None), sample=sample)
        with (patch.object(bench.shutil, "which", return_value="clang") as lookup,
              patch.object(bench.backend, "_link_reusing", link),
              patch.object(native_build, "link_tool_identity", return_value={}),
              patch.object(bench.backend.compiler_process, "run") as invoke):
            _, stats = bench.profile_save(arm, 1)
            stages = stats["stages"]
            self.assertEqual(stages["which"]["calls"], 1)
            self.assertEqual(stages["_link_reusing"]["calls"], 2)
            self.assertEqual(stages["link_driver"]["calls"], 1)
            self.assertEqual(stages["link_tool_identity"]["calls"], 1)
            self.assertEqual(stages["link_and_identity"]["trace_mode"], "unavailable")
            self.assertIsNone(stages["link_and_identity"]["overlap_ns"])
            invoke.side_effect = ValueError("driver failed")
            with self.assertRaisesRegex(ValueError, "driver failed"):
                bench.profile_save(arm, 2)
            self.assertIs(bench.backend.compiler_process.run, invoke)
            self.assertIs(bench.backend._link_reusing, link)
            self.assertIs(bench.shutil.which, lookup)

    def test_driver_and_identity_window_counts_overlap_once(self):
        def sample(number):
            bench.backend._link_reusing()
            native_build.link_tool_identity(["driver"], trace="trace")
            bench.build_facts.compiler_sha256()
            return "answer", {}
        arm = SimpleNamespace(watch=SimpleNamespace(install=None), sample=sample)

        def invoke():
            native_build.link_driver_trace(["driver"])

        with (patch.object(bench.backend, "_link_reusing", lambda: bench.backend.compiler_process.run()),
              patch.object(bench.backend.compiler_process, "run", invoke),
              patch.object(native_build, "link_driver_trace", return_value="trace"),
              patch.object(native_build, "link_tool_identity", return_value={}),
              patch.object(bench.build_facts, "compiler_sha256", return_value="digest"),
              patch.object(bench, "perf_counter_ns", side_effect=[1, 2, 4, 5, 9, 10, 11, 13, 14, 17])):
            _, stats = bench.profile_save(arm, 1)
        stages = stats["stages"]
        self.assertEqual(stages["link_driver"]["inclusive_ns"], 7)
        self.assertEqual(stages["link_driver_trace"]["inclusive_ns"], 1)
        self.assertEqual(stages["link_tool_identity"]["inclusive_ns"], 2)
        self.assertEqual(stages["link_and_identity"], {
            "calls": 1, "inclusive_ns": 11, "trace_mode": "parallel", "overlap_ns": 1,
            "driver_intervals_ns": [[0, 7]], "trace_intervals_ns": [[2, 3]], "identity_intervals_ns": [[9, 11]]})
        self.assertEqual(stages["compiler_sha256"], {"calls": 1, "inclusive_ns": 3})

    def test_serial_query_inside_identity_has_zero_overlap_and_includes_gap(self):
        def sample(number):
            bench.backend._link_reusing()
            native_build.link_tool_identity(["driver"], trace=None)
            return "answer", {}
        arm = SimpleNamespace(watch=SimpleNamespace(install=None), sample=sample)

        def identify(command, *, trace):
            self.assertIsNone(trace)
            return native_build.link_driver_trace(command)

        with (patch.object(bench.backend, "_link_reusing", lambda: bench.backend.compiler_process.run()),
              patch.object(bench.backend.compiler_process, "run", lambda: None),
              patch.object(native_build, "link_driver_trace", return_value="trace"),
              patch.object(native_build, "link_tool_identity", identify),
              patch.object(bench, "perf_counter_ns", side_effect=[1, 2, 5, 6, 9, 10, 16, 19])):
            _, stats = bench.profile_save(arm, 1)
        self.assertEqual(stats["stages"]["link_and_identity"], {
            "calls": 1, "inclusive_ns": 17, "trace_mode": "serial", "overlap_ns": 0,
            "driver_intervals_ns": [[0, 3]], "trace_intervals_ns": [[8, 14]], "identity_intervals_ns": [[7, 17]]})

    def test_parallel_scheduling_is_separate_from_observed_overlap(self):
        for traces, expected in (([(6, 10)], 0), ([(8, 12)], 2), ([(11, 18)], 4), ([(6, 25)], 6)):
            with self.subTest(traces=traces):
                window = bench._link_window([(10, 13), (16, 19)], traces, [(26, 30)], True)
                self.assertEqual(window["trace_mode"], "parallel")
                self.assertEqual(window["overlap_ns"], expected)

    def test_shared_and_foreign_saves_verify_both_clients_and_provider_receipts(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            changed, clients = [], []
            def provider(command, *, input, **options):
                self.assertEqual(command[0], "clang")
                Path(command[-1]).write_text(input)

            def save(arm, number, *, saved):
                source = arm.output.parent
                shared = source.name == "shared"
                changed.append((source.name, arm.output.name, tuple(path.name for path in saved)))
                body = (source / "main.crk").read_text()
                if shared:
                    self.assertIn("module.hpp", arm.artifacts)
                    self.assertIn("module_ctypes.py", arm.artifacts)
                    self.assertIn("scalar_adjust", arm.client[-2])
                    value = 42 if "+ 2" in body else 41
                else:
                    self.assertIn("module.imports.h", arm.artifacts)
                    self.assertEqual(arm.client, [arm.executable])
                    obj = source / "work.o"
                    value = 40 + ("c_work(41)" in body) + (2 if "+ 2" in obj.read_text() else 1)
                    arm.output.mkdir(exist_ok=True)
                    digest = "wrong" if stale and number == 2 else bench.digest_file(obj)
                    (arm.output / "module.native.json").write_text(json.dumps({"foreign_objects": [{"sha256": digest}]}))
                clients.append(value)
                stats = {"objects_reused": 2, "stages": {"link_driver": {"calls": 1}}}
                return bench.Snapshot({}, {}, (0, f"{value}\n".encode(), b""), ""), stats

            with (patch.object(bench.subprocess, "run", provider),
                  patch.object(bench, "profile_save", save),
                  patch.object(bench, "checked_facts", return_value={"inputs": {}, "outputs": {}})):
                stale = False
                evidence = bench.profile_linked(folder)
                self.assertEqual(clients, [41, 41, 41, 41, 42, 42, 41, 41, 42, 42, 43, 43])
                self.assertEqual(changed[2], ("shared", "incremental", ("main.crk",)))
                self.assertEqual(changed[8], ("foreign", "incremental", ("work.o",)))
                self.assertNotEqual(evidence["foreign_initial"]["foreign_object"], evidence["foreign_object"]["foreign_object"])
                self.assertEqual(evidence["foreign_object"]["foreign_object"], evidence["foreign_body"]["foreign_object"])
                original = {"profiled_linked": evidence}
                altered = json.loads(json.dumps(original))
                baseline = json.loads(json.dumps(original))
                self.assertEqual(len(bench.compare_linked(baseline, altered)), 12)
                altered["profiled_linked"]["foreign_object"]["foreign_object"] = "other"
                with self.assertRaisesRegex(ValueError, "workloads differ"):
                    bench.compare_linked(baseline, altered)
                del altered["profiled_linked"]["shared_comment"]
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    bench.compare_linked(baseline, altered)
                stale = True
                invalid = folder / "invalid"
                invalid.mkdir()
                with self.assertRaisesRegex(ValueError, "foreign receipt"):
                    bench.profile_linked(invalid)
