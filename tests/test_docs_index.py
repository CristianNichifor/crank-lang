"""docs/README.md lists every page of docs/."""
import os
import re
import unittest
from pathlib import Path

DOCS = Path(__file__).resolve().parents[1] / "docs"


def unlisted(index, pages):
    """The pages, as paths below docs/ with `/`, that have no list item of their own in the index."""
    listed = {os.path.normpath(target).replace(os.sep, "/")
              for target in re.findall(r"^- \[[^\n]*?\]\(([^)#\s]+)\)", index, re.M)}
    return sorted(set(pages) - listed)


class DocsIndexTests(unittest.TestCase):
    def test_every_page_is_listed(self):
        pages = [page.relative_to(DOCS).as_posix() for page in DOCS.rglob("*.md") if page != DOCS / "README.md"]
        self.assertGreater(len(pages), 100)
        self.assertEqual(unlisted((DOCS / "README.md").read_text(encoding="utf-8"), pages), [])

    def test_a_mention_in_a_sentence_is_not_a_listing(self):
        index = "See [a](a.md).\n\n- [b](b.md)\n- [`c`: x](d/c.md), more\n"
        self.assertEqual(unlisted(index, ["a.md", "b.md", "d/c.md"]), ["a.md"])


if __name__ == "__main__":
    unittest.main()
