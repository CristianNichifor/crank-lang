"""The bounded worker must match Python binding identities, types and first errors."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.checks import selfhost_semantics as semantics


class SemanticComparisonTests(unittest.TestCase):
    def test_inference_and_separate_bindings_use_utf8_byte_offsets(self):
        source = ("// π🙂\r\nfn one(p:i32) -> i32 { let n = p return n }\n"
                  "fn two(p:i32) -> i32 { let n:i32 = p return n }")
        data = source.encode()
        facts, rows = [], []
        for start in (data.index(b"fn one"), data.index(b"fn two")):
            parameter = data.index(b"p:", start)
            local = data.index(b"let n", start) + 4
            argument = data.index(b"= p", start) + 2
            result = data.index(b"return n", start) + 7
            for use, declaration in ((argument, parameter), (result, local)):
                rows.append(f"{use} {use + 1} {declaration} {declaration + 1} i32")
                facts.append(dict(use=[use, use + 1], declaration=[declaration, declaration + 1], type="i32"))
        self.assertEqual(semantics.reference(source), dict(uses=facts))

        def reply(items):
            return ("OK " + str(len(items)) + "\n" + "\n".join(items)).encode()

        self.assertEqual(semantics.compare(source, reply(rows))["status"], "match")
        for changed in (rows[:-1], rows[::-1], rows + rows[:1], [rows[0].replace("i32", "u32"), *rows[1:]],
                        [*rows[:3], " ".join(rows[3].split()[:2] + rows[1].split()[2:])]):
            with self.subTest(rows=changed):
                self.assertEqual(semantics.compare(source, reply(changed))["status"], "mismatch")

    def test_first_unresolved_use_and_error_location(self):
        source = "// é\nfn f() -> i32 { let x = absent return other }"
        start = source.encode().index(b"absent")
        expected = dict(code="E101", span=[start, start + 6])
        self.assertEqual(semantics.reference(source), expected)
        error = f"ERR E101 {start} {start + 6}".encode()
        self.assertEqual(semantics.compare(source, error)["status"], "diagnostic_match")
        for bad in (b"OK 0", error.replace(b"E101", b"E103"), f"ERR E101 {start-1} {start+5}".encode(),
                    error + b"\nOK 0"):
            self.assertEqual(semantics.compare(source, bad)["status"], "mismatch")

    def test_malformed_replies_never_pass_for_an_empty_use_list(self):
        source = "fn f() -> i32 { return 1 }"
        self.assertEqual(semantics.compare(source, b"OK 0\n")["status"], "match")
        for output in (b"", b" ", b"OK", b"OK -0", b"OK 1", b"OK 0\n1 2 3 4 i32", b"OK 1\n1 2 3 4",
                       f"UNSUPPORTED {len(source)} {len(source)}".encode(), b"UNSUPPORTED 0 1", b"UNSUPPORTED -1 0", b"ERR E101 0", b"\xff"):
            with self.subTest(output=output):
                self.assertEqual(semantics.compare(source, output)["status"], "mismatch")

    def test_only_explicitly_pinned_refusals_are_allowed(self):
        with tempfile.TemporaryDirectory() as work, patch.object(semantics, "ROOT", Path(work)):
            (Path(work) / "sample.crk").write_bytes(b"fn f() -> i32 { return 1 }")
            with patch.object(semantics, "run_driver", side_effect=lambda exe, data, check: check(b"UNSUPPORTED 0 2")):
                pinned = semantics.inventory("driver", {"sample.crk": "unsupported"})
                self.assertEqual(pinned["counts"], {"unsupported": 1})
                self.assertEqual(pinned["errors"], [])
                self.assertTrue(semantics.inventory("driver", {"sample.crk": "match"})["errors"])
                self.assertTrue(semantics.inventory("driver", {"sample.crk": "E101"})["errors"])
