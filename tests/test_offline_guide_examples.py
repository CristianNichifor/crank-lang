"""The offline guide names common mistakes with forms the quick reference documents."""
import re
import unittest
from unittest.mock import patch

from crank_lang.tooling import offline_guide as guide


HEADING = "## Avoid common mistakes"
# Each form the section recommends or warns against, as the quick reference writes it.
DOCUMENTED_FORMS = (
    "first(view(table))",
    "first(i32, table)",
    "mut []T",
    'bytes.starts_with(view(word), "a")',
    "match view(b)",
    "return move out",
    "field: move value",
    'fail "text"',
    "catch fail",
    "bytes.split_once",
)


class GuideCommonMistakesTests(unittest.TestCase):
    def render(self, *, skill=False):
        with patch.object(guide, "revision", lambda root: ("a" * 64, None)):
            return guide.render(skill=skill)

    def section(self):
        return self.render().split(HEADING + "\n", 1)[1].split("\n## ", 1)[0]

    def test_section_sits_between_the_table_and_the_example(self):
        text = self.render()
        self.assertEqual(text.count(HEADING), 1)
        table, mistakes, example = (text.index(mark) for mark in
                                    ("## Translate Rust or C", HEADING, "## Try a complete file"))
        self.assertLess(table, mistakes)
        self.assertLess(mistakes, example)
        bullets = [line for line in self.section().splitlines() if line.startswith("- ")]
        self.assertEqual(len(bullets), 5)
        for topic in ("generic `[]T`", "`str` variable", "Move an owner", "error type", "bytes.split_once"):
            self.assertEqual(sum(topic in line for line in bullets), 1, topic)

    def test_documented_promises_still_hold(self):
        text = self.render()
        self.assertLess(len(self.render(skill=True).encode()), 4000)
        self.assertEqual(len([line for line in text.splitlines() if line.startswith("| ")]), 12)
        self.assertEqual([line[0] for line in text.splitlines() if line[1:3] == ". "], list("123456"))
        # The printed example stays the only fenced block, so it is the one that gets run.
        self.assertEqual(text.count("```crk\n"), 1)
        self.assertEqual(text.count("```"), 2)
        self.assertNotIn("```", self.section())
        self.assertTrue(all(len(line) <= 80 for line in self.section().splitlines()))

    def test_forms_match_the_quick_reference(self):
        section = self.section()
        reference = (guide.ROOT / "docs/reference/agent-quick-reference.md").read_text(encoding="utf-8")
        for form in DOCUMENTED_FORMS:
            self.assertIn(form, section)
            self.assertIn(form, reference)
        # Every inline code span closes on its own line.
        for line in section.splitlines():
            self.assertEqual(line.count("`") % 2, 0, line)

    def test_byte_helpers_keep_the_described_signatures(self):
        source = (guide.ROOT / "core/bytes.crk").read_text(encoding="utf-8")
        self.assertRegex(source, r"fn split_once\(data: \[\]u8, separator: u8\) -> option\.Option\(SplitPair\)")
        self.assertRegex(source, r"fn starts_with\(data: \[\]u8, prefix: \[\]u8\) -> bool")
        pair = re.search(r"type SplitPair \{([^}]*)\}", source)
        self.assertIsNotNone(pair)
        for field in ("left", "right"):
            self.assertRegex(pair.group(1), rf"\b{field}: \[\]u8")


if __name__ == "__main__":
    unittest.main()
