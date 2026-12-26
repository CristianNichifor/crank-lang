"""Reproduction uses fresh builds and compares evidence without replaying commands."""
from contextlib import redirect_stderr, redirect_stdout
import gc
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import crank
from crank_lang.backends.c.build_facts import BUILD_FACTS, FORMAT, check_reproduction
from crank_lang.backends.direct_wasm import direct_wasm
from crank_lang.backends.shared.build_files import digest_file
from tests.test_build_facts import FILES
from tests.test_c_exports import PIC


class ReproduceCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.output = self.root / "ordinary build"
        for name, text in FILES.items():
            (self.root / name).write_text(text)
        if gc.isenabled(): self.addCleanup(gc.enable)

    def cli(self, *options):
        arguments = ["crank", "build", str(self.root / "main.crk"), "-o", str(self.output), *options]
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", arguments), redirect_stdout(stdout), redirect_stderr(stderr):
            status = crank.main()
        return status, stdout.getvalue(), stderr.getvalue()

    def test_direct_repeat_is_isolated_and_opt_in(self):
        options = ("--target", "wasm", "--wasm-backend", "direct")
        with patch.object(direct_wasm, "build", wraps=direct_wasm.build) as build:
            status, _, error = self.cli(*options)
            self.assertEqual(status, 0, error)
            self.assertEqual(build.call_count, 1)
            self.assertFalse((self.output / BUILD_FACTS).exists())
            build.reset_mock()
            status, paths, error = self.cli(*options, "--reproduce-check")
            self.assertEqual(status, 0, error)
            first, second = build.call_args_list
            self.assertIsNot(first.args[0], second.args[0])
            self.assertNotEqual(Path(first.args[1]), Path(second.args[1]))
            self.assertFalse(Path(second.args[1]).exists())
            self.assertIn(str(self.output / BUILD_FACTS), paths.splitlines())
            self.assertTrue(all(Path(line).parent == self.output for line in paths.splitlines()))

    def test_emit_c_ignores_make_paths(self):
        status, _, error = self.cli("--emit", "c", "--reproduce-check")
        self.assertEqual(status, 0, error)
        self.assertTrue((self.output / "module.d").is_file())
        self.assertNotIn("module.d", json.loads((self.output / BUILD_FACTS).read_text())["outputs"])

    @unittest.skipUnless(shutil.which("clang"), "needs Clang")
    def test_a_program_with_c_code_repeats(self):
        (self.root / "main.crk").write_text('extern "C" fn twice(x: i32) -> i32;\nfn main() { unsafe { print(twice(4)) } }\n')
        (self.root / "twice.c").write_text("int twice(int x) { return 2 * x; }\n")
        library = self.root / "twice.o"
        subprocess.run(["clang", *PIC, "-g", "-c", str(self.root / "twice.c"), "-o", str(library)], check=True, timeout=60)
        status, _, error = self.cli("--target", "native", "--foreign-object", str(library), "--reproduce-check")
        self.assertEqual(status, 0, error)
        outputs = json.loads((self.output / BUILD_FACTS).read_text())["outputs"]
        self.assertIn("module.json", outputs)
        self.assertNotIn("module.native.json", outputs)
        # Check again with generated objects already present at the destination.
        first = (self.output / BUILD_FACTS).read_bytes()
        status, _, error = self.cli("--target", "native", "--foreign-object", str(library), "--reproduce-check")
        self.assertEqual(status, 0, error)
        self.assertEqual((self.output / BUILD_FACTS).read_bytes(), first)

    def test_edited_import_between_builds_fails_with_e817(self):
        original = direct_wasm.build

        def edit(*args, **kwargs):
            result = original(*args, **kwargs)
            (self.root / "part.crk").write_text(FILES["part.crk"] + "// edit\n")
            return result

        with patch.object(direct_wasm, "build", edit):
            status, paths, error = self.cli("--target", "wasm", "--wasm-backend", "direct", "--reproduce-check")
        self.assertEqual((status, paths), (1, ""))
        self.assertRegex(error, "E817: .*part.crk")

    def record(self, folder, data=b"abc", **changes):
        path = self.root / folder
        path.mkdir(exist_ok=True)
        output = path / "program"
        output.write_bytes(data)
        record = {"format": FORMAT, "compiler": "test", "compiler_sha256": "1" * 64,
                  "locked": True, "lock_sha256": "2" * 64, "target": "native", "host": "test",
                  "clang": {"version": "test"}, "compile": ["clang", "-O3"],
                  "inputs": {"main.crk": "3" * 64}, "outputs": {"program": digest_file(output)}, **changes}
        receipt = path / BUILD_FACTS
        receipt.write_text(json.dumps(record))
        return [receipt, output]

    def test_metadata_differences_even_with_identical_output(self):
        first = self.record("a")
        for field, value in (("locked", False), ("lock_sha256", "0" * 64), ("compiler_sha256", "4" * 64),
                             ("clang", {"version": "other"}), ("compile", ["other", "-O2"]), ("target", "wasm32")):
            with self.subTest(field=field), patch("subprocess.run") as run:
                second = self.record("b", **{field: value})
                with self.assertRaisesRegex(ValueError, "E817: .*" + field):
                    check_reproduction(first, second)
                run.assert_not_called()

    def test_missing_or_incomplete_facts_cannot_match(self):
        files = self.record("a")
        for artifacts in (files[1:], self.record("b", inputs={}), self.record("c", format="other")):
            with self.assertRaisesRegex(ValueError, "E817: .*build.json"):
                check_reproduction(artifacts, artifacts)

    def test_changed_artifact_missing_file_or_untrusted_name(self):
        first = self.record("a")
        second = self.record("b", b"xyz")
        with self.assertRaisesRegex(ValueError, "E817: .*program"):
            check_reproduction(first, second)
        second[1].write_bytes(b"abc")
        with self.assertRaisesRegex(ValueError, "E817: program differs from its digest"):
            check_reproduction(first, second)
        second[1].unlink()
        with self.assertRaisesRegex(ValueError, "E817: cannot read program"):
            check_reproduction(first, second)
        second = self.record("b", outputs={"../main.crk": "0" * 64})
        with self.assertRaisesRegex(ValueError, "E817: .*missing from build"):
            check_reproduction(first, second)
