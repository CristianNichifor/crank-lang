"""Extraction of documentation examples: fences, code spans and source lines.

These tests only parse text; nothing is written, compiled or run.
"""
import unittest

from crank_lang.tooling import doc_tests

PROGRAM = "fn main() {\n    print(1)\n}"


def extracted(text, file="manual.md"):
    return doc_tests._examples(file, list(enumerate(text.split("\n"), 1)))


class FenceTests(unittest.TestCase):
    def test_code_span_at_line_start_does_not_hide_the_next_example(self):
        found = extracted("```crank fmt``` rewrites the file.\n\n```crk test\n" + PROGRAM + "\n```\n")
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0].line, found[0].fence), (4, (3, 7)))
        self.assertEqual(found[0].source, PROGRAM + "\n")

    def test_code_span_line_is_not_a_fence(self):
        for line in ("```crank fmt``` rewrites the file.", "```` ``` ```` is a fence.", "```a`b"):
            self.assertIsNone(doc_tests._FENCE.match(line), line)

    def test_ordinary_fences_still_match(self):
        for line, run, info in (("```", "```", ""), ("```crk test", "```", "crk test"),
                                ("  ````  crk test no-run  ", "````", "crk test no-run"),
                                ("~~~", "~~~", ""), ("~~~~ text `quoted`", "~~~~", "text `quoted`")):
            match = doc_tests._FENCE.match(line)
            self.assertIsNotNone(match, line)
            self.assertEqual((match[1], match[2]), (run, info))

    def test_code_span_line_inside_a_block_stays_in_its_body(self):
        body = "// ```crk test``` is the marker\n```not a closing fence``` here\n" + PROGRAM
        found = extracted("```crk test\n" + body + "\n```\n")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].source, body + "\n")
        self.assertEqual(found[0].fence, (1, 7))

    def test_example_shown_inside_a_longer_fence_is_not_extracted(self):
        shown = "````markdown\n```crk test\n" + PROGRAM + "\n```\n````\n"
        found = extracted(shown + "\n```crk test\n" + PROGRAM + "\n```\n")
        self.assertEqual([(example.line, example.fence) for example in found], [(10, (9, 13))])

    def test_tilde_block_holds_backtick_fences(self):
        found = extracted("~~~text\n```crk test\n" + PROGRAM + "\n```\n~~~\n\n~~~crk test\n" + PROGRAM + "\n~~~\n")
        self.assertEqual([(example.line, example.fence) for example in found], [(10, (9, 13))])


class LocationTests(unittest.TestCase):
    def test_every_example_keeps_its_own_line_after_code_span_lines(self):
        parts, expected = [], []
        for number in range(40):
            parts.append(f"```step {number}``` comes first.\n\n```crk test\n" + PROGRAM + "\n```\n\n```text\n1\n```\n")
            expected.append(4 + 12 * number)  # eleven lines and the blank one that joins the parts
        found = extracted("\n".join(parts))
        self.assertEqual([example.line for example in found], expected)
        self.assertEqual({example.expected for example in found}, {"1"})
        self.assertEqual([example.fence for example in found], [(line - 1, line + 3) for line in expected])

    def test_unknown_option_names_the_fence_line_after_a_code_span_line(self):
        with self.assertRaises(ValueError) as raised:
            extracted("```crank test``` runs it.\n\n```crk test once\n" + PROGRAM + "\n```\n")
        self.assertIn("manual.md:3: unknown example option 'once'", str(raised.exception))

    def test_doc_comment_lines_keep_their_source_numbers(self):
        comment = ["```crank fmt``` is run first.", "", "```crk test no-run", "fn twice(n: u32) -> u32 {", "    return n * 2", "}", "```"]
        found = doc_tests._examples("lib.crk", [(120 + offset, text) for offset, text in enumerate(comment)])
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0].line, found[0].fence, found[0].run), (123, (122, 126), False))

    def test_files_of_one_example_keep_document_lines(self):
        text = ("```helper``` and the program follow.\n\n```crk test\n// file: helper.crk\npub fn one() -> u32 {\n    return 1\n}\n"
                "// file: main.crk\nimport helper.{one}\n\nfn main() {\n    print(one())\n}\n```\n")
        found = extracted(text)
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0].name, found[0].line), ("main.crk", 9))
        (name, other), = found[0].others
        self.assertEqual(name, "helper.crk")
        self.assertEqual(other.split("\n").index("pub fn one() -> u32 {") + 1, 5)


if __name__ == "__main__":
    unittest.main()
