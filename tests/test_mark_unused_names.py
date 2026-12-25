"""mark_unused_names returns the text of the two scans it replaces, and scans only where a name occurs once."""
import collections
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.backends.c import backend
from crank_lang.backends.c.backend import CBackend, mark_unused_names
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

UNUSED_LOCAL = re.compile(r"^(\s+)(?=[A-Za-z_][\w ]*\**\s*\b(u_\w+) = )", re.M)
UNUSED_PARAMETER = re.compile(r"\b(arg_\w+)(?=[,)])")
IDENTIFIER = re.compile(r"[A-Za-z_]\w*")


def reference(body):
    """Both scans over every body, as the function ran them before it skipped any."""
    counts = collections.Counter(IDENTIFIER.findall(body))
    def local(match):
        return match.group(1) + ("__attribute__((unused)) " if counts[match.group(2)] == 1 else "")
    body = UNUSED_LOCAL.sub(local, body)
    signature, newline, rest = body.partition("\n")
    signature = UNUSED_PARAMETER.sub(
        lambda m: m.group(1) + (" __attribute__((unused))" if counts[m.group(1)] == 1 else ""), signature)
    return signature + newline + rest


def function(lines, parameters="int32_t arg_a"):
    return f"static int32_t u_f({parameters}) {{\n" + "".join(f"    {line}\n" for line in lines) + "}"


MANY = [f"u_called_{index}();" for index in range(backend.UNUSED_LOCAL_PROBES + 3)]
BODIES = {
    "nothing occurs once": function(["int32_t u_x = arg_a;", "return u_x + u_f(arg_a);"]),
    "unused local": function(["int32_t u_x = 1;", "return arg_a;"]),
    "unused pointer local": function(["uint8_t *u_p = 0;", "unsigned long long  u_wide = 2;", "return arg_a;"]),
    "unused parameters": function(["return 0;"], "int32_t arg_a, uni_slice arg_b"),
    "unused local and parameter": function(["int32_t u_x = 1;", "return 0;"]),
    "one call is not a declaration": function(["u_other(arg_a);", "return arg_a;"]),
    "one assignment is not a declaration": function(["u_x = 1;", "return arg_a;"]),
    "a longer name ends the same way": function(["int32_t menu_x = 1;", "u_x();", "return arg_a + menu_x;"]),
    "a longer name starts the same way": function(["int32_t u_x = 1;", "return u_xy + arg_a;"]),
    "a name after digits": function(["int32_t u_x = 1;", "return 0u_x + arg_a;"]),
    "blank lines before a declaration": function(["", "", "int32_t u_x = 1;", "\t int32_t u_y = u_y;"]),
    "nested blocks": function(["if (arg_a) {", "    int32_t u_in = 1;", "    { int32_t u_deep = 2; }", "}", "return 0;"]),
    "a thunk before the header": "static void thunk(void *arg_env) { u_g(arg_env); }\n" + function(["int32_t u_x = 1;"]),
    "an unused thunk parameter": "static void thunk(void *arg_env) {}\n" + function(["return 0;"]),
    "one line": "int32_t u_f(int32_t arg_a);",
    "leading space": "  int32_t u_x = 1;\n    int32_t u_y = 2;",
    "no newline at the end of a declaration": "f(int arg_a) {\n    int32_t u_x = 1;",
    "empty": "",
    "many single calls": function(MANY + ["return arg_a;"]),
    "many single calls and an unused local": function(MANY + ["int32_t u_x = 1;", "return arg_a;"]),
    "a string that names a local": function(['uni_print("u_x = ");', "int32_t u_x = 1;", "return arg_a;"]),
    "a letter outside ASCII": function(["int32_t u_caf\u00e9 = 1;", "int32_t \u00e9u_x = 2;", "return arg_a;"]),
}

PROGRAM = """type Pair { left: i32, right: i32 }

fn ignored(first: i32, second: i32, pair: Pair) -> i32 {
    let unused = first + 1
    let kept = pair.left
    return kept
}

fn total(values: []i32, skip: i32) -> i32 {
    mut sum = 0
    for value in values { sum += value }
    return sum
}

fn main() {
    let values = [3]i32 { 1, 2, 3 }
    let pair = Pair { left: 4, right: 5 }
    print(total(view(values), 0) + ignored(1, 2, pair))
}
"""


class Scans:
    """Stands for a compiled pattern and counts its whole-text substitutions."""
    def __init__(self, pattern):
        self.pattern, self.calls = pattern, 0

    def sub(self, replacement, text):
        self.calls += 1
        return self.pattern.sub(replacement, text)


def scans(body):
    local, parameter = Scans(backend.UNUSED_LOCAL), Scans(backend.UNUSED_PARAMETER)
    with mock.patch.object(backend, "UNUSED_LOCAL", local), mock.patch.object(backend, "UNUSED_PARAMETER", parameter):
        marked = mark_unused_names(body)
    return marked, local.calls, parameter.calls


class MarkUnusedNames(unittest.TestCase):
    def test_the_patterns_are_the_ones_the_reference_uses(self):
        self.assertEqual((backend.UNUSED_LOCAL.pattern, backend.UNUSED_LOCAL.flags), (UNUSED_LOCAL.pattern, UNUSED_LOCAL.flags))
        self.assertEqual(backend.UNUSED_PARAMETER.pattern, UNUSED_PARAMETER.pattern)
        self.assertEqual(backend.IDENTIFIER.pattern, IDENTIFIER.pattern)

    def test_every_body_reads_as_both_scans_leave_it(self):
        for name, body in BODIES.items():
            with self.subTest(name):
                self.assertEqual(mark_unused_names(body), reference(body))

    def test_the_marks_themselves(self):
        self.assertEqual(mark_unused_names(BODIES["unused local and parameter"]),
                         "static int32_t u_f(int32_t arg_a __attribute__((unused))) {\n"
                         "    __attribute__((unused)) int32_t u_x = 1;\n    return 0;\n}")
        self.assertEqual(mark_unused_names(BODIES["nothing occurs once"]), BODIES["nothing occurs once"])
        self.assertIn("__attribute__((unused)) int32_t u_x = 1;", mark_unused_names(BODIES["many single calls and an unused local"]))

    def test_a_body_is_scanned_only_for_a_name_that_occurs_once(self):
        expected = {
            "nothing occurs once": (0, 0),
            "one call is not a declaration": (0, 0),
            # The probe reads text, not names: it may scan where nothing is marked, never the reverse.
            "a longer name ends the same way": (1, 0),
            "unused local": (1, 0),
            "unused parameters": (0, 1),
            "unused local and parameter": (1, 1),
            "one assignment is not a declaration": (1, 0),
            "many single calls": (1, 0),
            "empty": (0, 0),
        }
        for name, counts in expected.items():
            with self.subTest(name):
                marked, local, parameter = scans(BODIES[name])
                self.assertEqual((local, parameter), counts)
                self.assertEqual(marked, reference(BODIES[name]))

    def test_the_probe_limit_only_chooses_how_a_body_is_scanned(self):
        for limit in (0, 1, 2, 10_000):
            with mock.patch.object(backend, "UNUSED_LOCAL_PROBES", limit):
                for name, body in BODIES.items():
                    with self.subTest(limit=limit, body=name):
                        self.assertEqual(mark_unused_names(body), reference(body))

    def test_emitted_c_is_the_c_of_both_scans(self):
        def bundle():
            emitter = CBackend(lower(compile_path(path)[1]))
            source, _ = emitter.generate()
            return source, emitter.native_header, emitter.native_modules, emitter.native_entry
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(PROGRAM)
            self.assertFalse(compile_path(path)[2])
            emitted = bundle()
            with mock.patch.object(backend, "mark_unused_names", reference):
                expected = bundle()
        self.assertEqual(emitted, expected)
        self.assertIn("__attribute__((unused))", emitted[0].split("/* Generated", 1)[-1])


if __name__ == "__main__":
    unittest.main()
