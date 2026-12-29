"""Each module is checked against the interfaces of its imports, with the diagnostics of the whole program."""
import os
import random
from pathlib import Path, PurePosixPath, PureWindowsPath
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Fault, Node, Ty  # noqa: E402
from crank_lang.frontend.modules import compile_path  # noqa: E402
from crank_lang.incremental import module_unit  # noqa: E402
from crank_lang.incremental.module_store import ModuleStore, WholeProgram  # noqa: E402
from crank_lang.incremental.module_unit import CheckedModule, ModuleUnit, names_in  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from crank_lang.semantics import host_uses  # noqa: E402
from crank_lang.semantics.affine import Affine  # noqa: E402
from crank_lang.semantics.drop_calls import _starts_program  # noqa: E402
from crank_lang.semantics.module_interface import Interface, compiled_by_importers  # noqa: E402
from tests import test_permissions  # noqa: E402

# File -> its variants. Every pair of variants differs in one thing that an importer may depend on.
PROJECT = {
    "deep.crk": [
        "", "// a comment\n", "fn unused() -> i32 { return 4 }\n",
        ("return a }", "return b }"), ("return x }", "print(x) return x }"), ("SIZE: usize = 3", "SIZE: usize = 4"),
        ("type Name = i32", "type Name = i64"), ("b: i32 }", "b: i32, c: i32 }"), ("u8, mut heap, 4)", "u8, mut space, 4)"),
        ("impl Show for Pair { fn show(self: ref Pair) -> i32 { return self.a } }", ""), ("pub fn note", "fn note"),
        ("return value }", "let held: T = value return held }"), ("impl Show", "impl cleanup.Cleanup for Pair { fn cleanup(self: mut Pair) { } }\nimpl Show"), ("{ return a == b }", "{ print(1) return a == b }"), ("x: i32) -> i32", "x: i64) -> i64"),
    ],
    "middle.crk": ["", "// b comment\n", ("return pick(a, b) }", "return pick(b, a) }"), ("import deep.{Name}", ""), ("sum(p: Pair)", "sum(p: ref Pair)")],
    "main.crk": ["", "// c comment\n", ("total: i32 = 1", "total: i32 = 2"), ("choose(a, own[0..])", "choose(own[0..], a)"), ("{ return note(1) }", "{ return 1 }")],
}
DEEP = '''import "base:mem"
import "base:cleanup"
pub const SIZE: usize = 3
pub type Name = i32
pub type Pair { a: i32, b: i32 }
pub type Key { x: i32 }
pub trait Show { fn show(self: ref Self) -> i32 }
impl Show for Pair { fn show(self: ref Pair) -> i32 { return self.a } }
pub fn pick(a: []u8, b: []u8) -> []u8 { return a }
pub fn note(x: i32) -> i32 { return x }
pub fn same(comptime T: Type, value: T) -> T { return value }
pub fn made(space: mut Arena) -> mem.Error!Buffer(u8) { mut heap = system_allocator() return buffer.reserve(u8, mut heap, 4) }
pub fn hashed(x: i32) -> u64 { return 7 as u64 }
pub fn agrees(a: i32, b: i32) -> bool { return a == b }
'''
MIDDLE = '''import deep.{pick, Pair}
import deep.{Name}
pub fn choose(a: []u8, b: []u8) -> []u8 { return pick(a, b) }
pub fn sum(p: Pair) -> i32 { return p.a + p.b }
'''
MAIN = '''import "base:mem"
import deep.{SIZE, Name, Pair, Show, note, same, made, hashed, agrees}
import middle.{choose}
keypolicy Number(i32) { hash: hashed, equal: agrees }
fn first(a: []u8) -> []u8 { let own = [2]u8 { 1, 2 } return choose(a, own[0..]) }
fn noted() -> i32 { return note(1) }
fn room() -> mem.ArenaError!Buffer(u8) { mut heap = system_allocator() mut space = try arena(mut heap, 64) return try made(mut space) }
fn sized() -> [SIZE]u8 { return [3]u8 { 1, 2, 3 } }
fn named(x: i32) -> Name { return x }
fn shown(p: ref Pair) -> i32 { return Show.show(p) }
fn main() {
    let total: i32 = 1
    let pair = Pair { a: total, b: same(i32, 2) }
    print(shown(pair), agrees(1, 2))
}
'''


def shown(diagnostics):
    return [(d.code, d.message, d.token.file, d.token.line, d.token.col, d.hint) for d in diagnostics]


def whole(path, warnings=None):
    """The diagnostics of the ordinary check; its warnings are added to the list warnings."""
    try:
        _, checker, diagnostics, _ = compile_path(path)
        if not diagnostics: lower(checker)
    except Fault as fault: return shown([fault.diagnostic])
    if warnings is not None and not diagnostics: warnings += shown(checker.warnings)
    return shown(diagnostics)


def contents(folder):
    """What the files of a small folder hold, without the caches of the compiler."""
    found = []
    for at, folders, files in os.walk(folder):
        if ".crank-cache" in folders: folders.remove(".crank-cache")
        for path in (Path(at) / name for name in folders + files):
            if path.is_symlink(): found.append((str(path.relative_to(folder)), os.readlink(path)))
            elif path.is_file(): found.append((str(path.relative_to(folder)), path.read_bytes()))
    return frozenset(found)


_WHOLE = {}


def whole_of(folder):
    """whole of folder/main.crk and its warnings. The tests go back to the same files again and again,
    each in a folder of its own; the ordinary check, which keeps nothing, runs once for the same files."""
    key = contents(folder)
    if key not in _WHOLE:
        warnings = []
        _WHOLE[key] = str(folder), whole(folder / "main.crk", warnings), warnings
    before, *answers = _WHOLE[key]
    return [[tuple(part.replace(before, str(folder)) if isinstance(part, str) else part for part in each) for each in answer]
            for answer in answers]


def alone(path):
    """What the store finds by itself: the first fault of a module, "ok", or why it needs the whole program."""
    store = ModuleStore(path)
    try: store.check_modules()
    except WholeProgram as reason:
        fault = reason.__cause__
        return shown([fault.diagnostic])[0] if isinstance(fault, Fault) else str(reason)
    return "ok"


from crank_lang.frontend.lockfile import lock_command


class LibraryOwnershipTests(unittest.TestCase):
    def test_bundled_ownership_uses_platform_path_components(self):
        for path_type, root in ((PurePosixPath, "/compiler"), (PureWindowsPath, r"C:\compiler")):
            with self.subTest(path_type=path_type), patch.object(host_uses, "Path", path_type):
                root = path_type(root)
                core, base = root / "core", root / "base"
                named = str(root / "project/main.crk")
                unclear = str(core / "unclear.crk")
                libraries = host_uses.Libraries({named: "project", unclear: host_uses.UNOWNED}, [core, base])
                self.assertIsNone(libraries.owner(str(core / "dir.crk")))
                self.assertIsNone(libraries.owner((core / "dir.crk").as_posix()))
                self.assertIsNone(libraries.owner(str(base / "nested/mem.crk")))
                self.assertEqual(libraries.owner(named), "project")
                for file in (str(root / "core-other/dir.crk"), str(core), unclear, ""):
                    self.assertEqual(libraries.owner(file), host_uses.UNOWNED)


class ImplementationReachTests(unittest.TestCase):
    def setUp(self):
        store = ModuleStore("main.crk")
        self.unit = ModuleUnit(store, store.entry, None)
        self.dep = CheckedModule("dep", "", (), {})
        self.unit.adopted["dep"] = self.dep
        self.unit.named.add("dep")

    def test_imports_select_facts_and_reuse_keys_without_rescanning(self):
        class Facts(dict):
            def __iter__(self):
                raise AssertionError("rescanned all imported functions")

            def __getitem__(self, key):
                if key == "unused": raise AssertionError("loaded unreachable facts")
                return super().__getitem__(key)

        self.dep.forms = {name: Node("fn", None, name) for name in ("last", "generic", "unused", "first")}
        self.dep.imported = Facts(last=1, unused=2, first=3)
        other = self.unit.adopted["other"] = CheckedModule("other", "", (), {})
        other.forms["unrelated"] = Node("fn", None, "unrelated")
        selected = self.unit._take_imports({"generic", "first", "last"})
        self.assertEqual([node.value for node in selected], ["last", "generic", "first"])
        self.assertEqual(self.unit.import_facts, {"last": 1, "first": 3})
        self.assertEqual(self.unit.used_forms, {"dep": {"last", "generic", "first"}, "other": set()})
        self.assertIsNot(selected[0], self.dep.forms["last"])

    def test_declaration_copies_share_leaves_and_isolate_nested_writes(self):
        ty = Ty("m1__Key")
        param = Node("param", None, "k", attrs={"type": ty})
        body = Node("name", None, "k")
        attrs = {"params": [param], "meta": (ty, {"constant": 1, "flags": [False, True]})}
        self.dep.forms["method"] = Node("fn", None, "method", [body], attrs)
        with patch.object(module_unit, "copy_form", wraps=module_unit.copy_form) as copy:
            first = self.dep.take("method")
            # Two non-leaf nodes, two lists, one tuple and one dictionary.
            self.assertEqual(copy.call_count, 6)
        self.assertIs(first.attrs["meta"][0], ty)
        self.assertIsInstance(first.attrs["meta"], tuple)
        first.attrs["params"][0].attrs["type"] = None
        first.attrs["params"].clear()
        first.attrs["meta"][1]["flags"].append(True)
        first.children[0].attrs["checked"] = True
        first.children[0].children.append(param)
        second = self.dep.take("method")
        self.assertIs(second.attrs["params"][0].attrs["type"], ty)
        self.assertEqual(second.attrs["meta"][1]["flags"], [False, True])
        self.assertEqual((second.children[0].attrs, second.children[0].children), ({}, []))

    def test_generic_body_copies_plain_children_without_recursive_dispatch(self):
        names = [Node("name", None, f"v{i}") for i in range(32)]
        nested = Node("name", None, ["private"])
        body = Node("call", None, children=[*names, nested])
        with patch.object(module_unit, "copy_form", wraps=module_unit.copy_form) as copy:
            result = module_unit.copy_form(body)
            # Just the call, the last child and its mutable value.
            self.assertEqual(copy.call_count, 3)
        for old, new in zip(names, result.children):
            self.assertEqual(new.value, old.value)
            self.assertIsNot(new, old)
            self.assertIsNot(new.attrs, old.attrs)
            self.assertIsNot(new.children, old.children)
        result.children[-1].value.append("changed")
        self.assertEqual(nested.value, ["private"])

    def test_shared_type_arguments_are_walked_once_without_recursive_hashing(self):
        class Counted(tuple):
            walks = 0

            def __iter__(self):
                self.walks += 1
                return super().__iter__()

        args = Counted((Ty("m1__Key"), Ty("slice", Ty("m1__Value"))))
        shared = Ty("m1__Map", args=args)
        nodes = [Node("param", None, attrs={"type": shared}) for _ in range(8)]
        with patch.object(Ty, "__hash__", side_effect=AssertionError("structural hash")):
            self.assertEqual(names_in([shared, nodes]), {"m1__Map", "m1__Key", "m1__Value"})
        self.assertEqual(args.walks, 1)

    def test_equal_array_lengths_can_still_require_different_imports(self):
        def array(symbol):
            term = Affine(0, ((symbol, 1),))
            return Ty("array", Ty("u8"), Affine(8).combine(term).combine(term, -1))

        left, right = array("m1__N"), array("m1__K")
        self.assertEqual(left, right)
        self.dep.forms = dict.fromkeys(("m1__N", "m1__K"))
        for order in ((left, right), (right, left)):
            self.assertEqual(self.unit._reached(order), {"m1__N", "m1__K"})

    def test_chain_resumes_each_holder_once_and_shares_trait_lookup(self):
        class Counted(list):
            visits = 0

            def __iter__(self):
                for name in super().__iter__():
                    self.visits += 1
                    yield name

        dep = self.dep
        dep.forms["m1__T0"] = None
        for n in range(12):
            method, next_type = f"method{n}", f"m1__T{n + 1}"
            dep.forms[method] = dep.forms[next_type] = None
            dep.implementations[method] = "base_trait", Counted([f"m1__T{n}", "m1__T0"])
            dep.mentions[method] = {next_type}
        with patch.object(self.unit, "_shipped", return_value=True) as shipped:
            self.assertEqual(self.unit._reached(["m1__T0"]), set(dep.forms))
            shipped.assert_called_once_with("base_trait")
        self.assertEqual([holder.visits for _, holder in dep.implementations.values()], [2] * 12)

    def test_dispatcher_wakes_after_trait_and_holders_but_a_cycle_cannot_start_itself(self):
        dep = self.dep
        dep.forms = dict.fromkeys(("first", "dispatch", "second", "A", "B", "left", "right"))
        dep.implementations = {
            "first": ("m1__Root", None),
            "dispatch": ("private_trait", None),
            "second": ("private_trait", ["A", "B", "unowned"]),
            "left": ("private_trait", ["right"]),
            "right": ("private_trait", ["left"]),
        }
        dep.mentions = {"first": {"private_trait", "A"}, "dispatch": {"B"}}
        self.unit.trait_table = {}
        self.assertEqual(self.unit._reached(["m1__Root"]), {"first", "dispatch", "second", "A", "B"})
        dep.mentions["dispatch"].clear()
        self.assertEqual(self.unit._reached(["m1__Root"]), {"first", "dispatch", "A"})
        self.unit.named.clear()
        self.assertEqual(self.unit._reached(["m1__Root"]), set())


class ModuleStoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.write("deep.crk", DEEP); self.write("middle.crk", MIDDLE); self.write("main.crk", MAIN)
        self.store = ModuleStore(self.folder / "main.crk")

    def write(self, name, text):
        (self.folder / name).write_text(text)

    def vary(self, name, variant):
        text = {"deep.crk": DEEP, "middle.crk": MIDDLE, "main.crk": MAIN}[name]
        if isinstance(variant, tuple):
            self.assertEqual(text.count(variant[0]), 1, variant)
            self.write(name, text.replace(*variant))
        else: self.write(name, variant + text)

    def check(self):
        """One check of the store, compared with an ordinary one; the names of the modules it read again."""
        found, (expected, warnings) = self.store.check(), whole_of(self.folder)
        self.assertEqual(shown(found.diagnostics), expected)
        if not expected: self.assertEqual(shown(found.warnings), warnings)
        # The store must also come to the verdict by itself.
        self.assertEqual(found.whole is not None, bool(expected), found.whole)
        return [Path(path).stem for path in found.modules]

    def test_only_what_an_edit_reaches_is_checked(self):
        self.assertEqual(self.check()[-3:], ["deep", "middle", "main"])
        self.assertEqual(self.check(), [])
        for name, variant, expected in (
                ("main.crk", ("total: i32 = 1", "total: i32 = 2"), ["main"]),
                ("middle.crk", "// moved\n", ["middle"]),
                ("deep.crk", "fn unused() -> i32 { return 4 }\n", ["deep"]),
                ("deep.crk", ("return x }", "let y = x return y }"), ["deep"]),
                ("deep.crk", ("return x }", "print(x) return x }"), ["deep", "main"]),
                ("deep.crk", ("return value }", "let held: T = value return held }"), ["deep", "main"]),
                ("deep.crk", ("SIZE: usize = 3", "SIZE: usize = 1 + 2"), ["deep"])):
            with self.subTest(name, variant=variant):
                self.vary(name, variant)
                self.assertEqual(self.check(), expected)
                self.vary(name, "")
                self.check()

    def test_each_fact_of_a_body_reaches_the_importers(self):
        for old, new, code in (("return a }", "return b }", "E171"), ("u8, mut heap, 4)", "u8, mut space, 4)", "E172"),
                               ("{ return a == b }", "{ print(1) return a == b }", "E185")):
            with self.subTest(new):
                self.check()
                self.vary("deep.crk", (old, new))
                self.assertEqual(whole(self.folder / "main.crk")[0][0], code)
                self.check()
                self.vary("deep.crk", "")
                self.check()

    def test_warnings_stay_with_their_place(self):
        # The copy for Loud is made by main.crk, and its warning stands in deep.crk.
        self.write("deep.crk", 'pub fn held(comptime T: Type, value: T) { let kept = move value }\npub fn plain() { unsafe { print(2) } }\n')
        self.write("middle.crk", 'import "base:cleanup"\npub type Loud { n: i32 }\nimpl cleanup.Cleanup for Loud { fn cleanup(self: mut Self) { print(self.n) } }\n')
        main = ('import deep.{held, plain}\nimport middle.{Loud}\nfn main() {\n    let first = Loud { n: 1 }\n    unsafe { print(1) }\n'
                '    held(Loud, Loud { n: 2 })\n    plain()\n}\n')
        self.write("main.crk", main)
        self.assertEqual(self.check()[-3:], ["cleanup", "middle", "main"])
        places = [(Path(d.token.file).name, d.token.line, d.code) for d in self.store.check().warnings]
        self.assertEqual(places, [("deep.crk", 1, "W330"), ("deep.crk", 2, "W370"), ("main.crk", 4, "W330"), ("main.crk", 5, "W370")])
        self.assertEqual(self.check(), [])
        self.write("deep.crk", "// moved\n" + (self.folder / "deep.crk").read_text())
        self.assertEqual(self.check(), ["deep", "main"])
        self.write("main.crk", main.replace("held(Loud, Loud { n: 2 })", ""))
        self.assertEqual(self.check(), ["main"])
        self.assertEqual(len(self.store.check().warnings), 3)

    def test_shared_imports_are_adopted_once_but_keep_their_direct_edges(self):
        self.write("deep.crk", "pub fn number() -> i32 { return 7 }\n")
        for stem in ("left", "right"):
            self.write(stem + ".crk", f"import deep.{{number}}\npub fn {stem}_value() -> i32 {{ return number() }}\n")
        main = ("import left.{left_value}\nimport right.{right_value}\nimport deep.{number}\n"
                "fn main() { print(left_value() + right_value() + number()) }\n")
        self.write("main.crk", main)
        self.assertEqual(self.check(), ["deep", "left", "right", "main"])
        self.write("main.crk", "// edit\n" + main)
        with patch.object(ModuleUnit, "_adopt", autospec=True, side_effect=ModuleUnit._adopt) as adopted:
            self.assertEqual(self.check(), ["main"])
        # Cache verification checks a fresh graph too. Each entry unit
        # must adopt the shared leaf once and retain the direct import.
        entries = {}
        for call in adopted.call_args_list:
            unit, module = call.args
            if unit.path == self.store.entry:
                entries.setdefault(unit, []).append(module.path.stem)
        self.assertTrue(entries)
        for unit, names in entries.items():
            self.assertEqual(names, ["deep", "left", "right"])
            entry = unit.store.modules[unit.path]
            self.assertEqual([path.stem for path in entry.direct], ["left", "right", "deep"])
        self.assertEqual(self.check(), [])

    def test_stable_reach_only_compares_replaced_modules(self):
        self.write("deep.crk", "pub fn number() -> i32 { return 7 }\n")
        self.write("middle.crk", "import deep.{number}\npub fn answer() -> i32 { return number() }\n")
        self.write("main.crk", "import middle.{answer}\nfn main() { print(answer()) }\n")
        self.assertEqual(self.check(), ["deep", "middle", "main"])
        with patch.object(CheckedModule, "reads_the_same", autospec=True,
                          side_effect=CheckedModule.reads_the_same) as compared:
            self.assertEqual(self.check(), [])
            compared.assert_not_called()
            self.write("deep.crk", "pub fn number() -> i32 { return 8 }\n")
            self.assertEqual(self.check(), ["deep"])
            self.assertEqual([(call.args[0].path.stem, call.args[1].stem) for call in compared.call_args_list],
                             [("middle", "deep"), ("main", "deep")])
            compared.reset_mock()
            self.assertEqual(self.check(), [])
            compared.assert_not_called()

    def test_removing_a_transitive_import_discards_its_warning(self):
        leaf = 'pub fn number() -> i32 { unsafe { print(7) } return 7 }\n'
        middle = 'import deep.{number}\npub fn answer() -> i32 { return number() }\n'
        self.write("deep.crk", leaf)
        self.write("middle.crk", middle)
        self.write("main.crk", 'import middle.{answer}\nfn main() { print(answer()) }\n')
        self.assertEqual(self.check(), ["deep", "middle", "main"])
        self.assertEqual([d.code for d in self.store.check().warnings], ["W370"])

        self.write("middle.crk", 'pub fn answer() -> i32 { return 9 }\n')
        self.assertEqual(self.check(), ["middle", "main"])
        self.assertEqual(self.store.check().warnings, [])
        # An edit of the orphan cannot affect a warm request.
        self.write("deep.crk", 'pub fn broken(\n')
        self.assertEqual(self.check(), [])

        self.write("deep.crk", leaf)
        self.write("middle.crk", middle)
        self.assertIn("middle", self.check())
        self.assertEqual([d.code for d in self.store.check().warnings], ["W370"])

    def walk(self, steps):
        choice = random.Random(20261214)
        for step in range(steps):
            name = choice.choice(sorted(PROJECT))
            variant = choice.choice(PROJECT[name])
            self.vary(name, variant)
            with self.subTest(step=step, file=name, variant=variant): self.check()

    def test_random_edits_agree_with_the_whole_program(self):
        self.walk(80)

    def test_every_edit_and_its_return_agree_with_the_whole_program(self):
        self.check()
        for name, variants in PROJECT.items():
            for variant in variants:
                with self.subTest(file=name, variant=variant):
                    self.vary(name, variant)
                    self.check()
                    self.vary(name, "")
                    self.check()

    def test_the_edits_find_a_missing_fact(self):
        real = CheckedModule.facts_of
        for group in ("declared", "borrow", "key_policy"):
            with self.subTest(group), patch.object(CheckedModule, "facts_of", lambda module, name: {**real(module, name), group: None}):
                result = unittest.TestResult()
                case = type(self)("test_every_edit_and_its_return_agree_with_the_whole_program")
                case.run(result)
                self.assertTrue(result.failures)

    def test_import_depth_counts_an_edge_to_an_already_checked_module(self):
        from crank_lang.incremental.module_faults import FaultStore

        def edge(number):
            return f"import file{number}.{{value{number}}}\n"

        def write(number, child=None):
            prefix = edge(child) if child else ""
            self.write(f"file{number}.crk", prefix + f"pub fn value{number}() -> i32 {{ return 1 }}\n")

        # Warm two shorter chains. Joining them places file128 at the
        # limit. file129 is already visited before the chain starts.
        for number in range(1, 130):
            write(number, None if number in (64, 128, 129) else number + 1)
        imports = edge(129) + edge(1) + edge(65)
        self.write("main.crk", imports + "fn main() {}\n")
        self.store = FaultStore(self.folder / "main.crk")
        self.check()
        write(64, 65)
        self.check()
        write(128, 129)
        for body in ("", "", 'let bad: i32 = "wrong"'):
            self.write("main.crk", imports + "fn main() { " + body + " }\n")
            found = self.store.check()
            self.assertEqual(shown(found.diagnostics), whole(self.store.entry))
            self.assertEqual(found.diagnostics[0].code, "E201")
        # Visiting the midpoint first shortens discovery without
        # changing any of the edges below the entry.
        self.write("main.crk", edge(129) + edge(65) + edge(1) + "fn main() {}\n")
        self.check()
        self.assertEqual(self.check(), [])

    def test_a_new_file_can_stand_in_front_of_an_import(self):
        self.check()
        (self.folder / "deep.crk").rename(self.folder / "other.crk")
        self.check()
        (self.folder / "other.crk").rename(self.folder / "deep.crk")
        self.write("deep.crk", DEEP + "import middle.{choose}\n")
        self.check()

    def test_an_edit_that_keeps_the_length_and_the_time_is_seen(self):
        path = self.folder / "deep.crk"
        self.check()
        held = path.stat()
        self.vary("deep.crk", ("return a }", "return b }"))
        os.utime(path, ns=(held.st_atime_ns, held.st_mtime_ns))
        self.assertEqual((path.stat().st_size, path.stat().st_mtime_ns), (held.st_size, held.st_mtime_ns))
        self.check()
        self.assertEqual(self.store.check().diagnostics[0].code, "E171")

    def test_a_link_that_moves_names_another_module(self):
        for name, body in (("one", "return 1"), ("two", "print(2) return 2")):
            (self.folder / name).mkdir()
            self.write(f"{name}/value.crk", f"pub fn value() -> i32 {{ {body} }}\n")
        self.write("main.crk", "import link.value.{value}\nfn main() { print(value()) }\n")
        link = self.folder / "link"
        try: link.symlink_to("one", target_is_directory=True)
        except OSError: self.skipTest("no links here")
        self.assertEqual(self.check(), ["value", "main"])
        link.unlink(); link.symlink_to("two", target_is_directory=True)
        self.assertEqual(self.check(), ["value", "main"])
        # The same for a link to the file alone.
        link.unlink(); link.mkdir()
        (link / "value.crk").symlink_to("../one/value.crk")
        self.check()
        self.assertEqual(self.check(), [])
        (link / "value.crk").unlink(); (link / "value.crk").symlink_to("../missing.crk")
        self.check()

    def test_a_file_resolves_as_the_library_resolves_it(self):
        (self.folder / "real/deep").mkdir(parents=True)
        self.write("real/deep/a.crk", "")
        links = {"folder": "real", "folder/deep/file.crk": "a.crk", "chain": "folder/deep", "dangling.crk": "nothing.crk", "loop": "loop"}
        try:
            for name, target in links.items(): (self.folder / name).symlink_to(target)
        except OSError: self.skipTest("no links here")
        store = ModuleStore(self.folder / "main.crk")
        store.check_modules()
        for path in (*(self.folder / spelled for spelled in (
                "real/deep/a.crk", "folder/deep/a.crk", "chain/a.crk", "chain/file.crk", "chain/../a.crk", "chain/..", "chain", "main.crk",
                "dangling.crk", "missing/b.crk", "real/deep/b.crk", "loop", "loop/a.crk")), Path("a.crk"), Path("/")):
            with self.subTest(str(path)): self.assertEqual(store._file(path), path.resolve())

    def test_a_file_that_comes_or_goes_changes_what_an_import_names(self):
        self.check()
        for target in ("native", "wasm"):
            self.write(f"deep.{target}.crk", DEEP)
            found = self.store.check()
            self.assertEqual([d.code for d in found.diagnostics], ["E298"], target)
            self.assertEqual(shown(found.diagnostics), whole(self.folder / "main.crk"))
            (self.folder / f"deep.{target}.crk").unlink()
            self.check()
        (self.folder / "middle.crk").unlink()
        self.assertEqual([d.code for d in self.store.check().diagnostics], ["E202"])
        self.write("middle.crk", MIDDLE)
        self.check()

    def test_redirecting_the_import_behind_a_public_alias(self):
        self.write("deep.crk", "pub type Name = i32\n")
        self.write("other.crk", "pub type Name = i64\n")
        self.write("main.crk", "import middle.{Forward}\nfn id(x: Forward) -> i32 { return x }\nfn main() {}\n")
        for target in ("deep", "other", "deep"):
            self.write("middle.crk", f"import {target}.{{Name}}\npub type Forward = Name\n")
            found = self.store.check()
            self.assertEqual([d.code for d in found.diagnostics], ["E103"] if target == "other" else [])
            self.assertEqual(shown(found.diagnostics), whole(self.folder / "main.crk"))

    def test_removing_a_collection_used_by_an_unchanged_dependency(self):
        (self.folder / "lib").mkdir()
        settings = '[collections]\nlib = "lib"\n'
        self.write("crank.toml", settings)
        self.write("lib/loud.crk", "pub fn act() { print(1) }\n")
        self.write("middle.crk", 'import "lib:loud"\npub fn relay() { loud.act() }\n')
        self.write("main.crk", "import middle.{relay}\nfn main() { relay() }\n")
        self.assertEqual(lock_command(self.folder, out=lambda line: None), 0)
        self.check()
        self.assertEqual(self.check(), [])
        self.write("crank.toml", '[collections]\nother = "lib"\n')
        found = self.store.check()
        self.assertEqual([d.code for d in found.diagnostics], ["E291"])
        self.assertEqual(shown(found.diagnostics), whole(self.folder / "main.crk"))
        self.write("crank.toml", settings)
        self.check()

    def test_the_lock_and_the_settings_are_read_for_every_request(self):
        def settings(folder="lib", permissions=""):
            self.write("crank.toml", f'[collections]\nlib = "{folder}"\n{permissions}')

        def lock(): self.assertEqual(lock_command(self.folder, out=lambda line: None), 0)

        def code():
            self.check()
            found = [d.code for d in self.store.check().diagnostics]
            return found[0] if found else None
        for folder, body in (("lib", "print(1)"), ("other", "")):
            (self.folder / folder).mkdir()
            self.write(f"{folder}/loud.crk", f"pub fn act() {{ {body} }}\n")
        self.write("main.crk", 'import "lib:loud"\nfn main() { loud.act() }\n')
        settings(); lock()
        self.assertIsNone(code())
        # The lock alone changes, then goes, then comes back.
        path = self.folder / "crank.lock"
        held = path.read_text()
        self.assertIn("loud.crk", held)
        path.write_text(held.replace("loud.crk", "calm.crk")); self.assertEqual(code(), "E802")
        path.unlink(); self.assertEqual(code(), "E802")
        path.write_text(held); self.assertIsNone(code())
        # A file of the root changes behind its lock.
        self.write("lib/loud.crk", "pub fn act() { print(2) }\n"); self.assertEqual(code(), "E802")
        self.write("lib/loud.crk", "pub fn act() { print(1) }\n"); self.assertIsNone(code())
        # A table of permissions comes, changes and goes.
        settings(permissions="[permissions]\nproject = []\nlib = []\n"); lock(); self.assertEqual(code(), "E410")
        settings(permissions='[permissions]\nproject = ["output"]\nlib = ["output"]\n'); lock(); self.assertIsNone(code())
        settings(permissions="[permissions]\nproject = []\nlib = []\n"); lock(); self.assertEqual(code(), "E410")
        # The same import names a file of another folder.
        settings("other", "[permissions]\nproject = []\nlib = []\n"); lock(); self.assertIsNone(code())
        self.assertIn(self.folder / "other/loud.crk", self.store_modules())
        settings(); lock(); self.assertIsNone(code())
        self.assertIn(self.folder / "lib/loud.crk", self.store_modules())

    def test_a_copied_body_brings_its_forms_along(self):
        # main.crk spells none of them: the copies that it makes hold a form of time.*, or a type of the native target.
        self.write("deep.crk", "pub fn span(comptime T: Type, value: T) -> T { print(time.as_nanos(time.from_nanos(5))) return value }\n")
        self.write("main.crk", "import deep.{span}\nfn main() { print(span(i32, 2)) }\n")
        self.assertEqual(self.check()[-1:], ["main"])
        self.write("main.crk", "import deep.{span}\nfn main() { print(span(i32, 3)) }\n")
        self.assertEqual(self.check(), ["main"])

    def test_a_type_of_the_native_target_below_needs_the_whole_program(self):
        self.write("deep.crk", "pub fn kept(comptime T: Type, heap: mut NativeAllocator, value: T) -> T { return value }\n")
        self.write("main.crk", "import deep.{kept}\nfn main() { }\nfn idle(heap: mut NativeAllocator) -> i32 { return kept(i32, mut heap, 1) }\n")
        found = self.store.check()
        self.assertEqual((found.whole, shown(found.diagnostics)), ("native only", whole(self.folder / "main.crk")))

    def test_another_spelling_of_an_import_gives_the_module_another_name(self):
        self.write("crank.toml", '[collections]\nlib = "lib"\n')
        (self.folder / "lib").mkdir()
        self.write("lib/loud.crk", "pub fn act() { print(1) }\n")
        self.assertEqual(lock_command(self.folder, out=lambda line: None), 0)
        for text in ('import "lib:loud"\nfn main() { loud.act() }\n', "import lib.loud.{act}\nfn main() { act() }\n") * 2:
            self.write("main.crk", text)
            self.assertEqual(self.check(), ["loud", "main"])  # its interface holds the name
            self.assertEqual(self.check(), [])

    def store_modules(self):
        store = ModuleStore(self.folder / "main.crk") if not isinstance(self.store, ModuleStore) else self.store
        store.check_modules()
        return store.modules

    def test_a_module_runs_the_passes_of_its_own_forms_and_of_those_below(self):
        self.write("deep.crk", 'import "base:mem"\npub error Fault { include mem.Error, Odd = "odd" }\n'
                   "pub fn told(comptime T: Type, value: T, why: Fault) -> str { return error_message(why) }\n"
                   "pub fn act(x: i32) -> Fault!i32 { if x > 3 { fail Fault.Odd } return x }\n")
        self.write("middle.crk", "pub fn wait(cancel: task.Cancel) -> bool { return true }\n")
        main = ("import deep.{act, told, Fault}\nimport middle.{wait}\nfn kind(why: Fault) -> i32 { match why { Fault.Odd { return 1 } _ { return 2 } } }\n"
                "fn main() {\n    let r = act(2) catch |why| { print(told(i32, 1, why), kind(why)) return }\n    print(r)\n}\n")
        self.write("main.crk", main)
        self.assertEqual(self.check()[-1:], ["main"])
        for old, new, code in (("return 1 }", "return 3 }", None), (" _ { return 2 }", "", "E192"), ("told(i32, 1, why)", "error_name(why)", None)):
            with self.subTest(new):
                for text in (main.replace(old, new), main):
                    self.write("main.crk", text)
                    self.assertEqual(self.check(), ["main"] if text is main or code is None else [])
                    self.assertEqual([d.code for d in self.store.check().diagnostics][:1], [code] if code and text is not main else [])

    def test_many_copies_need_no_whole_program(self):
        for name, sizes in (("left", range(1, 140)), ("right", range(130, 270))):
            calls = "\n".join(f"    total += size([{n}]u8 {{ {', '.join(['0'] * n)} }})" for n in sizes)
            self.write(f"{name}.crk", f"import deep.{{size}}\npub fn {name}() -> usize {{\n    mut total: usize = 0\n{calls}\n    return total\n}}\n")
        self.write("deep.crk", "pub fn size(comptime N: usize, value: [N]u8) -> usize { return N }\n")
        self.write("main.crk", "import left.{left}\nimport right.{right}\nfn main() { print(left(), right()) }\n")
        self.check()
        self.assertIsNone(self.store.check().whole)
        self.assertEqual(whole(self.folder / "main.crk"), [])

    def test_private_traits_in_exported_generics_keep_their_module_identity(self):
        def library(name, ty, value):
            return ("trait Payload { fn empty() -> Self }\n"
                    f"impl Payload for {ty} {{ fn empty() -> Self {{ return {value} }} }}\n"
                    f"pub fn {name}(comptime T: Type) -> T where T: Payload {{ return Payload.empty(T) }}\n")

        self.write("deep.crk", library("number", "i32", "0"))
        self.write("middle.crk", library("other", "i32", "1"))
        self.write("main.crk", "import deep.{number}\nimport middle.{other}\n"
                   "fn main() { print(number(i32), other(i32)) }\n")
        self.assertEqual(self.check(), ["deep", "middle", "main"])
        self.assertEqual(self.check(), [])
        interface = Interface(self.folder / "deep.crk")
        for dispatcher in ("Payload__", "Payload__empty"):
            self.assertEqual(interface.items[dispatcher]["declared"]["access"], "private")
        # Changing one private impl invalidates the caller. The other
        # module's identically spelled trait cannot satisfy the bound.
        self.write("deep.crk", library("number", "bool", "false"))
        expected = whole(self.folder / "main.crk")
        self.assertEqual(expected[0][0], "E223")
        with self.assertRaises(WholeProgram) as caught:
            self.store.check_modules()
        self.assertEqual(shown([caught.exception.__cause__.diagnostic]), expected)
        self.write("main.crk", "import deep.{Payload}\nfn main() {}\n")
        self.assertEqual(alone(self.folder / "main.crk")[0], "E204")

    def test_typed_channels_need_no_whole_program_fallback(self):
        self.assertEqual(alone(ROOT / "tests/pass/sync-channel-typed.crk"), "ok")
        self.assertEqual(alone(ROOT / "tests/pass/sync-float.crk"), "ok")
        for suffix, code in (("record", "E223"), ("string", "E223"), ("type", "E361")):
            with self.subTest(suffix):
                path = ROOT / f"tests/reject/sync-channel-{suffix}.crk"
                expected = whole(path)[0]
                self.assertEqual(expected[0], code)
                self.assertEqual(alone(path), expected)

    def test_a_chain_of_copies_through_two_modules(self):
        self.write("deep.crk", "pub fn g(comptime T: Type, n: i32) -> i32 { if n == 0 { return 0 } return h(Box(T), n - 1) }\n"
                   "pub type Box(comptime T: Type) { value: T }\npub fn h(comptime T: Type, n: i32) -> i32 { return g(T, n) }\n")
        self.write("middle.crk", "import deep.{g}\npub fn f(comptime T: Type, n: i32) -> i32 { return g(T, n) }\n")
        self.write("main.crk", "import middle.{f}\nfn main() { print(f(i32, 3)) }\n")
        found = self.store.check()
        self.assertEqual((found.whole, [d.code for d in found.diagnostics]), ("E183", ["E183"]))
        self.assertEqual(shown(found.diagnostics), whole(self.folder / "main.crk"))

    def test_files_for_one_target_need_the_whole_program(self):
        named = 'pub fn name() -> str {{ return "{}" }}\n'
        for target in ("native", "wasm"): self.write(f"system.{target}.crk", named.format(target))
        self.write("main.crk", "import system.{name}\nfn main() { print(name()) }\n")
        found = self.store.check()
        self.assertIsNotNone(found.whole)
        self.assertEqual(found.diagnostics, [])
        self.write("system.wasm.crk", "pub fn name() {}\n")
        for entry in ("main.crk", "system.native.crk"):
            found = ModuleStore(self.folder / entry).check()
            self.assertEqual([d.code for d in found.diagnostics], ["E299"], entry)

    def spawning(self, second="right", made="mut space = try arena(mut heap, 64)", of="space"):
        """main lends two buffers to a function of both.crk, which gives each to a task."""
        self.write("both.crk", "import \"base:mem\"\npub error Error { include task.Error, include mem.Error, include mem.ArenaError }\n"
                   "fn add(bytes: mut Buffer(u8)) -> mem.Error!void { try buffer.grow(mut bytes, 100) }\n"
                   "pub fn both(left: mut Buffer(u8), right: mut Buffer(u8)) -> Error!void {\n"
                   "    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {\n"
                   f"        let a = try spawn tasks, add(mut left)\n        let b = try spawn tasks, add(mut {second})\n    }}\n}}\n")
        self.write("main.crk", "import both.{Error, both}\nfn main() -> Error!void {\n    mut heap = system_allocator()\n"
                   f"    {made}\n    mut left = try buffer.reserve(u8, mut {of}, 4)\n    mut right = try buffer.reserve(u8, mut {of}, 4)\n    try both(mut left, mut right)\n}}\n")
        return self.store.check()

    def test_tasks_need_no_whole_program(self):
        found = self.spawning(made="", of="heap")
        self.assertEqual((found.whole, found.diagnostics), (None, []))
        self.assertEqual(whole(self.folder / "main.crk"), [])
        # Two tasks with one buffer is a fault of both.crk, whoever calls it.
        found = self.spawning(second="left", made="", of="heap")
        self.assertEqual([d.code for d in found.diagnostics], ["E172"])
        self.assertEqual(shown(found.diagnostics), whole(self.folder / "main.crk"))

    def test_the_arena_of_a_task_comes_from_the_callers(self):
        # The two buffers lie in one arena, which only main knows. The fault is in both.crk.
        found = self.spawning()
        self.assertEqual((found.whole, [d.code for d in found.diagnostics]), ("arena of a task", ["E172"]))
        self.assertEqual(shown(found.diagnostics), whole(self.folder / "main.crk"))

    def test_a_deadline_gives_the_clock_to_every_check(self):
        self.write("crank.toml", "[collections]\nlib = \"lib\"\n[permissions]\nproject = [\"clock\"]\nlib = []\n")
        (self.folder / "lib").mkdir()
        self.write("lib/work.crk", "pub error Error { include task.Error }\npub fn work(cancel: task.Cancel) -> Error!void { try task.check(cancel) }\n")
        self.assertEqual(lock_command(self.folder, out=lambda line: None), 0)  # lib is read only under a crank.lock (E802)
        deadline = "time.cancel_after(tasks, time.monotonic(host), time.from_nanos(1000))"
        for line in (deadline, ""):
            self.write("main.crk", "import \"lib:work\"\nfn main(host: Host) -> work.Error!void {\n"
                       "    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {\n"
                       f"        {line}\n        let cancel = task.cancel_token(tasks)\n        let a = try spawn tasks, work.work(cancel)\n    }}\n}}\n")
            found = self.store.check()
            self.assertEqual(shown(found.diagnostics), whole(self.folder / "main.crk"))
            self.assertEqual(found.whole, "deadline under permissions" if line else None)

    def test_a_deadline_beside_its_checks_is_checked_alone(self):
        # The module that arms the deadline is the only one that reads the clock, so no split.
        self.write("crank.toml", "[collections]\nlib = \"lib\"\n[permissions]\nproject = [\"clock\"]\nlib = []\n")
        (self.folder / "lib").mkdir()
        self.write("lib/work.crk", "pub error Error { include task.Error }\npub fn work() -> Error!void {}\n")
        self.assertEqual(lock_command(self.folder, out=lambda line: None), 0)  # lib is read only under a crank.lock (E802)
        self.write("main.crk", "import \"lib:work\"\nfn main(host: Host) -> work.Error!void {\n"
                   "    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {\n"
                   "        time.cancel_after(tasks, time.monotonic(host), time.from_nanos(1000))\n        let cancel = task.cancel_token(tasks)\n"
                   "        try task.check(cancel)\n        let a = try spawn tasks, work.work()\n    }\n}\n")
        found = self.store.check()
        self.assertEqual(shown(found.diagnostics), whole(self.folder / "main.crk"))
        self.assertEqual((found.whole, found.diagnostics), (None, []))

    def test_a_unit_holds_no_body_of_another_module(self):
        seen = []
        real = ModuleUnit.check

        def check(unit, program, **options):
            for node in program.children:
                if node.attrs.get("module_id") != unit.number and node.kind == "fn" and not compiled_by_importers(node):
                    seen.append(node.value)
                    self.assertEqual(node.children, [], node.value)
            return real(unit, program, **options)
        with patch.object(ModuleUnit, "check", check): self.check()
        self.assertTrue(seen)

    def test_interfaces_are_those_of_the_whole_program(self):
        # The facts of a module from the facts of its imports, against the facts from all their bodies.
        # One store for all of them: it checks a module once, as after an edit of main.crk.
        compared, started, store = set(), 0, self.store
        self.write("crank.toml", '[permissions]\nproject = []\n')  # the uses of the host are facts only under a table
        for path in sorted((ROOT / "core").glob("*.crk")):
            self.write("main.crk", f'import "core:{path.stem}" as it\nfn main() {{ }}\n')
            self.assertIsNone(store.check().whole, path.stem)
            for file, module in store.modules.items():
                if file in compared or file.parent == self.folder: continue
                compared.add(file)
                interface = Interface(file)
                expected, ir = interface.items, lower(compile_path(file)[1])
                starters = {interface.stable(called) for called, function in ir.functions.items() if _starts_program(function, ir)}
                for name in module.forms:
                    found, item = module.facts_of(name), expected[module.stable(name)]
                    whole_facts = {"declared": {key: held for key, held in item["declared"].items() if key not in {"access", "facts"}}}
                    if "borrow" in found: whole_facts |= {"borrow": item["borrow"], "host": item["effects"]["host"], "key_policy": item["effects"]["key_policy"],
                                                              "allocator": {key: item["effects"][key] for key in ("allocates_from", "constructs", "unknown_foreign")},
                                                              "starts_program": module.stable(name) in starters}
                    with self.subTest(file.stem, item=name): self.assertEqual({**found, "host": sorted(found["host"])} if "host" in found else found, whole_facts)
                started += len(starters)
        self.assertGreater(len(compared), 30)
        self.assertGreater(started, 3)  # those of core:process at least

    def test_a_table_of_permissions_gives_the_verdict_of_the_whole_program(self):
        stores, verdicts = {}, []

        def compared(path):
            # One store lives through all the programs and tables of a test, and must decide by itself.
            store = stores.setdefault(path, ModuleStore(path))
            found, expected = store.check(), whole(path)
            self.assertEqual(shown(found.diagnostics), expected, found.whole)
            if found.whole not in {"closure_in", "own fn", "C interface"}:
                self.assertEqual(found.whole is not None, bool(expected), found.whole)
                verdicts.append(expected[0][0] if expected else "ok")
            return compile_path(path)
        names = ("every_name_is_refused_and_allowed", "every_row_of_the_rules", "a_missing_line_is_an_empty_list_and_unused_code_is_free",
                 "the_import_decides_who_owns_a_module", "a_module_without_a_certain_owner_is_refused", "an_entry_file_of_a_library_is_the_library")
        with patch.object(test_permissions, "compile_path", compared):
            for name in names:
                stores.clear()
                result = unittest.TestResult()
                test_permissions.PermissionsTests(f"test_{name}").run(result)
                self.assertEqual([text for _, text in (*result.failures, *result.errors)], [], name)
        self.assertEqual({code: verdicts.count(code) > 10 for code in ("ok", "E410", "E414")}, {"ok": True, "E410": True, "E414": True}, verdicts)

    def test_a_raw_pointer_that_a_module_exports_is_refused_in_its_own_file(self):
        """E214 holds for every module of a program, not only for its entry (SPEC.md, "base:c types, pointers and callbacks")."""
        self.write("deep.crk", "pub fn note(x: i32) -> i32 { return x }\n")
        self.write("middle.crk", "import deep.{note}\npub fn sum(x: i32) -> i32 { return note(x) }\n")
        self.write("main.crk", "import middle.{sum}\nfn main() -> i32 { return sum(1) }\n")
        self.check()
        exported = {
            "pub type Cell { at: MutPtr(u8) }": ("Exported type Cell has the raw pointer field at", 17),
            "type P = MutPtr(u8) pub type Cell { at: P }": ("Exported type Cell has the raw pointer field at", 37),
            "pub(package) type Cell { at: []Ptr(u8) }": ("Exported type Cell has the raw pointer field at", 26),
            "pub fn keep(p: Ptr(u8)) { }": ("Exported function keep takes a raw pointer in p", 13),
            "pub fn keep(comptime T: Type, p: Ptr(T)) { }": ("Exported function keep takes a raw pointer in p", 31),
            "type Cell { at: MutPtr(u8) } pub fn count(c: Cell) -> i32 { return 1 }": None,
            "fn keep(p: Ptr(u8)) { }": None,
        }
        for table in ("", "[permissions]\nproject = []\n"):
            self.write("crank.toml", table)
            for name in ("deep", "middle"):
                before = (self.folder / f"{name}.crk").read_text()
                for text, expected in exported.items():
                    with self.subTest(module=name, text=text, table=table):
                        self.write(f"{name}.crk", before + text + "\n")
                        self.check()  # the store and the ordinary check agree
                        found = [d[:5] for d in whole(self.folder / "main.crk")]
                        line = before.count("\n") + 1
                        self.assertEqual(found, [("E214", expected[0], str(self.folder / f"{name}.crk"), line, expected[1])] if expected else [])
                        # The module as the entry of a program gets the same answer.
                        self.assertEqual([d[:5] for d in whole(self.folder / f"{name}.crk")], found)
                self.write(f"{name}.crk", before)

    def test_the_table_counts_what_a_test_of_the_entry_reaches(self):
        self.write("crank.toml", '[collections]\nlib = "lib"\n[permissions]\nproject = []\n')
        (self.folder / "lib").mkdir()
        self.write("lib/loud.crk", "pub fn act() { print(1) }\n")
        self.assertEqual(lock_command(self.folder, out=lambda line: None), 0)  # lib is read only under a crank.lock (E802)
        for body, code in (("fn main() { }\ntest \"loud\" { loud.act() }\n", "E410"), ("fn main() { }\nfn idle() { loud.act() }\n", None),
                           ("fn main() { }\ntest \"mine\" { print(1) }\n", None)):
            with self.subTest(body):
                self.write("main.crk", 'import "lib:loud"\n' + body)
                self.check()
                self.assertEqual([found[0] for found in whole(self.folder / "main.crk")], [code] if code else [])


class CorpusDiagnosticTests(unittest.TestCase):
    # Interleave the folders so each test includes cheap rejection cases
    # and larger applications. Keep each group below the Windows traceback
    # watchdog while retaining the whole-program comparison for every input.
    def check_partition(self, index):
        paths = [path for folder in ("reject", "pass", "exit") for form in ("*.crk", "*/main.crk")
                 for path in sorted((ROOT / "tests" / folder).glob(form))]
        accepted = refused = 0
        for path in paths[index::4]:
            found = alone(path)
            if isinstance(found, str) and found != "ok": continue  # it needs the whole program, and says so
            expected = whole(path)
            with self.subTest(str(path.relative_to(ROOT))):
                self.assertEqual([] if found == "ok" else [found], expected[:1])
            accepted += found == "ok"
            refused += found != "ok"
        self.assertGreater(accepted, 200 // 4)
        self.assertGreater(refused, 900 // 4)

    def test_corpus_first_diagnostic_0(self):
        self.check_partition(0)

    def test_corpus_first_diagnostic_1(self):
        self.check_partition(1)

    def test_corpus_first_diagnostic_2(self):
        self.check_partition(2)

    def test_corpus_first_diagnostic_3(self):
        self.check_partition(3)


if __name__ == "__main__":
    unittest.main()
