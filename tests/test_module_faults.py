"""A store of a session says of a program with a faulty module what a new check says, or it says nothing."""
from collections import Counter
from pathlib import Path
import random
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.frontend import lockfile  # noqa: E402
from crank_lang.frontend.frontend import Fault  # noqa: E402
from crank_lang.frontend.modules import ModuleLoader  # noqa: E402
from crank_lang.incremental.module_faults import FaultStore, Refused  # noqa: E402
from crank_lang.incremental.module_store import WholeProgram  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from crank_lang.tooling.check_watch import _as_a_new_process  # noqa: E402
from test_check_watch import Script  # noqa: E402
from test_module_store import DEEP, MAIN, MIDDLE  # noqa: E402

FILES = {"deep.crk": DEEP, "middle.crk": MIDDLE + "fn helper(a: i32) -> i32 { let held = a\n return held }\n", "main.crk": MAIN}
HELPER = FILES["middle.crk"]
# What somebody types: each is put at the start of a body or at the end of the file.
STATEMENTS = ['let zz: i32 = "a"\n', "let zz = (\n", "missing(1)\n", "let zz = missing\n", "let zz: Nope = 1\n", "let pick = 1\n", "let mem = 1\n",
              "return\n", "unsafe { print(1) }\n", "let own = Key { x: 1 }\n let a = move own\n let b = move own\n", "let zz = 1\n", "print(1)\n"]
DECLARATIONS = ["// c\n", "fn zz() -> i32 { }\n", "pub fn zz() -> i32 { return 1 }\n", "type Zz { a: Nope }\n", "type Zz { a: Zz }\n", 'import "core:nope"\n',
                'import "core:text"\n', "fn half( {\n", "pub fn same(x: i32) { }\n", "enum Zz { }\n", "fn zz(p: Pair) -> i32 { return p.c }\n"]


def whole(path):
    """(whether the program was loaded, its diagnostics, its warnings, the files read) of the ordinary check."""
    _as_a_new_process()
    loader = ModuleLoader()
    def read(): return [Path(file) for file in loader.sources]
    try: program = loader.discover(path)
    except Fault as fault: return False, fault.diagnostics, [], read()
    checker, diagnostics = loader.check(program)
    if not diagnostics:
        try: lower(checker)
        except Fault as fault: diagnostics = fault.diagnostics
    return True, diagnostics, checker.warnings, read()


class FaultTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.folder = Path(held.name).resolve()
        self.entry = self.folder / "main.crk"
        for name, text in FILES.items(): self.write(name, text)
        self.store = FaultStore(self.entry)

    def write(self, name, text): (self.folder / name).write_text(text)

    def answer(self):
        """The Checked of the store after a comparison with a new check, or the reason why there is none."""
        _as_a_new_process()
        try: found = self.store.check_resident()
        except WholeProgram as reason: return str(reason)
        loaded, diagnostics, warnings, read = whole(self.entry)
        self.assertEqual(found.diagnostics, diagnostics)
        if isinstance(found, Refused):
            self.assertEqual(found.loaded, loaded)
            self.assertEqual(sorted(found.read), sorted(read))
        if found.warnings is not None: self.assertEqual(found.warnings, warnings)
        return found

    def after(self, name, text, base=None):
        """The answer after an edit of a sound program."""
        for file, sound in (base or FILES).items(): self.write(file, sound)
        self.assertEqual(self.answer().diagnostics, [])
        self.write(name, text)
        return self.answer()

    def test_dormant_importers_see_shared_alias_changes_and_repairs(self):
        self.write("middle.crk", "import deep.{Name}\npub type Copy = Name\n")
        for name, ty in (("prior", "i32"), ("later", "i64")):
            self.write(f"{name}.crk", f"import middle.{{Copy}}\npub fn f(x: Copy) -> {ty} {{ return x }}\n")

        def check(name, ty, expected):
            self.write("deep.crk", f"pub type Name = {ty}\n")
            self.write("main.crk", f"import {name}.{{f}}\nfn main() {{ print(f(1)) }}\n")
            # check() keeps modules outside current reach, unlike check_resident().
            found = self.store.check()
            self.assertEqual([d.code for d in found.diagnostics], expected)
            self.assertEqual(found.diagnostics, whole(self.entry)[1])
            return self.store.modules[self.folder / f"{name}.crk"]

        prior = check("prior", "i32", [])
        later = check("later", "i64", [])
        for name, held, invalid, valid in (("prior", prior, "i64", "i32"), ("later", later, "i32", "i64")):
            previous = held.graph_version
            self.assertIs(check(name, invalid, ["E103"]), held)
            self.assertIs(check(name, valid, []), held)
            self.assertIsNot(held.graph_version, previous)
            self.assertEqual(self.store.check_modules().modules, [])

    def test_partial_comparison_and_repair_are_local_to_each_importer(self):
        from crank_lang.tooling.lsp_index import SiblingStore

        other = self.folder / "other.crk"
        middle, first, second = (self.folder / name for name in ("middle.crk", "a.crk", "b.crk"))
        self.entry.write_text("import middle.{answer}\nfn main() { print(answer()) }\n")
        other.write_text(self.entry.read_text())
        middle.write_text("import a.{one}\nimport b.{two}\npub fn answer() -> i32 { return one() + two() }\n")

        def edit(value, ty):
            first.write_text(f"pub fn one() -> i32 {{ return {value} }}\n")
            second.write_text(f"pub fn two() -> {ty} {{ return {value} }}\n")

        def check(store, codes):
            found = store.check()
            self.assertEqual([d.code for d in found.diagnostics], codes)
            self.assertEqual(found.diagnostics, whole(store.entry)[1])
            return found.modules

        edit(1, "i32")
        original = SiblingStore(self.entry, {})
        check(original, [])
        reopened = SiblingStore(other, {}, sibling=original)
        self.assertEqual(check(reopened, []), [str(other)])
        shared = original.modules[middle].graph_version
        self.assertIs(reopened.modules[middle].graph_version, shared)
        self.assertIsNot(original.modules[middle].used, reopened.modules[middle].used)

        # The first edit is accepted before the second invalidates the caller.
        # The failed check restores the last sound module with a partial comparison.
        for value in (2, 3):
            edit(value, "i64")
            check(reopened, ["E103"])
            held = reopened.modules[middle]
            self.assertIs(held.used[first], reopened.modules[first])
            self.assertIsNot(held.used[second], reopened.modules[second])
            self.assertIsNone(held.direct_versions)
            self.assertIs(original.modules[middle].used[first], original.modules[first])
            self.assertIs(original.modules[middle].graph_version, shared)

        # The other store missed both faults. Each must propagate the repair.
        edit(4, "i32")
        for store in (original, reopened):
            self.assertEqual(check(store, []), [str(first), str(second)])
            self.assertIsNot(store.modules[middle].graph_version, shared)
            for leaf in (first, second):
                self.assertIs(store.modules[store.entry].used[leaf], store.modules[leaf])
            self.assertEqual(check(store, []), [])
        self.assertIsNot(original.modules[middle].graph_version, reopened.modules[middle].graph_version)

    def test_a_fault_of_each_kind_is_answered(self):
        cases = {"E101": ("return held", "return missing"), "E104": ("fn helper", "fn helper(a: i32) { }\nfn helper"), "E102": ("let held = a", "let held: Nope = a"),
                 "E105": ("return held }", "}"), "E103": ("let held = a", 'let held: i32 = "a"')}
        for code, change in cases.items():
            with self.subTest(code):
                found = self.after("middle.crk", HELPER.replace(*change))
                self.assertIsInstance(found, Refused, found)
                self.assertEqual(self.store.rechecked, [])
                self.assertEqual({diagnostic.code for diagnostic in found.diagnostics}, {code})
        found = self.after("deep.crk", DEEP + "fn half( {\n")
        self.assertFalse(found.loaded)
        self.assertNotIn(self.folder / "middle.crk", found.read)  # the ordinary check stops before it

    def test_a_fault_costs_the_check_of_its_module(self):
        self.after("middle.crk", HELPER.replace("return held", "return missing"))
        self.write("middle.crk", HELPER)
        self.assertEqual(self.answer().modules, [])  # as before the fault

    def test_names_have_the_numbers_of_the_whole_program(self):
        """An import that was added later has the last number in a store, but not in a new check."""
        self.answer()
        self.write("late.crk", "pub fn late(a: i32) -> i32 { return a }\n")
        main = "import late.{late}\n" + MAIN
        self.write("main.crk", main)
        self.answer()
        found = self.after("middle.crk", HELPER.replace("return held }", "}"), {**FILES, "main.crk": main})
        self.assertIn("helper may finish", found.diagnostics[0].message)

    def test_what_needs_the_whole_program_is_left_to_it(self):
        for reason, name, text in (
                ("another interface", "middle.crk", HELPER.replace("sum(p: Pair) -> i32", "sum(p: Pair) -> bool")),
                ("a hint from all functions", "main.crk", MAIN.replace("shown(pair)", "showm(pair)")),
                ("a note in another module", "middle.crk", HELPER.replace("let held = a", "let pick = a")),
                ("E185", "deep.crk", DEEP.replace("{ return 7 as u64", "{ unsafe { print(1) } return 7 as u64")),
                ("E", "middle.crk", HELPER + "fn twice(space: mut Arena) -> mem.Error!void { mut a = try buffer.reserve(u8, mut space, 1)\n let b = move a\n let c = move a }\n")):
            with self.subTest(reason): self.assertIn(reason, str(self.after(name, text)))
        for file, text in FILES.items(): self.write(file, text)
        self.answer()
        self.write("deep.crk", DEEP + "fn zz() { let a: i32 = true }\n")
        self.write("middle.crk", HELPER.replace("return held", "return missing"))
        self.assertEqual(self.answer(), "two faulty modules")

    def test_a_program_that_was_never_sound(self):
        self.write("middle.crk", HELPER.replace("return held", "return missing"))
        self.assertEqual(self.answer(), "never sound")
        self.write("middle.crk", HELPER)
        self.assertEqual(self.answer().diagnostics, [])

    def test_a_locked_file_that_differs(self):
        (self.folder / "lib").mkdir()
        sound = {**FILES, "main.crk": MAIN.replace("import middle.{choose}", 'import "lib:one" as one\nimport "lib:two" as two\nimport middle.{choose}'),
                 "lib/one.crk": "pub fn one() -> i32 { return 1 }\n", "lib/two.crk": "pub fn two() -> i32 { return 2 }\n"}
        for name, text in sound.items(): self.write(name, text)
        self.write("crank.toml", '[collections]\nlib = "lib"\n')
        lockfile.lock_command(self.entry, out=lambda *_: None)
        for name, text in (("lib/one.crk", "// c\n"), ("lib/one.crk", "fn zz() { let a: i32 = true }\n"), ("lib/two.crk", "fn half( {\n"), ("lib/two.crk", "fn zz() { missing() }\n")):
            with self.subTest(text): self.assertIsInstance(self.after(name, sound[name] + text, sound), Refused)
        for name in ("lib/two.crk", "lib/one.crk"): self.write(name, sound[name] + "// c\n")
        self.assertIn("lib:one", self.answer().diagnostics[0].message)

    def edits(self, seed, rounds):
        """Random edits of every module: most states have one fault, some have two and some none."""
        chance, now = random.Random(seed), dict(FILES)
        for _ in range(rounds):
            name = chance.choice(list(FILES))
            text = now[name] = FILES[name]
            kind = chance.random()
            if kind < .4:
                at = chance.choice([place + 3 for place in range(len(text)) if text.startswith(" { ", place) and "fn " in text[text.rfind("\n", 0, place) + 1:place]])
                now[name] = text[:at] + chance.choice(STATEMENTS) + text[at:]
            elif kind < .7: now[name] = text + chance.choice(DECLARATIONS)
            elif kind < .8:
                words = text.split(" ")
                words[chance.randrange(len(words))] = chance.choice(words)
                now[name] = " ".join(words)
            if chance.random() < .7: now = {file: now[file] if file == name else sound for file, sound in FILES.items()}
            yield now

    def test_random_edits(self):
        told = Counter()
        for seed in range(3):
            with self.subTest(seed=seed):
                for state in self.edits(seed, 40):
                    for name, text in state.items(): self.write(name, text)
                    found = self.answer()
                    told[type(found).__name__] += 1
        # Without this the test would also pass for a store that never answers.
        self.assertGreater(told["Refused"], 35, told)

    def test_random_edits_under_watch(self):
        """The same against the command crank check --json in a new process."""
        watch = Script(self, [self.entry], [])
        def write(state):
            for name, text in state.items():
                if (self.folder / name).read_text() != text: self.write(name, text)
        def steps():
            for state in self.edits(9, 14): yield from (lambda state=dict(state): write(state), *[None] * 13)
        watch.steps = steps()
        self.assertGreater(sum(status for status, _ in watch.play()), 4)


if __name__ == "__main__": unittest.main()
