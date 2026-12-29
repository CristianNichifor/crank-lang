"""applications/doc_site agrees with a model of it on this repository's docs and on random and damaged Markdown."""
from pathlib import Path
import html.parser
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from applications.doc_site import oracle  # noqa: E402
from check_wasi import wasi_command  # noqa: E402

APPLICATION = ROOT / "applications/doc_site"
PROGRAM = "program.exe" if sys.platform == "win32" else "program"
FAULT = re.compile(r"in/.*:\d+:\d+: .*")

STARTS = ["", "", "", "", "# ", "## ", "###### ", "> ", ">", "- ", "-", "* ", "+   ", "1. ", "2) ", "10. ", "    ", "  ", "\t", " \t", "```", "~~~ md x", "````",
          "---", "===", "***", "| a | b |", "|---|:-:|", "| - |", "a | b", "--|--:"]
PIECES = ["a", "b c", "Word", " ", "  ", "*", "**", "***", "_", "__", "`", "``", "[", "]", "![", "](", ")", "(", "<", ">", "&", "&amp;", "&#35;", "&#x0;",
          "\\", "\\*", "\\|", "|", "!", "\"", "'", "](a.md)", "](b.md#one)", "](../in/a.md \"t\")", "](deep/c.md#a-b)", "](#a)", "](<x y>)", "](https://x.test/?a=1&b)",
          "](javascript:alert(1))", "](file.txt)", "](deep)", "](../up.md)", "](../../up.md)", "](/abs)", "](a.md?q#a)", "](%61.md)", "](.)", "](mailto:a@b)",
          "<https://x.test/a_b>", "<a@b.test>", "<script>", "<JavaScript:x>", "\t", "é", "€", "“", "\u00a0", "😀", "Σ", "ς", "İ", "\u3000", "#", "-", "1.", "~", ":", ";", "\x01"]
BROKEN = [b"\xff", b"\xc3", b"\xe2\x82", b"\xf0\x9f\x98", b"\xed\xa0\x80", b"\0", b"\r", b"\r\n", b"\xf4\x90\x80\x80", b"\xc0\xaf"]


def crank(*arguments):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], cwd=ROOT, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", timeout=900)


def random_page(rng):
    lines = []
    for _ in range(rng.randint(1, 12)):
        start = "".join(rng.choice(STARTS) for _ in range(rng.choice([1, 1, 2, 3])))
        lines.append(start + "".join(rng.choice(PIECES) for _ in range(rng.choice([0, 1, 3, 8]))))
        if rng.random() < 0.2: lines.append(rng.choice(["", " ", ">", "  "]))
    raw = "\n".join(lines).encode()
    if rng.random() < 0.3:
        at = rng.randint(0, len(raw))
        raw = raw[:at] + rng.choice(BROKEN) + raw[at:]
    return raw + rng.choice([b"", b"\n", b"\n\n"])


def damaged(raw, rng):
    """A piece of a real page with parts cut out, doubled and moved."""
    start = rng.randrange(max(1, len(raw)))
    raw = raw[start:start + 3000]
    for _ in range(6):
        a, b = sorted(rng.randrange(len(raw) + 1) for _ in range(2))
        b = min(b, a + 40)
        kind = rng.randrange(4)
        if kind == 0: raw = raw[:a] + raw[b:]
        elif kind == 1: raw = raw[:b] + raw[a:]
        elif kind == 2: raw = raw[:a] + rng.choice(PIECES).encode() + raw[a:]
        else: raw = raw[:a] + b"\n" + rng.choice(STARTS).encode() + raw[a:]
    return raw


def random_site(seed, size):
    """Pages by name; a.md, b.md, deep/c.md and deep/README.md are what random links lead to."""
    rng = random.Random(seed)
    docs = sorted((ROOT / "docs").rglob("*.md"))
    pages = {"a.md": b"# A\n\n# a\n\n## One & two\n", "b.md": b"One\n===\n\nOne\n---\n", "deep/c.md": b"# A *B*\n", "deep/README.md": b"text"}
    for number in range(size):
        page = random_page(rng) if number % 3 else damaged(rng.choice(docs).read_bytes(), rng)
        pages[f"{rng.choice(['', 'deep/', 'deep/er/'])}p{number}.md"] = page
    return pages


class Tags(html.parser.HTMLParser):
    """Which tags and attributes there are, and whether each tag is closed in its place."""
    VOID = {"img", "br", "hr"}

    def __init__(self):
        super().__init__()
        self.open, self.seen, self.addresses, self.wrong = [], set(), [], []

    def handle_starttag(self, tag, attrs):
        self.seen.add((tag, *sorted(name for name, _ in attrs)))
        self.addresses += [value for name, value in attrs if name in ("href", "src")]
        if tag not in self.VOID: self.open.append(tag)

    def handle_startendtag(self, tag, attrs): self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if not self.open or self.open.pop() != tag: self.wrong.append(tag)

    def handle_comment(self, data): self.wrong.append(data)
    def handle_decl(self, decl): self.wrong.append(decl)


class SiteCase(unittest.TestCase):
    """Builds the program once, as options says."""
    options = ("--release", "--target", "native")

    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.built = Path(scratch.name) / "built"
        done = crank("build", APPLICATION / "main.crk", *cls.options, "-o", cls.built)
        assert done.returncode == 0, done.stderr

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        (self.folder / "bare.html").write_bytes(b"{{content}}")

    def command(self): return [str(self.built / PROGRAM)]

    def write(self, files):
        for name, content in files.items():
            (self.folder / "in" / name).parent.mkdir(parents=True, exist_ok=True)
            (self.folder / "in" / name).write_bytes(content)

    def run_site(self, *words, env=None):
        done = subprocess.run([*self.command(), *words], cwd=self.folder, stdin=subprocess.DEVNULL, capture_output=True, timeout=600,
                              env={**os.environ, **(env or {})})
        return done.returncode, done.stdout.decode(), done.stderr.decode("utf-8", "replace")

    def read(self, name): return (self.folder / "out" / name).read_bytes()

    def page(self, text):
        """The HTML of one page, and what is said about it."""
        self.write({"page.md": text if isinstance(text, bytes) else text.encode()})
        status, _, said = self.run_site("--template", "bare.html", "in", "out")
        self.assertIn(status, (0, 1), said)
        return self.read("page.html").decode(), said.splitlines()

    def assert_agrees(self, pages, others=(), outside=""):
        self.write({**pages, **dict.fromkeys(others, b"x")})
        site = oracle.Site(pages, others, outside)
        status, _, said = self.run_site("--template", "bare.html", *(["--outside", outside] if outside else []), "in", "out")
        for name in pages:
            wanted = site.content(name)
            got = self.read(name[:-3] + ".html").decode()
            if got != wanted: self.fail(f"{name} differs:\n{pages[name]!r}\nmodel   {wanted!r}\nprogram {got!r}")
        broken = [f"in/{name}:{place[0]}:{place[1]}: not UTF-8 text" for name, place in site.damage.items() if place]
        self.assertEqual(sorted(said.split("\n")[:-1]), sorted(site.faults + broken))
        self.assertEqual(status, 1 if said else 0)
        return site

    def assert_asset_order(self):
        # Grow the 64-entry index between collisions. A generated page wins
        # even if its HTML asset came first in the walk.
        assets = {f"images/{i}.bin": bytes([i, 0, 255]) for i in range(65)}
        collisions = ["a.html", "index.html", "z/end.html"]
        self.write({**assets, **dict.fromkeys(collisions, b"ignored"), "a.md": b"# A", "z/end.md": b"# End"})
        expected = "".join(f"in/{name}: a page becomes a file of this name\n" for name in collisions)
        self.assertEqual(self.run_site("in", "out"), (1, "2 pages, 68 files written, 3 faults\n", expected))
        self.assertEqual({name: self.read(name) for name in assets}, assets)
        for name in collisions:
            self.assertNotEqual(self.read(name), b"ignored")
        self.assertEqual(self.run_site("in", "out"), (1, "2 pages, 0 files written, 3 faults\n", expected))


@unittest.skipUnless(shutil.which("clang"), "needs clang")
class DocSiteTests(SiteCase):
    def test_asset_order_after_index_growth(self): self.assert_asset_order()

    def test_the_docs_of_this_repository(self):
        pages = {path.relative_to(ROOT / "docs").as_posix(): path.read_bytes() for path in (ROOT / "docs").rglob("*.md")}
        self.assertGreater(len(pages), 200)
        self.assert_agrees(pages, outside="https://x.test/")

    def test_random_and_damaged_pages(self):
        site = self.assert_agrees(random_site(1, 1500), ["file.txt"], "https://x.test/")
        for message in ("no such file", "no such heading", "scheme is not allowed"):
            self.assertTrue(any(message in fault for fault in site.faults), message)

    def test_no_page_can_write_a_tag_or_a_script(self):
        pages = random_site(2, 1000)
        for number, hostile in enumerate([
                '<script>alert(1)</script>', '[a](javascript:alert(1))', '[a](JaVa&#x53;cript:alert(1))', '[a](<java\tscript:x>)', '[a](java%73cript:x)',
                '[a](javascript&colon;x)', '[a](javascript&#58;x)', '[a](<\x01javascript:x>)', '![a" onerror="x](u)', '![a](x"onerror="y)', '[a](u "t\\" onclick=\\"x")',
                "[a](u 't\" onclick=\"x')", '``` "onclick="x', '```" x="y\n', '<https://x.test/"onclick="x>', '# "><script>', '[a](data:text/html,x)', '![a](data:x)',
                '[a](javascript%3Ax)', '| "><script> |\n|---|\n| <b> |', '<vbscript:x>', '![[x](javascript:a)](javascript:b)', '[![x](a.png)](javascript:c)']):
            pages[f"hostile{number}.md"] = hostile.encode()
        self.write(pages)
        self.run_site("--template", "bare.html", "in", "out")
        allowed = {(tag,) for tag in ("p", "hr", "pre", "code", "blockquote", "ul", "ol", "li", "em", "strong", "br", "table", "thead", "tbody", "tr", "td", "th")}
        allowed |= {("code", "class"), ("ol", "start"), ("td", "align"), ("th", "align"), ("td", "colspan"), ("a", "href"), ("a", "href", "title"),
                    ("img", "alt", "src"), ("img", "alt", "src", "title"), *((f"h{level}", "id") for level in range(1, 7))}
        for name in pages:
            with self.subTest(name=name, page=pages[name]):
                tags = Tags()
                tags.feed(self.read(name[:-3] + ".html").decode())
                tags.close()
                self.assertEqual((tags.wrong, tags.open, tags.seen - allowed), ([], [], set()))
                for address in tags.addresses:
                    # A browser leaves out control characters before it looks for a scheme.
                    scheme = re.match(r"([^/?#:]*):", re.sub("[\0- ]", "", address))
                    if scheme and re.fullmatch("[a-zA-Z][a-zA-Z0-9+.-]*", scheme[1]): self.assertIn(scheme[1].lower(), ("http", "https", "mailto"))

    def test_blocks(self):
        for text, wanted in [
                ("- a\n- b\n", "<ul>\n<li>a</li>\n<li>b</li>\n</ul>\n"),
                ("- a\n\n- b\n", "<ul>\n<li>\n<p>a</p>\n</li>\n<li>\n<p>b</p>\n</li>\n</ul>\n"),
                ("3. a\n   > b\n   c\n", '<ol start="3">\n<li>a\n<blockquote>\n<p>b\nc</p>\n</blockquote>\n</li>\n</ol>\n'),
                ("```sh x\n<a>\n```\n    b\n\n    c\n", '<pre><code class="language-sh">&lt;a&gt;\n</code></pre>\n<pre><code>b\n\nc\n</code></pre>\n'),
                ("| a | b \\| c |\n|--|:-:|\n| `x\\|y` |\n", '<table>\n<thead>\n<tr>\n<th>a</th>\n<th align="center">b | c</th>\n</tr>\n</thead>\n<tbody>\n'
                 '<tr>\n<td><code>x|y</code></td>\n<td colspan="1"></td>\n</tr>\n</tbody>\n</table>\n'),
                ("One `a` & *two*\n===\n\n# One a  two\n\n# ÉA_b-c!\n\n# !\n", '<h1 id="one-a--two">One <code>a</code> &amp; <em>two</em></h1>\n<h1 id="one-a--two-1">One a  two</h1>\n'
                 '<h1 id="éa_b-c">ÉA_b-c!</h1>\n<h1 id="section">!</h1>\n')]:
            with self.subTest(text=text): self.assertEqual(self.page(text), (wanted, []))

    def test_links_that_lead_nowhere_have_a_place(self):
        html_text, said = self.page("# Top\n\n> é [a](gone.md), [b](#top)\n> - *x* [c](#nope) and ![d](d.png)\n\n| h |\n|---|\n| \\| [e](page.md#x) |\n")
        self.assertEqual(said, ["in/page.md:3:5: no such file: gone.md", "in/page.md:4:9: no such heading: #nope", "in/page.md:4:24: no such file: d.png",
                                "in/page.md:8:6: no such heading: page.md#x"])
        self.assertIn('<a href="gone.md">a</a>, <a href="#top">b</a>', html_text)

    def test_only_what_changed_is_written(self):
        self.write({"a.md": b"# A\n", "deep/b.md": b"# B\n[up](../a.md)", "logo.png": b"\x89\0\xff", ".hidden/c.md": b"c"})
        self.assertEqual(self.run_site("--title", "T & t", "in", "out"), (0, "2 pages, 4 files written, 0 faults\n", ""))
        self.assertEqual(self.read("logo.png"), b"\x89\0\xff")
        self.assertIn(b"<title>B</title>", self.read("deep/b.html"))
        self.assertIn(b'<a href="../index.html">T &amp; t</a>', self.read("deep/b.html"))
        self.assertIn(b'<h1>T &amp; t</h1>\n<ul>\n<li><a href="a.html">A</a></li>\n</ul>\n<h2>deep</h2>\n<ul>\n<li><a href="deep/b.html">B</a></li>\n</ul>', self.read("index.html"))
        self.assertFalse((self.folder / "out/.hidden").exists())
        for file in (self.folder / "out").rglob("*.*"): os.utime(file, (1, 1))
        self.assertEqual(self.run_site("--title", "T & t", "in", "out")[1], "2 pages, 0 files written, 0 faults\n")
        self.write({"deep/b.md": b"# C\n"})
        self.assertEqual(self.run_site("--title", "T & t", "in", "out")[1], "2 pages, 2 files written, 0 faults\n")
        old = {file.name for file in (self.folder / "out").rglob("*.*") if file.stat().st_mtime < 2}
        self.assertEqual(old, {"a.html", "logo.png"})

    @unittest.skipUnless(os.name == "posix", "needs a limit of processor time")
    def test_hostile_pages_take_linear_time(self):
        self.write({f"{name}.md": make(100000) for name, make in HOSTILE.items()})
        # All together need half a second; one page that takes quadratic time needs more than the limit.
        limited = ["sh", "-c", 'ulimit -t 5; exec "$@"', "sh", *self.command(), "in", "out"]
        done = subprocess.run(limited, cwd=self.folder, stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
        self.assertEqual(done.returncode, 1, done.stderr[-500:])

    def test_what_stops_the_program(self):
        usage = "doc_site: usage: doc_site [--title TITLE] [--template FILE] [--outside URL] SOURCE OUTPUT\n"
        self.write({"a.md": b"a"})
        for words in ((), ("in",), ("in", "out", "more"), ("--other", "x", "in", "out"), ("in", "out", "--title")):
            self.assertEqual(self.run_site(*words), (2, "", usage))
        self.assertEqual(self.run_site("none", "out"), (2, "", "doc_site: no such file or directory\n"))
        self.assertEqual(self.run_site("in", "in/out"), (2, "", "doc_site: OUTPUT is in SOURCE\n"))
        (self.folder / "bad.html").write_text("{{content}} {{other}}")
        self.assertEqual(self.run_site("--template", "bad.html", "in", "out"), (2, "", "doc_site: the template has an unknown {{name}}\n"))
        self.write({"a.html": b"x"})
        self.assertEqual(self.run_site("in", "out"), (1, "1 pages, 2 files written, 1 faults\n", "in/a.html: a page becomes a file of this name\n"))

    def test_the_table_of_symbols(self):
        numbers = [int(word) for word in re.findall(r"\d+(?=,)", (APPLICATION / "markdown/symbols.crk").read_text(encoding="utf-8").partition("{")[2])]
        inside = {value for first, last in zip(numbers[::2], numbers[1::2]) for value in range(first, last + 1)}
        for value in range(128, 0x110000):
            category = unicodedata.category(chr(value))
            if category != "Cn" and (category[0] in "PS") != (value in inside): self.fail(hex(value))


HOSTILE = {
    "quotes": lambda n: b">" * n + b"\n" + b">\n" * n, "items": lambda n: b"- " * n + b"a\n" + b"\n" * n, "steps": lambda n: b"".join(b" " * (i % 200) + b"- a\n" for i in range(n // 100)),
    "brackets": lambda n: b"[" * n + b"a" + b"](b)" * n, "images": lambda n: b"![" * n + b"](b)" * n, "open targets": lambda n: b"[a](<b" * n, "open titles": lambda n: b'[a](b "' * n,
    "parentheses": lambda n: b"[a](" + b"(" * n + b" " + b"[a](b" * n, "backticks": lambda n: b"".join(b"`" * i + b" " for i in range(1, int((2 * n) ** .5))) + b"a" * n,
    "one backtick": lambda n: b"`a``b" * n, "stars": lambda n: b"*" * n + b"a" + b"*" * n, "open stars": lambda n: b"*a " * n, "strange marks": lambda n: b"_a " * n + b"b* " * n, "mixed marks": lambda n: b"*a_ " * n + b"_b* " * n,
    "threes": lambda n: b"a**b" + b"c* " * n, "angles": lambda n: b"<a:" * n + b"<" * n, "ampersands": lambda n: b"&#" * n + b"&" * n, "long line": lambda n: b"word " * n,
    "columns": lambda n: b"|a" * n + b"|\n" + b"|-" * n + b"|\n" + b"|\n" * n, "same headings": lambda n: b"# a\n" * n, "taken names": lambda n: b"".join(b"# a-%d\n# a\n" % i for i in range(n // 8)),
    "dead links": lambda n: b"[a](b) " * n, "bad bytes": lambda n: b"\xff" * n, "rules": lambda n: b"- " * n + b"a", "blank code": lambda n: b"    a\n" + b"\n" * n, "hashes": lambda n: b"#" * n + b"\n" + b"# " + b"# " * n,
    "sigmas": lambda n: b"# " + "Σ".encode() * n, "backslashes": lambda n: b"\\" * n,
}


@unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "needs the sanitizers of clang on Linux")
class DocSiteHostileTests(SiteCase):
    options = ("--target", "native")

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        subprocess.run(["clang", "-std=c11", "-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all", cls.built / "module.c",
                        "-lm", "-o", cls.built / PROGRAM], check=True, capture_output=True, timeout=600)

    def test_random_pages_and_leaks(self):
        self.assert_agrees(random_site(3, 300), ["file.txt"])

    def test_hostile_pages(self):
        self.write({f"{name}.md": make(3000) for name, make in HOSTILE.items()})
        status, _, said = self.run_site("in", "out", env={"ASAN_OPTIONS": "detect_leaks=1"})
        self.assertEqual(status, 1, said[-2000:])


@unittest.skipUnless(sys.platform == "linux" and shutil.which("node") and shutil.which("clang"), "needs a WASI host with folders")
class DocSiteWasmTests(SiteCase):
    options = ("--release", "--target", "wasm", "--wasm-backend", "direct", "--wasi")

    def command(self): return wasi_command(self.built / "module.wasm", folder=self.folder)

    def test_asset_order_after_index_growth(self): self.assert_asset_order()

    def test_random_and_damaged_pages(self): self.assert_agrees(random_site(4, 200), ["file.txt"], "https://x.test/")


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class DocSiteUnitTests(unittest.TestCase):
    def test_unit_tests_pass_on_every_backend(self):
        run = crank("test", "--backend", "all", APPLICATION / "checks.crk")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(set(re.findall(r"(\d+)/\1 tests passed", run.stdout))), 1)
        self.assertEqual(run.stdout.count("tests passed"), 4)


if __name__ == "__main__":
    unittest.main()
