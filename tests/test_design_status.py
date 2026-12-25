"""Every page of docs/design says first what it is: a proposal, built or in between."""
import re
import unittest
from pathlib import Path

DESIGN = Path(__file__).resolve().parents[1] / "docs" / "design"
STATUS = re.compile(r"Status: (proposal|partly built|built|parked|superseded)\.")
EVIDENCE = re.compile(r"#\d+|SPEC\.md|\]\(|`[\w/.]+\.(?:py|crk|h)`")


def faults(text):
    """What is wrong with the status block: line 3, an empty line, then its list."""
    lines = text.split("\n")
    match = STATUS.fullmatch(lines[2]) if len(lines) > 4 and not lines[1] else None
    if not match:
        return ["line 3 is not `Status: proposal|partly built|built|parked|superseded.`"]
    block = text.split("\n\n")[2]
    items = {}
    for item in re.split(r"^- ", block, flags=re.M)[1:]:
        name, _, rest = item.partition(": ")
        items[name] = rest
    needed = {"proposal": ["Not built"], "partly built": ["Built", "Not built"], "built": ["Built"],
              "parked": ["Not built"], "superseded": ["By"]}[match[1]]
    found = [f"`{match[1]}` needs an item `- {name}: `" for name in needed if not items.get(name, "").strip()]
    if "Built" in items and not EVIDENCE.search(items["Built"]):
        found.append("`Built` names no pull request, SPEC.md section, page or file")
    if "By" in needed and "](" not in items.get("By", ""):
        found.append("`By` links no page")
    return found


class DesignStatusTests(unittest.TestCase):
    def test_every_design_page_has_the_status_form(self):
        pages = sorted(DESIGN.glob("*.md"))
        self.assertTrue(pages)
        self.assertEqual({page.name: found for page in pages
                          if (found := faults(page.read_text(encoding="utf-8")))}, {})

    def test_the_form_refuses_what_it_should(self):
        page = "# Title\n\nStatus: {}\n\n{}\n\nText.\n"
        self.assertEqual(faults(page.format("partly built.", "- Built: a (#1).\n- Not built: b.")), [])
        for status, block in (("done.", "- Built: a (#1)."), ("built.", "- Built: a."), ("built.", "Text."),
                              ("partly built.", "- Built: a (#1)."), ("superseded.", "- By: another page.")):
            with self.subTest(status=status, block=block):
                self.assertTrue(faults(page.format(status, block)))


if __name__ == "__main__":
    unittest.main()
