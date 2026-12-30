"""Native module source is materialized only when its unit is processed."""
import json
from pathlib import Path
import os
import platform
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build


class _Body(str):
    def __new__(cls, value, name, events):
        instance = super().__new__(cls, value)
        instance.name = name
        instance.events = events
        return instance

    def __radd__(self, prefix):
        self.events.append(("materialize", self.name))
        return prefix + str(self)


class NativeUnitMaterializationTests(unittest.TestCase):
    # One native job keeps the streaming schedule: each unit is compiled before
    # the next one is materialized.
    def setUp(self):
        jobs = patch.dict(os.environ, {"UNI_NATIVE_JOBS": "1"})
        jobs.start()
        self.addCleanup(jobs.stop)

    def test_split_translation_unit_key_matches_canonical_json(self):
        base = {"command": ["cc", "-I", "a,b"], "dependencies": [["α", "d" * 64]]}
        for prefix in ("", '#include "common.h"\n', 'end in a slash\\', '雪\t\x00'):
            key = native_build._unit_keys(base, prefix)
            for name, body in (("entry", ""), ('module:"\\', "\n\r\x00{}"), ("α", "💡" * 4096)):
                for prepend in (False, True):
                    with self.subTest(prefix=prefix, name=name, prepend=prepend):
                        source = prefix + body if prepend else body
                        expected = native_build.content_key({"base": base, "name": name, "source": source})
                        self.assertEqual(key(name, body, prepend), expected)

    def test_module_sources_materialize_in_compile_order_and_cache_exactly(self):
        events = []

        class Emitter:
            native_header = "/* header */\n"
            native_modules = {
                "zeta": _Body("int zeta(void) { return 2; }\n", "zeta", events),
                "alpha": _Body("int alpha(void) { return 1; }\n", "alpha", events),
            }
            native_entry = _Body("int main(void) { return alpha() + zeta() - 3; }\n", "entry", events)

        def fake_run(command, **kwargs):
            if "-c" in command:
                source_path = kwargs["cwd"] / command[command.index("-c") + 1]
                source = source_path.read_text()
                if "int main" in source:
                    events.append(("compile", "entry"))
                elif "int alpha" in source:
                    # The runtime and alpha units have been processed; zeta
                    # must not yet have been concatenated into another source.
                    self.assertNotIn(("materialize", "zeta"), events)
                    events.append(("compile", "alpha"))
                elif "zeta" in source:
                    events.append(("compile", "zeta"))
                else:
                    events.append(("compile", "runtime"))
                output_index = len(command) - 1 - command[::-1].index("-o")
                Path(command[output_index + 1]).write_bytes(b"object")
            return None

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            header_name = native_build.sha256(
                ("#ifdef UNI_NATIVE_RUNTIME\n"
                 "#define UNI_RUNTIME_STORAGE __attribute__((visibility(\"hidden\")))\n"
                 "#else\n#define UNI_RUNTIME_STORAGE extern __attribute__((visibility(\"hidden\")))\n"
                 "#define UNI_RUNTIME_INIT(...)\n#endif\n/* header */\n").encode()
            ).hexdigest() + ".h"
            include = f'#include "{header_name}"\n'
            with patch.object(native_build, "dependency_identity", return_value=[]), \
                    patch.object(native_build, "tool_identity", return_value={"tool": "test"}), \
                    patch.object(native_build, "run", side_effect=fake_run):
                emitter = Emitter()
                first = native_build.build_objects(emitter, output, ["cc", "-o", "program"])
                self.assertEqual(emitter.native_objects.reused, 0)
                self.assertEqual(emitter.native_objects.digests,
                                 {str(path): native_build.digest_file(path) for path in first})

                self.assertEqual(events, [
                    ("compile", "runtime"), ("materialize", "alpha"),
                    ("compile", "alpha"), ("materialize", "zeta"),
                    ("compile", "zeta"), ("materialize", "entry"), ("compile", "entry"),
                ])
                receipt = json.loads((output / ".native-cache" / "build.json").read_text())
                self.assertEqual([unit["module"] for unit in receipt["units"]],
                                 ["runtime", "module:alpha", "module:zeta", "entry"])
                expected_sources = [
                    "#define UNI_NATIVE_RUNTIME\n" + include,
                    include + "int alpha(void) { return 1; }\n",
                    include + "int zeta(void) { return 2; }\n",
                    include + "int main(void) { return alpha() + zeta() - 3; }\n",
                ]
                expected_command = ["cc", "-o", "program"]
                if platform.system() == "Windows":
                    expected_command.extend(["-mno-incremental-linker-compatible", "-ffile-compilation-dir=."])
                else:
                    expected_command.extend(["-fPIC", native_build.DEBUG_FOLDER])
                for unit, source in zip(receipt["units"], expected_sources):
                    name = native_build.content_key([unit["module"], source]) + ".c"
                    self.assertEqual((output / ".native-cache" / name).read_text(), source)
                    expected_key = native_build.content_key({
                        "base": {
                            "format": native_build.FORMAT,
                            "command": expected_command,
                            "tool": {"tool": "test"}, "link": {"options": []},
                            "dependencies": [],
                        },
                        "name": unit["module"], "source": source,
                    })
                    self.assertEqual(unit["key"], expected_key)
                events.clear()

                second = native_build.build_objects(emitter, output, ["cc", "-o", "program"])
                self.assertEqual(emitter.native_objects.command, tuple(expected_command))
                self.assertEqual(emitter.native_objects.reused, len(second))
                self.assertEqual(emitter.native_objects.digests,
                                 {str(path): native_build.digest_file(path) for path in second})

                self.assertEqual(first, second)
                self.assertEqual(events, [])  # No materialization or compiler calls on a warm build.
                receipt = json.loads((output / ".native-cache" / "build.json").read_text())
                self.assertEqual([unit["reused"] for unit in receipt["units"]], [True] * 4)

                # Still validate the object bytes before accepting a hit.
                Path(receipt["units"][2]["object"]).write_bytes(b"damage")
                native_build.build_objects(Emitter(), output, ["cc", "-o", "program"])
                self.assertEqual(events, [("materialize", "zeta"), ("compile", "zeta")])

    def test_earlier_compile_failure_does_not_materialize_later_module(self):
        events = []

        class Emitter:
            native_header = "/* header */\n"
            native_modules = {
                "alpha": _Body("int alpha(void) { return 1; }\n", "alpha", events),
                "zeta": _Body("int zeta(void) { return 2; }\n", "zeta", events),
            }
            native_entry = ""

        def fake_run(command, **kwargs):
            if "-c" not in command:
                return None
            output_index = len(command) - 1 - command[::-1].index("-o")
            Path(command[output_index + 1]).write_bytes(b"object")

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            with patch.object(native_build, "dependency_identity", return_value=[]), \
                    patch.object(native_build, "tool_identity", return_value={"tool": "test"}), \
                    patch.object(native_build, "run", side_effect=fake_run):
                native_build.build_objects(Emitter(), output, ["cc", "-o", "program"])
                cache = output / ".native-cache"
                previous_receipt = (cache / "build.json").read_bytes()
                events.clear()
                Emitter.native_modules["alpha"] = _Body(
                    "int alpha(void) { return 9; }\n", "alpha", events)
                failure = RuntimeError("synthetic compiler failure")

                def failing_run(command, **kwargs):
                    if "-c" in command and "int alpha" in (kwargs["cwd"] / command[command.index("-c") + 1]).read_text():
                        self.assertNotIn(("materialize", "zeta"), events)
                        events.append(("compile-failed", "alpha"))
                        raise failure
                    return fake_run(command, **kwargs)

                with patch.object(native_build, "run", side_effect=failing_run):
                    with self.assertRaisesRegex(RuntimeError, "synthetic compiler failure"):
                        native_build.build_objects(Emitter(), output, ["cc", "-o", "program"])
            self.assertEqual(events[-1], ("compile-failed", "alpha"))
            self.assertNotIn(("materialize", "zeta"), events)
            self.assertEqual((cache / "build.json").read_bytes(), previous_receipt)


if __name__ == "__main__":
    unittest.main()
