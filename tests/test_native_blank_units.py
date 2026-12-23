"""A module with a blank C body starts no compiler and changes no other unit."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build


def emitter(modules, entry="int main(void) { return 0; }\n"):
    class Emitter:
        native_header = "/* header */\n"
        native_modules = dict(modules)
        native_entry = entry
    return Emitter()


class BlankUnitTests(unittest.TestCase):
    code = {"alpha": "int alpha(void) { return 1; }\n", "gamma": "int gamma(void) { return 3; }\n"}

    def build(self, modules):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        compiled = []

        def run(command, **options):
            if "-c" in command:
                source = (Path(options["cwd"]) / command[command.index("-c") + 1]).read_text()
                compiled.append(source)
                # The command of the caller has an -o of its own; the object is the last one.
                Path(command[len(command) - command[::-1].index("-o")]).write_bytes(b"object:" + source.encode())

        with patch.dict(os.environ, {"UNI_NATIVE_JOBS": "1"}), \
                patch.object(native_build, "dependency_identity", return_value=[]), \
                patch.object(native_build, "tool_identity", return_value={"tool": "test"}), \
                patch.object(native_build, "run", side_effect=run):
            objects = native_build.build_objects(emitter(modules), directory.name, ["cc", "-o", "program"])
        units = json.loads((Path(directory.name) / ".native-cache" / "build.json").read_text())["units"]
        return compiled, [path.name for path in objects], units

    def test_blank_module_starts_no_compiler(self):
        for blank in ("", "\n", " \n\t\n"):
            with self.subTest(blank=blank):
                compiled, objects, units = self.build({**self.code, "beta": blank})
                self.assertEqual([unit["module"] for unit in units],
                                 ["runtime", "module:alpha", "module:gamma", "entry"])
                self.assertEqual(len(compiled), 4)
                self.assertEqual(len(objects), 4)

    def test_other_units_keep_their_objects(self):
        _, with_blank, _ = self.build({**self.code, "beta": "\n"})
        _, without, _ = self.build(self.code)
        self.assertEqual(with_blank, without)

    def test_directive_or_declaration_is_still_compiled(self):
        # Only whitespace is blank: a line directive or a declaration may matter to the compiler.
        for body in ('#line 1 "beta.crk"\n', "extern int beta;\n", "/* beta */\n"):
            with self.subTest(body=body):
                compiled, objects, units = self.build({**self.code, "beta": body})
                self.assertIn("module:beta", [unit["module"] for unit in units])
                self.assertEqual(len(compiled), 5)
                self.assertTrue(any(source.endswith(body) for source in compiled))


if __name__ == "__main__":
    unittest.main()
