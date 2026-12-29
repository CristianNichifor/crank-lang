"""Hosted link recovery checks without invoking a compiler or executable."""
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.bench import benchmark_build_watch as bench


class LinkRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.entry = self.root / "main.crk"
        self.output = self.root / "out"
        cache = self.output / ".native-cache"
        cache.mkdir(parents=True)
        self.receipts = [self.output / "build.json", cache / "build.json", cache / "object.json",
                         cache / "link-program.json"]
        for path in self.receipts:
            path.write_bytes(b"old")
        self.process = SimpleNamespace(returncode=0, stdout=b"old answer", stderr=b"")

    def rejected(self, incremental, *, damaged=None, wrong_arm=False, skip_link=False):
        arm = bench.Arm(self.entry, self.output, incremental=incremental, facts=True)
        arm.process = self.process
        command = ["clang", "input.o", "-o", "program"]
        missing = str(self.root / bench.MISSING_INPUT)
        error = f"ld: cannot open {missing}"

        def run_round(number, changed):
            self.assertEqual(changed, {str(self.entry)})
            arm.watch.used_incremental = incremental != wrong_arm
            if not skip_link:
                with self.assertRaises(subprocess.CalledProcessError):
                    bench.backend._link_reusing(command, self.output, reusable=True)
            if damaged:
                damaged.write_bytes(b"unexpected change")
            arm.watch.publish(number, [], 1, 1, "", error)

        failure = subprocess.CalledProcessError(1, command, stderr=error)
        with (patch.object(bench.backend, "_link_reusing", side_effect=failure) as link,
              patch.object(arm.watch, "round", side_effect=run_round),
              patch.object(bench.subprocess, "run", return_value=self.process) as execute):
            self.assertEqual(arm.reject_link(6, self.entry), (1, "", error))
            link.assert_called_once_with([*command, "-Xlinker", missing], self.output, reusable=True)
            self.assertIs(bench.backend._link_reusing, link)
            execute.assert_called_once_with([arm.executable], capture_output=True, timeout=30)

    def test_both_arms_require_linker_failure_and_the_prior_executable(self):
        for incremental in (False, True):
            self.rejected(incremental)
            for option in ("wrong_arm", "skip_link"):
                with self.subTest(incremental=incremental, option=option):
                    with self.assertRaisesRegex(ValueError, "missing linker input"):
                        self.rejected(incremental, **{option: True})

    def test_each_published_receipt_must_survive(self):
        for path in self.receipts:
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "object receipt"):
                self.rejected(True, damaged=path)

    def test_retry_uses_the_same_edited_input_then_restores_the_original(self):
        source = self.root / "bench"
        source.mkdir()
        entry, leaf = source / "main.crk", source / "worker0.crk"
        entry.write_text("import worker0.{score_0}\nfn main() { print(score_0()) }\n")
        leaf.write_text("export fn score_0() -> i32 {\n    let total: i32 = 10\n    return total\n}\n")
        original = entry.read_bytes(), leaf.read_bytes()
        work = SimpleNamespace(source=entry, expected=10)
        visited = []

        def observe(arm, number):
            visited.append((arm.incremental, number, entry.read_bytes(), leaf.read_bytes()))

        def reject_link(arm, number, changed):
            observe(arm, number)
            self.assertEqual(changed, entry)
            return 1, "", bench.MISSING_INPUT

        def sample(arm, number, *, saved):
            observe(arm, number)
            answer = {1: 10, 3: 17, 5: 17, 7: 18, 8: 10}[number]
            return bench.Snapshot({}, {}, (0, f"{answer}\n".encode(), b""), ""), {"objects_reused": 1}

        facts = dict(inputs={}, compiler_sha256="", target="", clang="", native_artifact="", optimize=False,
                     outputs=dict.fromkeys(bench.ARTIFACTS))
        with (patch.object(bench.Arm, "reject", return_value=(1, "", "error")),
              patch.object(bench.Arm, "reject_link", autospec=True, side_effect=reject_link),
              patch.object(bench.Arm, "sample", autospec=True, side_effect=sample),
              patch.object(bench, "checked_facts", return_value=facts)):
            report = bench.verify_recovery(self.root, work)
        self.assertTrue(report["link_rejected"]["publication_preserved"])
        self.assertIn("link_repaired", report)
        for incremental in (False, True):
            seen = {number: files for arm, number, *files in visited if arm == incremental}
            self.assertIn(b"score_0(7)", seen[5][0])
            self.assertIn(b"score_0(8)", seen[6][0])
            self.assertEqual(seen[6], seen[7])
            self.assertEqual(tuple(seen[8]), original)
