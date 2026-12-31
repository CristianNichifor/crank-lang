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

from crank_lang.frontend.frontend import Fault  # noqa: E402
from crank_lang.frontend.lockfile import lock_command  # noqa: E402
from crank_lang.incremental.module_cache import check_cached  # noqa: E402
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
ITER = 'import "base:iter"\n'
OWN = "pub trait Iterable {" + METHODS % ("ref", "Item")  # a trait of the program, which no loop means
RING = "pub type Ring { data: [4]i32, len: u64 }\npub fn ring() -> Ring { return Ring { data: [4]i32 {1, 2, 3, 4}, len: 3 } }\n"
BODIES = """
    fn start(self: ref Ring) -> u64 { return 0 }
    fn has_item(self: ref Ring, cursor: u64) -> bool { return cursor < self.len }
    fn advance(self: ref Ring, cursor: u64) -> u64 { return cursor + 1 }
"""
ITERATES = "impl iter.Iterable for Ring {" + BODIES + "    fn item(self: ref Ring, cursor: u64) -> i32 { return self.data[cursor] }\n}\n"
MUTATES = "impl iter.MutableIterable for Ring {" + BODIES + "    fn item(self: mut Ring, cursor: u64) -> mut i32 { return mut self.data[cursor] }\n}\n"
LOOP = "import low.{ring}\nfn main() {\n    let r = ring()\n    for x in r { print(x) }\n}\n"

# name -> (the sound program, {code: (file, what is replaced, by what)})
CASES = {
    "a loop": ({"low": ITER + RING + ITERATES, "main": LOOP}, {
        "E390": ("main", "for x in r ", "for x in ring() "), "E103": ("main", "print(x)", "let y: bool = x"),
        "E112": ("main", "let r = ring()\n    for x in r { print(x) }", "mut r = ring()\n    for x in r { r = ring() }")}),
    "a loop beside a trait of the program": ({"low": ITER + OWN + RING + ITERATES, "main": LOOP}, {
        "E390": ("main", "for x in r ", "for x in ring() ")}),
    "a loop over a type without the impl": ({"low": ITER + RING + ITERATES + "pub type Bare { a: i32 }\npub fn bare() -> Bare { return Bare { a: 1 } }\n",
                                              "main": LOOP.replace("{ring}", "{ring, bare}").replace("    for", "    let b = bare()\n    print(b.a)\n    for")}, {
        "E223": ("main", "in r ", "in b ")}),
    "a loop two modules away": ({"deep": ITER + RING.replace("fn ring", "fn made") + ITERATES, "low": "import deep.{Ring, made}\npub fn ring() -> Ring { return made() }\n", "main": LOOP}, {
        "E390": ("main", "for x in r ", "for x in ring() "), "E103": ("main", "print(x)", "let y: bool = x")}),
    "a loop over a type of a type": ({"deep": ITER + RING + ITERATES, "low": "import deep.{Ring, ring}\npub type Held { r: Ring }\npub fn held() -> Held { return Held { r: ring() } }\n",
                                      "main": "import low.{held}\nfn main() {\n    let h = held()\n    for x in h.r { print(x) }\n}\n"}, {
        "E103": ("main", "print(x)", "let y: bool = x")}),
    "a loop of a generic function": ({"deep": ITER + RING + ITERATES,
                                      "low": ITER + "pub fn count(comptime C: Type, c: ref C) -> i32 where C: iter.Iterable {\n    mut n: i32 = 0\n    for x in c { n += 1 }\n    return n\n}\n",
                                      "main": "import deep.{ring}\nimport low.{count}\nfn main() {\n    let r = ring()\n    print(count(r))\n}\n"}, {
        "E223": ("main", "count(r)", "count(true)"), "E101": ("low", "return n", "return m")}),
    "a loop that writes": ({"low": ITER + RING + MUTATES, "main": ITER + "import low.{ring}\nfn main() {\n    mut r = ring()\n    for mut x in r { x = 2 }\n}\n"}, {
        "E223": ("low", MUTATES, ""), "E103": ("main", "x = 2", "x = true")}),
    "a loop that writes without the import": ({"low": ITER + RING + MUTATES, "main": "import low.{ring}\nfn main() {\n    mut r = ring()\n    for mut x in r { x = 2 }\n}\n"}, {
        "E103": ("main", "x = 2", "x = true")}),
    "another trait of the same name in a module beside": (
        {"low": ITER + RING + ITERATES, "beside": OWN + "pub fn beside() -> i32 { return 1 }\n",
         "main": LOOP.replace("fn main() {", "import beside.{beside}\nfn main() {\n    print(beside())")}, {
        "E390": ("main", "for x in r ", "for x in ring() ")}),
    "a loop beside another trait of the same name": (
        {"low": ITER + RING + ITERATES, "beside": OWN + "pub fn beside() -> i32 { return 1 }\n",
         "loop": LOOP.replace("fn main", "pub fn walk"), "main": "import beside.{beside}\nimport loop.{walk}\nfn main() {\n    print(beside())\n    walk()\n}\n"}, {
        "E390": ("loop", "for x in r ", "for x in ring() ")}),
    "two traits of one name for one type": (
        {"low": ITER + RING + ITERATES, "another": "import low.{Ring}\n" + OWN + ITERATES.replace("iter.", "").replace("-> i32", "-> bool").replace("self.data[cursor]", "true") + "pub fn another() -> i32 { return 1 }\n",
         "loop": LOOP.replace("fn main", "pub fn walk"), "main": "import loop.{walk}\nimport another.{another}\nfn main() {\n    print(another())\n    walk()\n}\n"}, {
        "E390": ("loop", "for x in r ", "for x in ring() "), "E103": ("loop", "print(x)", "let y: bool = x")}),
    "a loop without a trait beside one": (
        {"beside": OWN + "pub fn beside() -> i32 { return 1 }\n", "loop": "type Bare { a: i32 }\npub fn walk() {\n    let b = Bare { a: 1 }\n    print(b.a)\n}\n",
         "main": "import beside.{beside}\nimport loop.{walk}\nfn main() {\n    print(beside())\n    walk()\n}\n"}, {
        "E223": ("loop", "print(b.a)", "for x in b { }")}),
    "==": ({"low": "pub type Pair { a: i32, b: i32 }\npub fn pair(a: i32) -> Pair { return Pair { a: a, b: 1 } }\nimpl Equal for Pair from fields\n",
            "main": "import low.{pair}\nfn main() { print(pair(1) == pair(2)) }\n"}, {
        "E223": ("low", "impl Equal for Pair from fields\n", ""), "E103": ("main", "== pair(2)", "== 2")}),
    "== of a written impl": ({"low": "pub type Pair { a: i32 }\npub fn pair(a: i32) -> Pair { return Pair { a: a } }\n"
                                      "impl Equal for Pair { fn equal(self: ref Pair, other: ref Pair) -> bool { return self.a == other.a } }\n",
                              "main": "import low.{pair}\nfn main() {\n    let a = pair(1)\n    let b = pair(2)\n    print(a == b)\n}\n"}, {
        "E103": ("main", "a == b", "a == 2")}),
    "== of a trait of the program": ({"low": "import \"base:equal\" as eq\npub trait Equal { fn equal(self: ref Self, other: ref Self) -> bool }\npub type Pair { a: i32 }\npub fn pair(a: i32) -> Pair { return Pair { a: a } }\n"
                                              "impl Equal for Pair { fn equal(self: ref Pair, other: ref Pair) -> bool { return self.a != other.a } }\nimpl eq.Equal for Pair { fn equal(self: ref Pair, other: ref Pair) -> bool { return self.a == other.a } }\n",
                                      "main": "import low.{pair}\nfn main() {\n    let a = pair(1)\n    let b = pair(2)\n    print(a == b)\n}\n"}, {
        "E223": ("low", "impl eq.Equal for Pair { fn equal(self: ref Pair, other: ref Pair) -> bool { return self.a == other.a } }\n", ""), "E103": ("main", "a == b", "a == 2")}),
    "== of a part of a record": ({"deep": "pub type Part { a: i32 }\n"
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
        {"deep": ITER + "pub fn first(comptime C: Type, c: ref C) -> C.Item where C: iter.Iterable { return iter.Iterable.item(c, iter.Iterable.start(c)) }\n",
         "low": ITER + RING + ITERATES, "main": "import low.{ring}\nimport deep.{first}\nfn main() {\n    let r = ring()\n    print(first(r) + 1)\n}\n"}, {
        "E103": ("main", "first(r) + 1", "first(r) == true"), "E360": ("main", "first(r) + 1", "first(1)")}),
    "an error that includes others": (
        {"deep": "pub error Deep { Lost }\npub fn lost(n: i32) -> Deep!i32 { if n == 1 { fail Deep.Lost }\n    return n }\n",
         "low": "import deep.{Deep, lost}\npub error Low { include Deep, Own }\npub fn low(n: i32) -> Low!i32 { return try lost(n) }\n",
         "main": "import low.{Low, low}\nimport deep.{lost}\nerror Mine { include Low }\nfn all(n: i32) -> Mine!i32 {\n    let a = try low(n)\n    let b = try lost(n)\n    return a + b\n}\nfn main() { print(all(2) catch 0) }\n"}, {
        "E311": ("main", "include Low", "Other")}),
}


STARTS = '''import "core:byte_builder"
import "core:host" as host_api
import "core:process"
pub error Failure { include process.Error, include host_api.Error, include task.Error }
pub fn once(access: ref host_api.ProcessAccess) -> Failure!i32 {
    mut heap = system_allocator()
    let command = try process.command(mut heap, "true")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    return try process.run(access, command, mut output, mut errors)
}
pub fn says(access: ref host_api.ProcessAccess) -> Failure!i32 {
    print("only output")
    return 0
}
'''
PASSED_ON = """import low.{Failure, once}
import "core:host" as host_api
import "core:process"
pub fn again(access: ref host_api.ProcessAccess) -> Failure!i32 { return try once(access) }
"""
SCOPE = """import "core:host" as host_api
import "core:process"
fn main(host: Host) -> Failure!void {
    try task_scope group = task.scope(task.parallel(host), task.Policy.join_all) {
        let a = try spawn group, once(host.process)
        let b = try spawn group, once(host.process)
    }
}
"""
LOUD = """import "base:cleanup"
pub type Loud { n: i32 }
impl cleanup.Cleanup for Loud { fn cleanup(self: mut Loud) { print(self.n) } }
pub fn loud() -> Loud { return Loud { n: 1 } }
"""
RAW = """import "base:ptr"
pub fn load(i: usize) -> i32 {
    let a = [2]i32 { 4, 5 }
    unsafe {
        let p = ptr.of(ref a)
        return ptr.read(ptr.offset(p, i))
    }
}
"""

# name -> (the program, the codes of its warnings, an edit of one module: (file, what is replaced, by what, the codes then))
WARNED = {
    "tasks that start programs": ({"low": STARTS, "main": "import low.{Failure, once}\n" + SCOPE}, ["W300"],
                                  ("low", "return try process.run(access, command, mut output, mut errors)", "return 1", [])),
    "tasks that do not yet": ({"low": STARTS, "main": "import low.{Failure, once, says}\n" + SCOPE.replace("once(", "says(")}, [],
                              ("low", "    print(\"only output\")\n    return 0", "    return try once(access)", ["W300"])),
    "tasks that start programs two modules away": (
        {"low": STARTS, "middle": PASSED_ON, "main": "import low.{Failure}\nimport middle.{again}\n" + SCOPE.replace("once(", "again(")}, ["W300"],
        ("middle", "return try once(access)", "return 2", [])),
    "one task that does not": ({"low": STARTS, "main": "import low.{Failure, once, says}\n" + SCOPE.replace("let b = try spawn group, once(", "let b = try spawn group, says(")}, [],
                               ("main", "says(host", "once(host", ["W300"])),
    "an imported type with a cleanup": ({"low": LOUD, "main": "import low.{loud}\nfn main() {\n    let a = loud()\n    print(1)\n}\n"}, ["W330"],
                                        ("low", "impl cleanup.Cleanup for Loud { fn cleanup(self: mut Loud) { print(self.n) } }\n", "", [])),
    "a record of such a type": ({"deep": LOUD, "low": "import deep.{Loud, loud}\npub type Held { a: Loud }\npub fn held() -> Held { return Held { a: loud() } }\n",
                                 "main": "import low.{held}\nfn main() {\n    let a = held()\n    print(1)\n}\n"}, ["W330"],
                                ("main", "    print(1)\n", "    print(a.a.n)\n", [])),
    "one copy of a generic function in two modules": (
        {"deep": LOUD + "pub fn drops(comptime T: Type, value: T) {\n    let held = move value\n    print(1)\n}\n", "low": "import deep.{drops, loud, Loud}\npub fn low() { drops(Loud, loud()) }\n",
         "main": "import deep.{drops, loud, Loud}\nimport low.{low}\nfn main() {\n    low()\n    drops(Loud, loud())\n}\n"}, ["W330"],
        ("low", "drops(Loud, loud())", "print(2)", ["W330"])),
    "unsafe code in an import": ({"low": RAW, "main": "import low.{load}\nfn main() {\n    unsafe { print(load(0)) }\n}\n"}, ["W378", "W370"],
                                 ("low", "ptr.offset(p, i)", "p", ["W370"])),
}
LOCKED = '[collections]\nlib = "lib"\n'
PRINTS = "pub fn act() { print(1) }\n"
QUIET = "pub fn act() { }\n"
ACTS = 'import "lib:low" as low\nfn main() { low.act() }\n'
UNSAFE = 'import "base:ptr"\npub fn act() {\n    let x = 1\n    unsafe { assert(ptr.read(ptr.of(ref x)) == 1) }\n}\n'
# name -> (crank.toml, the program, the code of its fault, the file and the text that are without it)
REFUSED = {
    "a use without permission": (LOCKED + "[permissions]\nproject = []\nlib = []\n", {"lib/low": PRINTS, "main": ACTS}, "E410", ("lib/low", QUIET)),
    "a use two modules away": (LOCKED + "[permissions]\nproject = []\nlib = []\n",
                               {"lib/deep": PRINTS.replace("act", "deep"), "lib/low": "import deep.{deep}\npub fn act() { deep() }\n", "main": ACTS}, "E410",
                               ("lib/deep", QUIET.replace("act", "deep"))),
    "a use of the project": ("[permissions]\nproject = []\n", {"low": PRINTS, "main": "import low.{act}\nfn main() { act() }\n"}, "E410", ("low", QUIET)),
    "unsafe without permission": (LOCKED, {"lib/low": UNSAFE, "main": ACTS}, "E805", ("lib/low", QUIET)),
}


def checked(entry):
    """whole() for any program: a few faults end the check of the types itself."""
    try: return whole(entry)
    except Fault as fault: return True, fault.diagnostics, [], []


def compared(store, entry, ordinary=None):
    """What the store said, "ok", "fault" or "whole", and how it differs from the ordinary check."""
    _as_a_new_process()
    try: found = store.check_resident()
    except WholeProgram: return "whole", None
    loaded, diagnostics, warnings, _ = ordinary or checked(entry)
    said, expected = (found.diagnostics, found.warnings), (diagnostics, warnings if found.warnings is not None else None)
    if isinstance(found, Refused): said, expected = (*said, found.loaded), (*expected, loaded)
    return "fault" if found.diagnostics else "ok", None if said == expected else (said, expected)


def taken_apart(path, folder, seed, modules=(2, 3), edits=True):
    """(what the store said, how it differs, the files) for a program of the corpus in several modules: first, and after an edit in each module."""
    chosen = random.Random(f"{seed} {path.relative_to(ROOT).as_posix()}")
    for count in modules:
        files = apart(path.read_text(encoding="utf-8"), chosen, count)
        if files is None: continue
        held = Path(tempfile.mkdtemp(dir=folder)).resolve()
        for file, text in files.items(): (held / file).write_text(text, encoding="utf-8")
        store, ordinary = FaultStore(held / "main.crk"), checked(held / "main.crk")
        yield *compared(store, held / "main.crk", ordinary), files
        for _ in range(2):  # written, then read
            found = cached(held / "main.crk", held / "cache")
            yield "whole" if found is None else "ok", None if found is None or found == ordinary[1:3] else (found, ordinary[1:3]), files
        for file in sorted(files) if edits else ():
            (held / file).write_text("// moved\n" + files[file], encoding="utf-8")
            yield *compared(store, held / "main.crk"), files


def cached(entry, folder):
    """The warnings of check --cache on, or None when it asks the ordinary check."""
    _as_a_new_process()
    found, _ = check_cached(entry, folder)
    return None if found is None else (found.diagnostics, found.warnings)


class UnnamedImportTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.folder = Path(held.name).resolve()

    def test_the_language_server_answers_as_the_ordinary_check(self):
        names = "a loop", "a loop two modules away", "== of a trait of the program", "a supertrait of a bound", "the end of a scope"
        warned = {name: (files, {"": edit[:3]}) for name, (files, _, edit) in WARNED.items() if "generic" not in name}
        for name, (files, wrong) in {**{name: CASES[name] for name in names}, **warned}.items():
            steps = [("open", "main", None), *(step for file, old, new in wrong.values() for step in (
                ("open", file, None), ("change", file, files[file].replace(old, new)), ("change", file, files[file]), ("save", file, None)))]
            said = []
            for options in ({}, {"stores": 0}):
                with tempfile.TemporaryDirectory(dir=self.folder) as folder:
                    editor = Editor(Path(folder), **options)
                    for file, text in files.items(): editor.path(file).write_text(text, encoding="utf-8")
                    said.append([json.dumps(editor.step(*step)).replace(Path(folder).name, "") for step in steps])
            with self.subTest(name):
                self.assertEqual(*said)
                self.assertIn('"diagnostics": []', said[0][0])

    def test_programs_of_the_repository_in_several_modules(self):
        """A sample. All of them: python3 tests/test_unnamed_imports.py --corpus [seed]"""
        chosen, groups, said = random.Random(1), {}, Counter()
        for path in corpus(): groups.setdefault(("impl " in path.read_text(encoding="utf-8"), "reject" in path.parts), []).append(path)
        sample = [path for _, group in sorted(groups.items()) for path in chosen.sample(group, 11)]

        def compare(path):
            for answer, differs, files in taken_apart(path, self.folder, 1, modules=(chosen.choice((2, 3)),)):
                said[answer] += 1
                with self.subTest(path.name, files=files): self.assertIsNone(differs)

        for path in sample: compare(path)
        # Some rejects cannot be split or require the whole program. Adding
        # a fixture changes the seeded draw, so top up diagnostic comparisons
        # from a bounded set of other rejects without dropping the original sample.
        if said["fault"] <= 10:
            remaining = [path for (_, reject), group in sorted(groups.items()) if reject
                         for path in group if path not in sample]
            for path in chosen.sample(remaining, min(len(remaining), 32)):
                compare(path)
                if said["fault"] > 10: break
        self.assertGreater(min(said["ok"], said["fault"]), 10, said)

    def answers(self, store, entry, cache):
        """The codes that the ordinary check gives, after a comparison with the session and with the files of --cache on, written and read."""
        ordinary = checked(entry)
        said, differs = compared(store, entry, ordinary)
        self.assertIsNone(differs)
        for _ in range(2):
            found = cached(entry, cache)
            if found is not None: self.assertEqual(found, tuple(ordinary[1:3]))
            else: self.assertTrue(ordinary[1] or said == "whole")
        return [diagnostic.code for diagnostic in (*ordinary[1], *ordinary[2])]

    def test_warnings_that_depend_on_an_import(self):
        for name, (files, codes, (edited, old, new, then)) in WARNED.items():
            folder = Path(tempfile.mkdtemp(dir=self.folder)).resolve()
            entry, cache = folder / "main.crk", folder / "cache"
            for file, text in files.items(): (folder / f"{file}.crk").write_text(text, encoding="utf-8")
            store = FaultStore(entry)
            with self.subTest(name):
                self.assertIn(old, files[edited])
                self.assertEqual(self.answers(store, entry, cache), codes)
                self.assertIsInstance(store.check_resident().warnings, list)  # not left to the ordinary check
                (folder / f"{edited}.crk").write_text(files[edited].replace(old, new), encoding="utf-8")
                self.assertEqual(self.answers(store, entry, cache), then)
                (folder / f"{edited}.crk").write_text("// moved\n" + files[edited], encoding="utf-8")
                self.assertEqual(self.answers(store, entry, cache), codes)

    def test_permissions_and_pins_of_an_import(self):
        def lock(): self.assertEqual(lock_command(folder, out=lambda line: None), 0)
        for name, (config, files, code, (edited, sound)) in REFUSED.items():
            folder = Path(tempfile.mkdtemp(dir=self.folder)).resolve()
            entry, cache = folder / "main.crk", folder / "cache"
            (folder / "lib").mkdir()
            (folder / "crank.toml").write_text(config, encoding="utf-8")
            for file, text in files.items(): (folder / f"{file}.crk").write_text(text, encoding="utf-8")
            with self.subTest(name):
                if "[collections]" in config: lock()
                store = FaultStore(entry)
                self.assertEqual(self.answers(store, entry, cache), [code])
                (folder / f"{edited}.crk").write_text(sound, encoding="utf-8")
                if "[collections]" in config:
                    self.assertEqual(self.answers(store, entry, cache), ["E802"])
                    lock()
                self.assertEqual(self.answers(store, entry, cache), [])
                (folder / f"{edited}.crk").write_text(files[edited], encoding="utf-8")
                if "[collections]" in config: lock()
                self.assertEqual(self.answers(store, entry, cache), [code])

    def programs(self):
        for name, (files, wrong) in CASES.items():
            folder = self.folder / str(len(list(self.folder.iterdir())))
            folder.mkdir()
            def write(changed): [(folder / f"{file}.crk").write_text(text, encoding="utf-8") for file, text in changed.items()]
            write(files)
            yield name, folder, files, wrong, write

    def test_the_session_answers_as_the_ordinary_check(self):
        for name, folder, files, wrong, write in self.programs():
            sound = "ok", None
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
                    ordinary = checked(entry)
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
