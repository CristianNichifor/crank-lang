"""--foreign-header reads the diagnostics of GCC as it reads those of Clang.

GCC quotes names as ‘name’ in a UTF-8 locale and words three errors differently. Before, a header with
"typedef struct { ... } Point;" was refused under GCC, and its mismatches came out as raw compiler text.
The compiler is replaced by recorded output here, so no C compiler runs.
"""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.frontend.c_interop import foreign_header_mismatches, run_foreign_header_probe
from crank_lang.frontend.frontend import Node, Ty


def point():
    fields = [Node("field", None, name, attrs={"type": Ty("i32")}) for name in ("x", "y")]
    return {"Point": Node("type", None, "Point", fields, {"c_layout": True})}


GCC_UNTAGGED = (
    "probe.c:5:23: error: invalid application of ‘sizeof’ to incomplete type ‘struct Point’\n"
    "probe.c:7:16: error: invalid use of undefined type ‘struct Point’\n")


class MismatchWording(unittest.TestCase):
    def test_gcc_and_clang_give_the_same_mismatches(self):
        cases = {
            "struct Point is not defined in the header": (
                "p.c:5:23: error: invalid application of 'sizeof' to an incomplete type 'struct Point'",
                "p.c:5:23: error: invalid application of ‘sizeof’ to incomplete type ‘struct Point’",
                "p.c:7:16: error: invalid use of undefined type ‘struct Point’"),
            "Point.z is not a field of the header's struct Point": (
                "p.c:7:40: error: no member named 'z' in 'struct Point'",
                "p.c:7:40: error: ‘struct Point’ has no member named ‘z’",
                "p.c:7:40: error: 'Point' has no member named 'z'"),
            "area is declared with a different signature in the header": (
                "p.c:9:5: error: conflicting types for 'area'",
                "p.c:9:5: error: conflicting types for ‘area’; have ‘int(struct Point)’"),
            "Point.y offset differs from the header": (
                "p.c:6:1: error: static assertion failed due to requirement '4 == 8': Point.y offset",
                "p.c:6:1: error: static assertion failed: \"Point.y offset\"",
                "p.c:6:1: error: static assertion failed: “Point.y offset”"),
            "Point size differs from the header": (
                "p.c:5:1: error: static assertion failed: \"Point size\"",),
        }
        for want, lines in cases.items():
            for line in lines:
                with self.subTest(line=line):
                    self.assertEqual(foreign_header_mismatches(line), [want])

    def test_notes_and_warnings_are_not_mismatches(self):
        text = ("p.c:3:1: warning: ‘struct Point’ declared inside parameter list\n"
                "p.c:2:8: note: previous declaration of ‘area’ with type ‘int(int)’\n")
        self.assertEqual(foreign_header_mismatches(text), [])

    def test_unknown_errors_keep_their_text(self):
        self.assertEqual(foreign_header_mismatches("p.c:1:1: error: expected ‘;’ before ‘}’ token"),
                         ["expected ';' before '}' token"])


class UntaggedRecordUnderGcc(unittest.TestCase):
    def probe(self, *results):
        """Run the probe against recorded compiler results; gives the sources that it compiled."""
        sources, pending = [], list(results)

        def run(command, **_):
            sources.append(Path(command[-1]).read_text())
            code, stderr = pending.pop(0)
            return subprocess.CompletedProcess(command, code, "", stderr)

        with tempfile.TemporaryDirectory() as folder, mock.patch("subprocess.run", run):
            try: run_foreign_header_probe("gcc", ["int32_t area(struct Point);"], point(), [], folder)
            finally: self.assertEqual(pending, [])
        return sources

    def test_typedef_only_struct_is_compared_under_its_typedef_name(self):
        first, second = self.probe((1, GCC_UNTAGGED), (0, ""))
        self.assertIn("sizeof(struct Point)", first)
        self.assertNotIn("struct Point", second)
        self.assertIn("int32_t area(Point);", second)

    def test_name_that_is_no_typedef_stays_not_defined(self):
        for stderr in ("probe.c:5:23: error: ‘Point’ undeclared here (not in a function)\n",
                       "probe.c:9:14: error: unknown type name ‘Point’\n"):
            with self.subTest(stderr=stderr), self.assertRaises(ValueError) as raised:
                self.probe((1, GCC_UNTAGGED), (1, stderr))
            self.assertIn("E213", str(raised.exception))
            self.assertIn("struct Point is not defined in the header", str(raised.exception))
            self.assertNotIn("undeclared", str(raised.exception))

    def test_layout_mismatch_of_a_typedef_struct_is_still_refused(self):
        with self.assertRaisesRegex(ValueError, "Point.y offset differs from the header"):
            self.probe((1, GCC_UNTAGGED), (1, "probe.c:6:1: error: static assertion failed: \"Point.y offset\"\n"))

    def test_tagged_mismatch_is_refused_without_a_second_compile(self):
        with self.assertRaisesRegex(ValueError, "area is declared with a different signature"):
            self.probe((1, "probe.c:9:9: error: conflicting types for ‘area’; have ‘int32_t(struct Point)’\n"))

    def test_struct_that_is_no_record_of_the_program_is_not_retried(self):
        with self.assertRaisesRegex(ValueError, "struct Other is not defined in the header"):
            self.probe((1, "probe.c:9:9: error: invalid use of undefined type ‘struct Other’\n"))


if __name__ == "__main__":
    unittest.main()
