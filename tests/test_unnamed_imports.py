"""What a module uses of its imports without naming it: the session answers as the ordinary check does.

A loop, an operator, the end of a scope and a bound of an imported function look up traits and impls by themselves.
A module checked alone has only what is taken from its imports, so each of these is a thing that it could miss.
"""
from collections import Counter
import json
from pathlib import Path
import random
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.incremental.module_faults import FaultStore, Refused  # noqa: E402
from crank_lang.incremental.module_store import WholeProgram  # noqa: E402
from crank_lang.tooling.check_watch import _as_a_new_process  # noqa: E402
from split_programs import apart, corpus  # noqa: E402
from test_lsp_store import Editor  # noqa: E402
from test_module_faults import whole  # noqa: E402

METHODS = """
    type Item
    type Cursor
    fn start(self: ref Self) -> Cursor
    fn has_item(self: ref Self, cursor: Cursor) -> bool
    fn advance(self: ref Self, cursor: Cursor) -> Cursor
    fn item(self: %s Self, cursor: Cursor) -> %s
}
"""
ITERABLE = "pub trait Iterable {" + METHODS % ("ref", "Item")
MUTABLE = "pub trait MutableIterable {" + METHODS % ("mut", "mut Item")
RING = "pub type Ring { data: [4]i32, len: u64 }\npub fn ring() -> Ring { return Ring { data: [4]i32 {1, 2, 3, 4}, len: 3 } }\n"
BODIES = """
    fn start(self: ref Ring) -> u64 { return 0 }
    fn has_item(self: ref Ring, cursor: u64) -> bool { return cursor < self.len }
    fn advance(self: ref Ring, cursor: u64) -> u64 { return cursor + 1 }
"""
ITERATES = "impl Iterable for Ring {" + BODIES + "    fn item(self: ref Ring, cursor: u64) -> i32 { return self.data[cursor] }\n}\n"
MUTATES = "impl MutableIterable for Ring {" + BODIES + "    fn item(self: mut Ring, cursor: u64) -> mut i32 { return mut self.data[cursor] }\n}\n"
LOOP = "import low.{ring}\nfn main() {\n    let r = ring()\n    for x in r { print(x) }\n}\n"

# name -> (the sound program, {code: (file, what is replaced, by what)})
CASES = {
    "a loop": ({"low": ITERABLE + RING + ITERATES, "main": LOOP}, {
        "E390": ("main", "for x in r ", "for x in ring() "), "E103": ("main", "print(x)", "let y: bool = x"),
        "E112": ("main", "let r = ring()\n    for x in r { print(x) }", "mut r = ring()\n    for x in r { r = ring() }")}),
    "a loop over a trait that is private": ({"low": ITERABLE.replace("pub ", "") + RING + ITERATES, "main": LOOP}, {
        "E390": ("main", "for x in r ", "for x in ring() ")}),
    "a loop over a type without the impl": ({"low": ITERABLE + RING + ITERATES + "pub type Bare { a: i32 }\npub fn bare() -> Bare { return Bare { a: 1 } }\n",
                                              "main": LOOP.replace("{ring}", "{ring, bare}").replace("    for", "    let b = bare()\n    print(b.a)\n    for")}, {
        "E223": ("main", "in r ", "in b ")}),
    "a loop two modules away": ({"deep": ITERABLE, "low": "import deep.{Iterable}\n" + RING + ITERATES, "main": LOOP}, {
        "E390": ("main", "for x in r ", "for x in ring() "), "E103": ("main", "print(x)", "let y: bool = x")}),
    "a loop over a type of a type": ({"deep": ITERABLE + RING + ITERATES, "low": "import deep.{Ring, ring}\npub type Held { r: Ring }\npub fn held() -> Held { return Held { r: ring() } }\n",
                                      "main": "import low.{held}\nfn main() {\n    let h = held()\n    for x in h.r { print(x) }\n}\n"}, {
        "E103": ("main", "print(x)", "let y: bool = x")}),
    "a loop of a generic function": ({"deep": ITERABLE + RING + ITERATES,
                                      "low": "import deep.{Iterable}\npub fn count(comptime C: Type, c: ref C) -> i32 where C: Iterable {\n    mut n: i32 = 0\n    for x in c { n += 1 }\n    return n\n}\n",
                                      "main": "import deep.{ring}\nimport low.{count}\nfn main() {\n    let r = ring()\n    print(count(r))\n}\n"}, {
        "E223": ("main", "count(r)", "count(true)"), "E101": ("low", "return n", "return m")}),
    "a loop that writes": ({"low": MUTABLE + RING + MUTATES, "main": "import low.{MutableIterable, ring}\nfn main() {\n    mut r = ring()\n    for mut x in r { x = 2 }\n}\n"}, {
        "E223": ("low", MUTATES, ""), "E103": ("main", "x = 2", "x = true")}),
    "a loop that writes without the import": ({"low": MUTABLE + RING + MUTATES, "main": "import low.{ring}\nfn main() {\n    mut r = ring()\n    for mut x in r { x = 2 }\n}\n"}, {
        "E103": ("main", "x = 2", "x = true")}),
    "another trait of the same name in a module beside": (
        {"low": ITERABLE + RING + ITERATES, "beside": ITERABLE + "pub fn beside() -> i32 { return 1 }\n",
         "main": LOOP.replace("fn main() {", "import beside.{beside}\nfn main() {\n    print(beside())")}, {
        "E390": ("main", "for x in r ", "for x in ring() ")}),
    "a loop beside another trait of the same name": (
        {"low": ITERABLE + RING + ITERATES, "beside": ITERABLE + "pub fn beside() -> i32 { return 1 }\n",
         "loop": LOOP.replace("fn main", "pub fn walk"), "main": "import beside.{beside}\nimport loop.{walk}\nfn main() {\n    print(beside())\n    walk()\n}\n"}, {
        "E390": ("loop", "for x in r ", "for x in ring() ")}),
    "two traits of one name for one type": (
        {"low": ITERABLE + RING + ITERATES, "another": "import low.{Ring}\n" + ITERABLE + ITERATES.replace("-> i32", "-> bool").replace("self.data[cursor]", "true") + "pub fn another() -> i32 { return 1 }\n",
         "loop": LOOP.replace("fn main", "pub fn walk"), "main": "import loop.{walk}\nimport another.{another}\nfn main() {\n    print(another())\n    walk()\n}\n"}, {
        "E390": ("loop", "for x in r ", "for x in ring() "), "E103": ("loop", "print(x)", "let y: i32 = x")}),
    "a loop without a trait beside one": (
        {"beside": ITERABLE + "pub fn beside() -> i32 { return 1 }\n", "loop": "type Bare { a: i32 }\npub fn walk() {\n    let b = Bare { a: 1 }\n    print(b.a)\n}\n",
         "main": "import beside.{beside}\nimport loop.{walk}\nfn main() {\n    print(beside())\n    walk()\n}\n"}, {
        "E223": ("loop", "print(b.a)", "for x in b { }")}),
    "==": ({"low": "pub type Pair { a: i32, b: i32 }\npub fn pair(a: i32) -> Pair { return Pair { a: a, b: 1 } }\nimpl Equal for Pair from fields\n",
            "main": "import low.{pair}\nfn main() { print(pair(1) == pair(2)) }\n"}, {
        "E223": ("low", "impl Equal for Pair from fields\n", ""), "E103": ("main", "== pair(2)", "== 2")}),
    "== of a written impl": ({"low": "pub type Pair { a: i32 }\npub fn pair(a: i32) -> Pair { return Pair { a: a } }\n"
                                      "impl Equal for Pair { fn equal(self: ref Pair, other: ref Pair) -> bool { return self.a == other.a } }\n",
                              "main": "import low.{pair}\nfn main() {\n    let a = pair(1)\n    let b = pair(2)\n    print(a == b)\n}\n"}, {
        "E103": ("main", "a == b", "a == 2")}),
    "== of a trait of the program": ({"low": "pub trait Equal { fn equal(self: ref Self, other: ref Self) -> bool }\npub type Pair { a: i32 }\npub fn pair(a: i32) -> Pair { return Pair { a: a } }\n"
                                              "impl Equal for Pair { fn equal(self: ref Pair, other: ref Pair) -> bool { return self.a == other.a } }\n",
                                      "main": "import low.{pair}\nfn main() {\n    let a = pair(1)\n    let b = pair(2)\n    print(a == b)\n}\n"}, {
        "E103": ("main", "a == b", "a == 2")}),
    "== of a part of a record": ({"deep": "pub trait Equal { fn equal(self: ref Self, other: ref Self) -> bool }\npub type Part { a: i32 }\n"
                                          "impl Equal for Part { fn equal(self: ref Part, other: ref Part) -> bool { return true } }\n",
                                  "low": "import deep.{Part}\npub type Pair { p: Part }\npub fn pair(a: i32) -> Pair { return Pair { p: Part { a: a } } }\nimpl Equal for Pair from fields\n",
                                  "main": "import low.{pair}\nfn main() {\n    let a = pair(1)\n    let b = pair(2)\n    print(a == b)\n    print(a.p == b.p)\n}\n"}, {
        "E103": ("main", "a.p == b.p", "a.p == 2")}),
    "sort": ({"low": "import \"core:sort\"\npub type Key { a: i32 }\npub fn key(a: i32) -> Key { return Key { a: a } }\n"
                     "impl sort.Ordered for Key { fn less(self: ref Key, other: ref Key) -> bool { return self.a < other.a } }\n",
              "main": "import low.{Key, key}\nimport \"core:sort\"\nfn main() {\n    mut keys = [2]Key {key(2), key(1)}\n    sort.unstable(Key, mut keys)\n    print(keys[0].a)\n}\n"}, {
        "E223": ("low", "impl sort.Ordered for Key { fn less(self: ref Key, other: ref Key) -> bool { return self.a < other.a } }\n", "")}),
    "describe": ({"low": "import \"core:format\" as fmt\npub type Inner { a: i32 }\npub type Key { inner: Inner }\npub fn key(a: i32) -> Key { return Key { inner: Inner { a: a } } }\n"
                         "impl fmt.Describe for Inner from fields\nimpl fmt.Describe for Key from fields\n",
                  "main": "import low.{key}\nimport \"core:format\" as fmt\nfn shown(out: mut []u8) -> fmt.Error!usize {\n    mut w = fmt.Writer { out: out, used: 0 }\n"
                          "    try fmt.Describe.describe(key(1), mut w)\n    return w.used\n}\nfn main() {\n    mut out = [64]u8 { repeat 0 }\n    print(shown(mut out) catch 0)\n}\n"}, {
        "E223": ("low", "impl fmt.Describe for Key from fields\n", "")}),
    "the end of a scope": ({"low": "import \"base:cleanup\"\npub type Held { a: i32 }\npub fn held() -> Held { return Held { a: 1 } }\nimpl cleanup.Cleanup for Held { fn cleanup(self: mut Held) { print(self.a) } }\n",
                            "main": "import low.{held}\nfn main() {\n    let h = held()\n    print(h.a)\n}\n"}, {
        "E160": ("main", "print(h.a)", "let i = move h\n    let j = move h")}),
    "a value that must be consumed": ({"low": "import \"base:mem\"\nimport \"base:cleanup\"\npub type Held { b: Buffer(u8) }\npub fn held() -> mem.ArenaError!Held {\n    mut heap = system_allocator()\n    return Held { b: try buffer(u8, mut heap, 1) }\n}\npub fn done(h: Held) { let Held { b } = move h }\nimpl cleanup.MustConsume for Held {}\n",
                                       "main": "import low.{held, done}\nimport \"base:mem\"\nfn main() -> mem.ArenaError!void {\n    let h = try held()\n    done(move h)\n}\n"}, {
        "E331": ("main", "done(move h)", "print(h.b.len)")}),
    "a supertrait of a bound": (
        {"deep": "pub trait Root { fn get(self: ref Self) -> i32 }\npub trait Leaf: Root { fn more(self: ref Self) -> i32 { return Root.get(self) + 1 } }\n",
         "low": "import deep.{Root, Leaf}\npub type Item { a: i32 }\npub fn item() -> Item { return Item { a: 1 } }\nimpl Root for Item { fn get(self: ref Self) -> i32 { return self.a } }\nimpl Leaf for Item {}\n",
         "main": "import low.{item}\nimport deep.{Leaf}\nfn use(comptime T: Type, t: ref T) -> i32 where T: Leaf { return Leaf.more(t) }\nfn main() {\n    let i = item()\n    print(use(i))\n}\n"}, {
        "E229": ("low", "impl Root for Item { fn get(self: ref Self) -> i32 { return self.a } }\n", ""), "E223": ("main", "use(i)", "use(true)")}),
    "an upcast": (
        {"deep": "pub trait Root { fn get(self: ref Self) -> i32 }\npub trait Leaf: Root { fn more(self: ref Self) -> i32 }\npub fn got(v: ref dyn Root) -> i32 { return Root.get(v) }\n",
         "low": "import deep.{Root, Leaf}\npub type Item { a: i32 }\npub fn item() -> Item { return Item { a: 1 } }\nimpl Root for Item { fn get(self: ref Self) -> i32 { return self.a } }\nimpl Leaf for Item { fn more(self: ref Self) -> i32 { return 2 } }\n",
         "main": "import low.{item}\nimport deep.{Leaf, got}\nfn run(v: ref dyn Leaf) -> i32 { return got(v) }\nfn main() {\n    let i = item()\n    print(run(dyn(Leaf, ref i)))\n}\n"}, {
        "E228": ("main", "    print(run(dyn(Leaf, ref i)))", "    let n = 1\n    print(run(dyn(Leaf, ref n)))")}),
    "an associated type": (
        {"deep": ITERABLE + "pub fn first(comptime C: Type, c: ref C) -> C.Item where C: Iterable { return Iterable.item(c, Iterable.start(c)) }\n",
         "low": "import deep.{Iterable}\n" + RING + ITERATES, "main": "import low.{ring}\nimport deep.{first}\nfn main() {\n    let r = ring()\n    print(first(r) + 1)\n}\n"}, {
        "E103": ("main", "first(r) + 1", "first(r) == true"), "E360": ("main", "first(r) + 1", "first(1)")}),
    "an error that includes others": (
        {"deep": "pub error Deep { Lost }\npub fn lost(n: i32) -> Deep!i32 { if n == 1 { fail Deep.Lost }\n    return n }\n",
         "low": "import deep.{Deep, lost}\npub error Low { include Deep, Own }\npub fn low(n: i32) -> Low!i32 { return try lost(n) }\n",
         "main": "import low.{Low, low}\nimport deep.{lost}\nerror Mine { include Low }\nfn all(n: i32) -> Mine!i32 {\n    let a = try low(n)\n    let b = try lost(n)\n    return a + b\n}\nfn main() { print(all(2) catch 0) }\n"}, {
        "E311": ("main", "include Low", "Other")}),
}


LEFT = {"two traits of one name for one type"}  # to the ordinary check, which sees all modules


def compared(store, entry, ordinary=None):
    """What the store said, "ok", "fault" or "whole", and how it differs from the ordinary check."""
    _as_a_new_process()
    try: found = store.check_resident()
    except WholeProgram: return "whole", None
    loaded, diagnostics, warnings, _ = ordinary or whole(entry)
    said, expected = (found.diagnostics, found.warnings), (diagnostics, warnings if found.warnings is not None else None)
    if isinstance(found, Refused): said, expected = (*said, found.loaded), (*expected, loaded)
    return "fault" if found.diagnostics else "ok", None if said == expected else (said, expected)


def taken_apart(path, folder, seed, modules=(2, 3), edits=True):
    """(what the store said, how it differs, the files) for a program of the corpus in several modules: first, and after an edit in each module."""
    chosen = random.Random(f"{seed} {path.relative_to(ROOT).as_posix()}")
    for count in modules:
        files = apart(path.read_text(), chosen, count)
        if files is None: continue
        held = Path(tempfile.mkdtemp(dir=folder)).resolve()
        for file, text in files.items(): (held / file).write_text(text)
        store = FaultStore(held / "main.crk")
        yield *compared(store, held / "main.crk"), files
        for file in sorted(files) if edits else ():
            (held / file).write_text("// moved\n" + files[file])
            yield *compared(store, held / "main.crk"), files


class UnnamedImportTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.folder = Path(held.name).resolve()

    def test_the_language_server_answers_as_the_ordinary_check(self):
        for name in ("a loop", "a loop two modules away", "== of a trait of the program", "a supertrait of a bound", "the end of a scope"):
            files, wrong = CASES[name]
            steps = [("open", "main", None), *(step for file, old, new in wrong.values() for step in (
                ("open", file, None), ("change", file, files[file].replace(old, new)), ("change", file, files[file]), ("save", file, None)))]
            said = []
            for options in ({}, {"stores": 0}):
                with tempfile.TemporaryDirectory(dir=self.folder) as folder:
                    editor = Editor(Path(folder), **options)
                    for file, text in files.items(): editor.path(file).write_text(text)
                    said.append([json.dumps(editor.step(*step)).replace(folder, "") for step in steps])
            with self.subTest(name):
                self.assertEqual(*said)
                self.assertIn('"diagnostics": []', said[0][0])

    def test_programs_of_the_repository_in_several_modules(self):
        """A sample. All of them: python3 tests/test_unnamed_imports.py --corpus [seed]"""
        chosen, groups, said = random.Random(1), {}, Counter()
        for path in corpus(): groups.setdefault(("impl " in path.read_text(), "reject" in path.parts), []).append(path)
        for path in [path for _, group in sorted(groups.items()) for path in chosen.sample(group, 9)]:
            for answer, differs, files in taken_apart(path, self.folder, 1, modules=(chosen.choice((2, 3)),)):
                said[answer] += 1
                with self.subTest(path.name, files=files): self.assertIsNone(differs)
        self.assertGreater(min(said["ok"], said["fault"]), 10, said)

    def programs(self):
        for name, (files, wrong) in CASES.items():
            folder = self.folder / str(len(list(self.folder.iterdir())))
            folder.mkdir()
            def write(changed): [(folder / f"{file}.crk").write_text(text) for file, text in changed.items()]
            write(files)
            yield name, folder, files, wrong, write

    def test_the_session_answers_as_the_ordinary_check(self):
        for name, folder, files, wrong, write in self.programs():
            sound = ("whole" if name in LEFT else "ok"), None
            entry = folder / "main.crk"
            store = FaultStore(entry)
            with self.subTest(name): self.assertEqual(compared(store, entry), sound)
            for file, text in files.items():
                with self.subTest(name, moved=file):
                    write({file: "// moved\n" + text})
                    self.assertEqual(compared(store, entry), sound)
                    write(files)
            for code, (file, old, new) in wrong.items():
                with self.subTest(name, code=code):
                    self.assertIn(old, files[file])
                    write({file: files[file].replace(old, new)})
                    ordinary = whole(entry)
                    self.assertIn(code, [diagnostic.code for diagnostic in ordinary[1]])
                    for started in (store, FaultStore(entry)):
                        said, differs = compared(started, entry, ordinary)
                        self.assertNotEqual(said, "ok")
                        self.assertIsNone(differs)
                    write(files)
            if wrong:
                with self.subTest(name, restored=True): self.assertEqual(compared(store, entry), sound)


def check_corpus(seed):
    said, wrong = Counter(), 0
    for path in corpus():
        with tempfile.TemporaryDirectory() as folder: found = list(taken_apart(path, folder, seed))
        said.update(answer for answer, _, _ in found)
        if any(differs for _, differs, _ in found):
            wrong += 1
            print(path.relative_to(ROOT), *next(differs for _, differs, _ in found if differs), sep="\n    ")
    print(f"{wrong} programs differ; answers: {dict(said)}")
    return wrong > 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--corpus"]: sys.exit(check_corpus(*(sys.argv[2:3] or ["1"])))
    unittest.main()
