"""Reproduce the exact SDK inputs with recorded Clang output and no compiler."""
from contextlib import redirect_stderr
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.tooling import bindgen


class BindgenProvenance(unittest.TestCase):
    def test_check_replays_escaped_project_headers_and_flags(self):
        def quoted(path):
            return path.as_posix().replace("$", "$$").replace("#", r"\#").replace(" ", r"\ ")

        with TemporaryDirectory() as work:
            folder = Path(work).resolve() / "SDK #3 $files"
            folder.mkdir()
            header = folder / "my library.h"
            include = folder / "api #1$.h"
            output = folder / "test bindings.crk"
            header.write_bytes(b'#include "api #1$.h"\n')
            include.write_bytes(b"/* original */\n")
            flags = ["-I", str(folder), '-DNAME="one two"', r"-IC:\Program Files\include"]
            rule = f"bindgen: {quoted(header)} \\\n {quoted(include)} {quoted(include)}\n"

            def run(command, **kwargs):
                if command == ["clang", "--version"]:
                    return CompletedProcess(command, 0, "Clang fixture\n")
                self.assertEqual(command, ["clang", "-MM", *flags, "-MT", "bindgen", "-x", "c", str(header)])
                return CompletedProcess(command, 0, rule)

            args = SimpleNamespace(header=str(header), check=None, output=str(output),
                                   clang="clang", clang_flag=flags, match=".")
            with (patch.object(bindgen.subprocess, "run", run),
                  patch.object(bindgen, "_target", return_value=("x86_64-linux-gnu", False, False)),
                  patch.object(bindgen, "clang_tree", return_value={}) as tree,
                  patch.object(bindgen, "constants", return_value=([], []))):
                self.assertEqual(bindgen.main(args), 0)
                text = output.read_text()
                self.assertEqual(text.count("// includes:"), 1)
                self.assertIn(f"// includes: {include.name} sha256 {sha256(include.read_bytes()).hexdigest()}", text)
                self.assertIn("// flags-json: " + json.dumps([*bindgen.CLANG_FLAGS, *flags]), text)
                args.header = args.clang_flag = args.output = None
                args.check = str(output)
                self.assertEqual(bindgen.main(args), 0)
                tree.assert_called_with(header, "clang", flags)
                include.write_bytes(b"/* updated */\n")
                with redirect_stderr(StringIO()) as stderr:
                    self.assertEqual(bindgen.main(args), 1)
                self.assertIn("E324", stderr.getvalue())
                self.assertEqual(output.read_text(), text)

    def test_plain_flags_keep_the_original_comment_and_backslashes(self):
        flags = [r"-IC:\SDK\include", '-DNAME="demo"']
        comment = "// flags: " + " ".join([*bindgen.CLANG_FLAGS, *flags])
        self.assertEqual(bindgen._flag_comment(flags), comment)
        self.assertEqual(bindgen._saved_flags({"flags": comment.removeprefix("// flags: ")}), flags)

    def test_unusable_flags_fail_before_running_clang(self):
        for saved in ("{", "null", '["wrong"]', json.dumps([*bindgen.CLANG_FLAGS, 1])):
            with self.subTest(saved=saved), self.assertRaisesRegex(bindgen.Unmapped, "flags-json"):
                bindgen._saved_flags({"flags-json": saved})

    def test_missing_dependency_rule_is_reported(self):
        with patch.object(bindgen.subprocess, "run", return_value=CompletedProcess([], 0, "")):
            with self.assertRaisesRegex(bindgen.Unmapped, "dependency rule"):
                bindgen.included("api.h", "clang", [])
