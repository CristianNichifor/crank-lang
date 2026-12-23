"""Offset lookups after parsing give what a scan over every token gave."""
import random
import unittest
from array import array
from pathlib import Path
from unittest.mock import patch

from crank_lang.frontend import modules
from crank_lang.frontend.error_handlers import _BUILTIN_SPELLINGS, BUILTIN_FAILURES, enums_read
from crank_lang.frontend.frontend import Fault, lex

ROOT = Path(__file__).resolve().parents[1]


def reference_enums_read(tokens):
    """The scan over all token texts that enums_read replaced."""
    texts = [token.text for token in tokens]
    def places(word): return [at for at, text in enumerate(texts) if text == word]
    found = set()
    for name, words in _BUILTIN_SPELLINGS:
        for at in places(words[-1]):
            if texts[at + 1] == "(" and (len(words) == 1 or texts[max(at - 2, 0):at] == [words[0], "."]):
                found.add(BUILTIN_FAILURES[name][0])
    if places("closure_in"): found.add("core.mem")
    if any(texts[at + 1] == "." for at in places("task")): found.add("task")
    for at in places("Error"):
        if at > 1 and texts[at - 1] == ".": found.add(f"{texts[at - 2]}.Error")
    return tuple(sorted(found))


def significant(source):
    view = ([], array("I"))
    lex(source, _view=view, _lossless=False)
    return view[0]


class EnumsReadTests(unittest.TestCase):
    def assert_same(self, source, label=None):
        tokens = significant(source)
        found = enums_read(source, tokens)
        self.assertEqual(found, reference_enums_read(tokens), label or repr(source))
        return found

    def test_every_repository_source(self):
        paths = [path for folder in ("applications", "base", "benchmarks", "core", "examples", "selfhost", "tests")
                 for path in sorted((ROOT / folder).rglob("*.crk"))]
        self.assertGreater(len(paths), 300)
        found = set()
        for path in paths: found.update(self.assert_same(path.read_text(encoding="utf-8"), str(path)))
        self.assertLessEqual({"core.mem", "core.number", "core.io", "core.host", "task"}, found)

    def test_word_boundaries_trivia_and_literals(self):
        cases = {
            "": (), "clone": (), "clone(": ("core.mem",), "xclone(": (), "clone2(": (), "_clone(": (), "clone_(": (),
            "1clone(": ("core.mem",), "0xclone(": (), "0b1clone(": (), chr(0xE9) + "clone(": ("core.mem",),
            "clone" + chr(0xE9) + "(": (), "clone // (\n\t(": ("core.mem",), "// clone(\n": (), '"clone("': (),
            '"clone" (': (), "'clone'(": (), "buffer.pop(": ("core.mem",), "a.buffer . // x\n pop\r\n(": ("core.mem",),
            "buffer..pop(": (), "buffer.pop": (), ".pop(": (), "pop(": (), "closure_in": ("core.mem",),
            "closure_into closure_in": ("core.mem",), "task": (), "task.": ("task",), "task..": (), "task .x": ("task",),
            "Error": (), ".Error": (), "a.Error": ("a.Error",), "a.Errors b.Error": ("b.Error",),
            '"a" . Error': ('"a".Error',), "a.Error.Error": ("Error.Error", "a.Error"),
            chr(0x1F600) + " clone(": ("core.mem",), "'" + chr(0xE9) + "clone(' clone(": ("core.mem",),
        }
        for source, expected in cases.items():
            with self.subTest(source=source): self.assertEqual(self.assert_same(source), expected)

    def test_random_token_soup(self):
        pieces = sorted({word for _, words in _BUILTIN_SPELLINGS for word in words}) + [
            "task", "Error", "closure_in", "x", "_", "7", "0x", "1.5", " ", "\n", "\r\n", "// ", "/", '"', "'", "\\",
            chr(0xE9), chr(0x663), chr(0x1F600)] + [".", "("] * 12
        rng = random.Random(4)
        found = set()
        for _ in range(4000):
            found.update(self.assert_same("".join(rng.choices(pieces, k=rng.randrange(1, 30)))))
        self.assertGreater(len(found), 5)


class ReservedNameTests(unittest.TestCase):
    def test_reserved_names_keep_their_place(self):
        source = "fn ok() { }\n  fn m12__late() { }\nfn m3__later() { }"
        with self.assertRaises(Fault) as raised: modules._parse_module("unit.crk", source)
        shown = raised.exception.diagnostic
        self.assertEqual((shown.code, shown.token.text, shown.token.line, shown.token.col, shown.token.start,
                          shown.token.file), ("E207", "m12__late", 2, 6, 17, "unit.crk"))

    def test_other_names_and_literals_stay_accepted(self):
        for source in ("fn m1_x() { }", "fn m__x() { }", "fn xm1__y() { }", 'fn f() { print("m1__x") } // m2__y'):
            with self.subTest(source=source): modules._parse_module("unit.crk", source)

    def test_sources_without_the_marker_are_not_searched(self):
        with patch.object(modules, "_RESERVED_NAME") as pattern: modules._parse_module("unit.crk", "fn f() { }")
        pattern.match.assert_not_called()


if __name__ == "__main__":
    unittest.main()
