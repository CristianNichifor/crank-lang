"""Interleaved linked saves using stubbed native clients and object producers."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from tools.bench import benchmark_build_watch as bench, watch_pairs as pairs


class LinkedSaveTests(unittest.TestCase):
    def trial(self, folder, count=6):
        boundaries = []
        seen = []

        def provider(obj, delta):
            obj.write_bytes(bytes([delta]))

        def sample(arm, number, edit=None, *, saved=()):
            self.assertTrue(arm.record_launch)
            source = arm.output.parent
            case = source.name
            entry, obj = source / "main.crk", source / "work.o"
            seen.append((number, case, arm.output.name))
            if number == 1:
                self.assertEqual((edit, saved), (None, ()))
            elif case == "foreign_object":
                self.assertEqual((edit, saved), (None, (obj,)))
            else:
                self.assertEqual(edit[0], entry)
                self.assertFalse(saved)
                entry.write_bytes(edit[1].encode())
            body = entry.read_text(encoding="utf-8")
            if case.startswith("shared"):
                self.assertIn("scalar_adjust", arm.client[-2])
                expected = 40 + int(body.split("+ ")[1].split()[0])
            else:
                self.assertEqual(arm.client, [arm.executable])
                expected = int(body.split("print(c_work(")[1].split(")")[0]) + obj.read_bytes()[0]
                arm.output.mkdir(exist_ok=True)
                (arm.output / "module.native.json").write_text(json.dumps(
                    {"foreign_objects": [{"sha256": bench.digest_file(obj)}]}))
            return (bench.Snapshot({}, {}, (0, f"{expected}\n".encode(), b""), ""),
                    dict(zip(bench.LINKED_CLOCKS, (10, 20, 30, 40), strict=True)))

        def facts(output, source, runtime, **options):
            return {"inputs": {"main.crk": bench.digest_file(source / "main.crk")},
                    "outputs": {options["image"]: "a" * 64}}

        with (patch.object(bench, "compile_provider", provider), patch.object(bench.Arm, "sample", sample),
              patch.object(bench, "checked_facts", facts), patch.object(bench, "profile_save") as profile):
            result = bench.linked_benchmark(folder, count, boundaries.append)
            profile.assert_not_called()
        self.assertEqual(boundaries, list(range(count + 2)))
        self.assertEqual(len(seen), 8 * (count + 1))
        self.assertEqual(seen[16:18], [(3, "shared_comment", "incremental"), (3, "shared_comment", "fresh")])
        return result

    def report(self):
        with tempfile.TemporaryDirectory() as folder:
            trial = self.trial(Path(folder))
        commits = {"base": "a" * 40, "candidate": "b" * 40, "control": "b" * 40}
        workers = {key: dict(deepcopy(trial), revision=rev) for key, rev in commits.items()}
        return dict(format=pairs.LINKED, machine="x86_64", python="3.14", clang="clang 18",
                    harness_sha256="c" * 64, workers=workers, commits=commits, orders=pairs.orders(6))

    def test_isolated_warm_histories_and_offline_replay(self):
        report = self.report()
        cases = report["workers"]["candidate"]["cases"]
        self.assertEqual([r["expected"] for r in cases["shared_comment"]], [41] * 6)
        for key in ("shared_body", "foreign_body", "foreign_object"):
            self.assertEqual([r["expected"] for r in cases[key]], list(range(42, 48)))
        for row in cases["foreign_object"]:
            row["incremental"]["save_to_launch_ms"] = 36
        with tempfile.TemporaryDirectory() as folder, patch.object(pairs, "measure") as measure:
            path = Path(folder) / "linked-pairs.json"
            path.write_text(json.dumps(report), encoding="utf-8")
            with redirect_stdout(StringIO()) as out:
                pairs.main(["--read", str(path)])
            measure.assert_not_called()
        self.assertIn("foreign_object / incremental | save_to_launch_ms | 30.00 | 36.00 | 30.00 | 1.200", out.getvalue())
        self.assertIn("shared_comment / fresh | save_to_running_ms | 40.00", out.getvalue())
        self.assertNotIn("Separate attribution", out.getvalue())

    def test_reject_stale_milestones_sources_or_provider(self):
        valid = self.report()
        for alter in (
            lambda w: w.update(revision="a" * 40),
            lambda w: w.update(parity_comparisons=6),
            lambda w: w["cases"].pop("shared_body"),
            lambda w: w["cases"]["foreign_object"].pop(),
            lambda w: w["cases"]["foreign_object"][1].update(foreign_object="c" * 64),
            lambda w: w["cases"]["shared_body"][1]["inputs"].update({"main.crk": "a" * 64}),
            lambda w: w["cases"]["foreign_body"][2]["fresh"].update(save_to_launch_ms=19),
            lambda w: w["cases"]["shared_comment"][3]["incremental"].update(stages={}),
            lambda w: w["cases"]["foreign_body"][4].update(order=list(bench.ARMS[::-1])),
            lambda w: w["cases"]["foreign_object"][5].update(expected=42),
        ):
            report = deepcopy(valid)
            alter(report["workers"]["control"])
            with self.subTest(alter=alter), self.assertRaises(ValueError):
                pairs.describe(report)

    def test_launch_is_distinct_from_publication_and_verified_exit(self):
        client = MagicMock(returncode=0)
        client.communicate.return_value = (b"41\n", b"")
        arm = SimpleNamespace(client=["program"], incremental=True, record_launch=True,
                              watch=SimpleNamespace(used_incremental=True))
        with (patch.object(bench.subprocess, "Popen") as launch,
              patch.object(bench, "perf_counter_ns", side_effect=[10, 20, 40])):
            launch.return_value.__enter__.return_value = client
            bench.Arm.publish(arm, 1, [], [], 0, "", "")
        self.assertEqual((arm.published, arm.launched, arm.ran), (10, 20, 40))
        self.assertEqual(arm.process.stdout, b"41\n")
        client.communicate.side_effect = [subprocess.TimeoutExpired("program", 30), (b"", b"")]
        with patch.object(bench.subprocess, "Popen") as launch, self.assertRaises(subprocess.TimeoutExpired):
            launch.return_value.__enter__.return_value = client
            bench.Arm.publish(arm, 2, [], [], 0, "", "")
        client.kill.assert_called_once_with()

    def test_workflow_and_isolated_process_request_linked_run(self):
        path = bench.ROOT / ".github/workflows/watch-editor-evidence.yml"
        text = path.read_text(encoding="utf-8")
        self.assertIn("if: inputs.watch_pairs || inputs.linked_saves", text)
        self.assertIn("watch_pairs.py --linked --base", text)
        self.assertIn('out/linked-pairs.json', text)
        with patch.object(pairs.subprocess, "Popen") as spawn, patch.object(pairs, "receive", return_value=0):
            proc = spawn.return_value.__enter__.return_value
            proc.wait.return_value = 0
            with pairs.process(Path("."), Path("isolated"), 6, linked=True):
                pass
            self.assertIn("--linked", spawn.call_args.args[0])
