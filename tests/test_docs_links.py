"""Every relative link in a Markdown file leads to a file or folder of the repository."""
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parent.parent
CODE = re.compile(r"^(```+|~~~+).*?^\1|(`+)(?!`).*?(?<!`)\2(?!`)", re.M | re.S)
SAMPLE = "applications/link_check/sample/"  # its links are broken on purpose
LINK = re.compile(r"\]\(<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\)|^\[[^\]]+\]:\s+(\S+)", re.M)


def relative_links(text):
    """Targets of inline and reference links outside code, without pages of other sites and places in the same file."""
    found = [inline or named for inline, named in LINK.findall(CODE.sub("", text))]
    return [target for target in found if not re.match(r"[a-z][a-z0-9+.-]*:|#", target, re.I)]


def broken(path, text):
    return [target for target in relative_links(text) if not (path.parent / re.split(r"[#?]", target)[0]).exists()]


class DocsLinksTests(unittest.TestCase):
    def test_every_relative_link_has_a_target(self):
        names = subprocess.run(["git", "ls-files", "-z", "*.md"], cwd=ROOT, check=True, capture_output=True, text=True).stdout
        paths = [ROOT / name for name in names.split("\0") if name and not name.startswith(SAMPLE)]
        texts = {path: path.read_text() for path in paths}
        self.assertGreater(sum(len(relative_links(text)) for text in texts.values()), 100)
        absent = [f"{path.relative_to(ROOT)}: {target}" for path, text in texts.items() for target in broken(path, text)]
        self.assertEqual(absent, [], "\n" + "\n".join(absent))

    def test_what_counts_as_a_link(self):
        text = ("[a](gone.md#part) [b](https://x.test/y) [c](#here) `[d](code.md)`\n"
                "```md\n[e](fence.md)\n```\n[f](<test_docs_links.py>)\n\n[g]: lost.md\n")
        self.assertEqual(relative_links(text), ["gone.md#part", "test_docs_links.py", "lost.md"])
        self.assertEqual(broken(Path(__file__), text), ["gone.md#part", "lost.md"])


if __name__ == "__main__":
    unittest.main()
