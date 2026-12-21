"""The opt-in checked documentation phase and its evidence."""
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class VerifyDocsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.source = self.folder / "api.crk"
        self.output = self.folder / "receipt"

    def verify(self, *paths):
        command = [sys.executable, ROOT / "crank", "verify", "--phase", "docs", "--output-dir", self.output]
        for path in paths or (self.source,):
            command.extend(["--checked-docs", path])
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertTrue((self.output / "checked-docs.json").is_file(), completed.stdout + completed.stderr)
        report = json.loads((self.output / "checked-docs.json").read_text(encoding="utf-8"))
        return completed, report

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "requires compiled doc engines")
    def test_runs_checked_ids_once_and_preserves_no_run(self):
        self.source.write_text(
            '/// ```crk test\n'
            '/// fn main() { print(42) } // output: 42\n'
            '/// ```\n'
            '/// ```crk test no-run\n'
            '/// test "would trap" { assert(false) }\n'
            '/// ```\n'
            '/// ```crk test\n'
            '/// test "addition" { assert_equal(39 + 3, 42) }\n'
            '/// ```\n'
            '/// ```crk\n'
            '/// an ordinary fragment is never compiled\n'
            '/// ```\n'
            'fn api() {}\n',
            encoding="utf-8",
        )
        completed, report = self.verify(self.folder, self.source, self.source)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual((report["passed"], report["total"]), (3, 3))
        first, second, third = report["examples"]
        common = {"file": self.source.resolve().as_posix(), "kind": "fn", "name": "api", "occurrence": 1}
        self.assertEqual(first["id"], {**common, "ordinal": 1})
        self.assertEqual(second["id"], {**common, "ordinal": 2})
        self.assertEqual(third["id"], {**common, "ordinal": 3})
        self.assertEqual((first["actions"], second["actions"], third["actions"]), (["run"], ["check"], ["test"]))

    def test_checked_tests_cannot_use_ungranted_clock_and_bad_output_fails(self):
        (self.folder / "crank.toml").write_text('[permissions]\nproject = ["clock", "output"]\n')
        self.source.write_text(
            '/// ```crk test\n'
            '/// test "clock" (host: Host) {\n'
            '///     let clock = time.monotonic(host)\n'
            '///     print(time.as_nanos(time.since_epoch(clock)))\n'
            '/// }\n'
            '/// ```\n'
            '/// ```crk test\n'
            '/// fn main() { print(42) } // output: 17\n'
            '/// ```\n'
            'fn api() {}\n',
            encoding="utf-8",
        )
        completed, report = self.verify()
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertFalse(report["ok"])
        self.assertEqual((report["passed"], report["total"]), (0, 2))
        first, second = report["examples"]
        self.assertIn("error[E410]", first["reason"])
        self.assertIn("uses clock", first["reason"])
        self.assertIn("output differs", second["reason"])

    def test_source_manifest_can_refuse_stdio(self):
        (self.folder / "crank.toml").write_text("[permissions]\nproject = []\n")
        self.source.write_text(
            '/// ```crk test\n'
            '/// fn main() { print(42) }\n'
            '/// ```\n'
            'fn api() {}\n',
            encoding="utf-8",
        )
        completed, report = self.verify()
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        example, = report["examples"]
        self.assertIn("error[E410]", example["reason"])
        self.assertIn("uses output", example["reason"])


    @unittest.skipUnless(all(shutil.which(tool) for tool in ("clang", "node", "wasm-ld")), "requires all doc engines")
    def test_mixed_example_runs_each_action_once_without_running_nested_prose(self):
        from crank import compile_path, evaluate
        from crank_lang.frontend.lockfile import lock_command
        from crank_lang.tooling import doc_tests

        library = self.folder / "library"
        library.mkdir()
        (library / "amount.crk").write_text('pub fn amount() -> i32 { return 7 }\n', encoding="utf-8")
        (self.folder / "crank.toml").write_text('[collections]\nprices = "library"\n', encoding="utf-8")
        self.source.write_text('''/// ~~~crk test
/// // file: local.crk
/// pub fn answer() -> i32 { return 35 }
/// // file: main.crk
/// import local.{answer}
/// import "prices:amount"
/// /// ```crk test
/// /// fn main() { assert(false) }
/// /// ```
/// fn helper() {}
/// fn
/// main() { print(answer() + amount.amount()) }
/// test
/// "both imports" { assert_equal(answer() + amount.amount(), 42) }
/// ~~~
/// ```text
/// 42
/// ```
fn api() {}
''', encoding="utf-8")
        self.assertEqual(lock_command(self.source, out=lambda _: None), 0)
        with patch.object(doc_tests, "_compiled", wraps=doc_tests._compiled) as child, \
                patch("crank.evaluate", wraps=evaluate) as interpreter:
            report = doc_tests.checked_report([self.folder, self.source, self.source], interpreter, compile_path, root=ROOT)
        self.assertTrue(report["ok"], report)
        example, = report["examples"]
        self.assertEqual(example["actions"], ["run", "test"])
        self.assertEqual([call.args[1] for call in interpreter.call_args_list], ["run", "test"])
        self.assertEqual([(call.args[1], call.args[3]) for call in child.call_args_list],
                         [(action, backend) for action in ("run", "test") for backend in doc_tests.BACKENDS[1:]])

        (library / "amount.crk").write_text('pub fn amount() -> i32 { return 8 }\n', encoding="utf-8")
        with patch.object(doc_tests, "_compiled") as child:
            stale = doc_tests.checked_report([self.source], evaluate, compile_path, root=ROOT)
        self.assertIn("E802", stale["examples"][0]["reason"])
        child.assert_not_called()

    def test_no_run_checks_wasm_modules_without_executing(self):
        from crank import compile_path, evaluate
        from crank_lang.tooling import doc_tests

        (self.folder / "target.native.crk").write_text('pub fn value() -> i32 { return 42 }\n', encoding="utf-8")
        (self.folder / "target.wasm.crk").write_text('pub fn value() -> i32 { return "bad" }\n', encoding="utf-8")
        self.source.write_text('''/// ```crk test no-run
/// import target.{value}
/// fn main() { assert(false) }
/// test "would trap" { assert(false) }
/// ```
fn api() {}
''', encoding="utf-8")
        with patch.object(doc_tests, "_compiled") as child, patch("crank.evaluate", wraps=evaluate) as interpreter:
            report = doc_tests.checked_report([self.source], interpreter, compile_path, root=ROOT)
        example, = report["examples"]
        self.assertIn("check failed [wasm]", example["reason"])
        self.assertIn(str((self.folder / "target.wasm.crk").resolve()), example["reason"])
        self.assertEqual(example["actions"], ["check"])
        interpreter.assert_not_called()
        child.assert_not_called()
        (self.folder / "target.wasm.crk").write_text('pub fn value() -> i32 { return 42 }\n', encoding="utf-8")
        with patch.object(doc_tests, "_compiled") as child, patch("crank.evaluate", wraps=evaluate) as interpreter, \
                patch("crank.compile_path", wraps=compile_path) as compile_example:
            report = doc_tests.checked_report([self.source], interpreter, compile_example, root=ROOT)
        self.assertTrue(report["ok"], report)
        self.assertEqual([call.kwargs["target"] for call in compile_example.call_args_list], ["native", "wasm"])
        interpreter.assert_not_called()
        child.assert_not_called()

    @unittest.skipUnless(all(shutil.which(tool) for tool in ("clang", "node", "wasm-ld")), "requires all doc engines")
    def test_input_fence_grants_read_and_output_compares_raw_writes(self):
        source = '''/// ```crk test
/// import "core:host"
/// import "core:io"
/// fn main(system: Host) -> io.Error!void {
///     with IO = host.stdio(system) {
///         mut heap = system_allocator()
///         let bytes = try io.read_all(mut heap)
///         try io.write_all("hello ")
///         try io.write_all(bytes)
///     }
/// }
/// ```
/// ```input
/// world
/// ```
/// ```text
/// hello world
/// ```
fn api() {}
'''
        self.source.write_text(source, encoding="utf-8")
        completed, report = self.verify()
        self.assertEqual(completed.returncode, 0, report)
        self.source.write_text(source.replace("/// ```input\n/// world\n/// ```\n", ""), encoding="utf-8")
        completed, report = self.verify()
        self.assertEqual(completed.returncode, 1, report)
        self.assertIn("uses input", report["examples"][0]["reason"])

    def test_docs_only_parallel_coordinator_matches_serial_receipt(self):
        from crank import evaluate
        from scripts.verify_parallel import run_parallel

        self.source.write_text('''/// ```crk test no-run
/// fn main() { assert(false) }
/// ```
/// ```crk test
/// fn main() { print(1) } // output: 2
/// ```
fn api() {}
''', encoding="utf-8")
        completed, serial = self.verify(self.folder, self.source)
        parallel = self.folder / "parallel"
        with patch("tools.checks.conformance.default_output_dir", return_value=parallel), \
                patch("scripts.verify_parallel.subprocess.Popen") as shard:
            status = run_parallel("docs", jobs=4, checked_docs=[self.folder, self.source],
                                  doc_evaluate=evaluate, stream=io.StringIO())
        self.assertEqual(status, completed.returncode)
        self.assertEqual(json.loads((parallel / "checked-docs.json").read_text(encoding="utf-8")), serial)
        shard.assert_not_called()
