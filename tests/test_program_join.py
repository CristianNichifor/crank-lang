"""The lowered modules of a store, joined, are the program of a clean build (private-edit-design.md, slice 3)."""
import gc
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.backend import CBackend  # noqa: E402
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend  # noqa: E402
from crank_lang.frontend.frontend import Fault, Node  # noqa: E402
from crank_lang.frontend.modules import ModuleLoader  # noqa: E402
from crank_lang.incremental import module_c, program_join  # noqa: E402
from crank_lang.incremental.module_store import ModuleStore, WholeProgram  # noqa: E402
from crank_lang.interpreter.runtime import Interpreter  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from crank_lang.ir.pass_verify import nodes, verification  # noqa: E402
from tests.test_module_store import DEEP, MAIN, MIDDLE, PROJECT  # noqa: E402

SOURCES = {"deep.crk": DEEP, "middle.crk": MIDDLE, "main.crk": MAIN}
PLAIN = {"lib.crk": "pub fn twice(x: i32) -> i32 { return x + x }\npub fn same(comptime T: Type, value: T) -> T { return value }\n",
         "main.crk": "import lib.{twice, same}\nfn main() { print(twice(same(i32, 2))) }\n"}
ARENA = ("fn main()", "import \"base:mem\"\nfn room() -> mem.ArenaError!i32 { mut heap = system_allocator() mut space = try arena(mut heap, 64) return 1 }\nfn main()")


def clean(entry):
    loader = ModuleLoader()
    checker, diagnostics = loader.check(loader.discover(entry))
    assert not diagnostics, diagnostics
    return lower(checker)


def emitted(kind, ir):
    """The bytes of one backend, or the fault that it ends with."""
    try:
        if kind == "c": return CBackend(ir, profile="hosted").generate()
        return DirectWasmBackend(ir).generate()
    except Fault as fault: return fault.diagnostic.code, fault.diagnostic.message


def frozen(store):
    """Everything that the modules keep, as plain data."""
    held = {}
    for path, module in store.modules.items():
        ir = module.kept.ir
        plain = program_join._Canonical(ir).of
        held[path] = [(name, plain(function)) for name, function in ir.functions.items()], plain(ir.records), plain(ir.contexts), plain(ir.binding_info)
    return held


class JoinedProgramTests(unittest.TestCase):
    def test_build_tool_replacement_matches_whole_program(self):
        # The application has Cleanup implementations that core:dir does not import.
        store = program_join.keep(ModuleStore(ROOT / "applications/build_tool/main.crk"))
        program_join.check_program(store)
        program_join.verify(store)

    def project(self, sources=SOURCES):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        for name, text in sources.items(): self.write(name, text)
        self.entry = self.folder / "main.crk"
        self.store = program_join.keep(ModuleStore(self.entry))
        return self.store

    def write(self, name, text): (self.folder / name).write_text(text)

    def lowered(self):
        """How many modules one request lowered, after the joined program passed verify()."""
        before = program_join.COUNTS["lowered"]
        program_join.check_program(self.store)
        program_join.verify(self.store)  # the join settles the answer about the arena pass
        return program_join.COUNTS["lowered"] - before

    def test_unrelated_cleanup_does_not_change_imported_payload_matches(self):
        dependency = """enum Choice { One { n: i32 }, Two { n: i32 }, Empty }
pub fn single(x: i32) -> i32 {
    let c = Choice.One { n: x }
    match c { Choice.One { n } { return n } _ { return 0 } }
}
pub fn grouped(x: i32) -> i32 {
    let c = Choice.Two { n: x }
    match c { Choice.One { n }, Choice.Two { n } { return n } Choice.Empty { return 0 } }
}
"""
        main = "import lib.{single, grouped}\nfn main() { print(single(1), grouped(2)) }\n"
        cleanup = """import "base:cleanup"
type Mark { n: i32 }
impl cleanup.Cleanup for Mark { fn cleanup(self: mut Self) { print(self.n) } }
"""
        self.project({"lib.crk": dependency, "main.crk": main})
        for entry in (main, cleanup + main, main):
            self.write("main.crk", entry)
            self.lowered()

    def test_payload_with_its_own_cleanup_still_transfers_ownership(self):
        main = """import "base:cleanup"
type Mark { n: i32 }
impl cleanup.Cleanup for Mark { fn cleanup(self: mut Self) { print(self.n) } }
enum Choice { One { item: Mark }, Two { item: Mark }, Empty }
fn single(c: Choice) -> i32 {
    match move c { Choice.One { item } { return item.n } _ { return 0 } }
}
fn grouped(c: Choice) -> i32 {
    match move c { Choice.One { item }, Choice.Two { item } { return item.n } Choice.Empty { return 0 } }
}
fn main() {}
"""
        store = self.project({"main.crk": main})
        program_join.check_program(store)
        joined = program_join.verify(store)
        for name in ("single", "grouped"):
            [transfer] = [node for node in nodes(joined.functions[name].children) if node.kind == "destructure"]
            self.assertTrue(transfer.attrs["owning"])

    def test_a_store_keeps_nothing_unless_asked(self):
        self.project()
        store = ModuleStore(self.entry)
        self.assertIsNone(store.keep_lowered)
        store.check_modules()
        self.assertFalse(any(hasattr(module, "lowered") or hasattr(module, "kept") for module in store.modules.values()))

    def test_the_joined_program_gives_the_bytes_of_a_clean_build(self):
        for sources in (SOURCES, PLAIN):
            store = self.project(sources)
            program_join.check_program(store)
            program_join.verify(store)
            for kind in ("c", "wasm"):
                with self.subTest(kind=kind, modules=len(sources)):
                    self.assertEqual(emitted(kind, program_join.join(store)), emitted(kind, clean(self.entry)))

    def test_host_properties_do_not_depend_on_an_earlier_task_parse(self):
        from crank_lang.frontend.frontend import _TASK_FORMS_PARSED
        self.addCleanup(_TASK_FORMS_PARSED.__setitem__, 0, _TASK_FORMS_PARSED[0])
        store = self.project({"main.crk": "fn main(host: Host) {}\n"})
        for parsed in (False, True, False):
            with self.subTest(parsed=parsed):
                _TASK_FORMS_PARSED[0] = parsed
                program_join.check_program(store)
                joined = program_join.verify(store)
                shared = {name.rsplit("__", 1)[-1] for name, record in joined.records.items()
                          if record.attrs.get("shareable")}
                self.assertEqual(shared, {"DirectoryAccess", "AnywhereAccess", "ProcessAccess"})

    def test_clean_verification_uses_the_stores_test_selection(self):
        sources = dict(PLAIN)
        sources["main.crk"] += 'test "double" { assert(twice(2) == 4) }\n'
        store = self.project(sources)
        for enabled in (False, True):
            with self.subTest(include_tests=enabled):
                program_join.keep(store, include_tests=enabled)
                module_c.keep(store)
                program_join.check_program(store)
                joined = program_join.verify(store)
                self.assertEqual(len(joined.tests), int(enabled))
                self.assertIsNotNone(module_c.emit(store, verified=True))

    def test_a_joined_program_knows_the_views_that_are_set_again(self):
        # Without that the replay of the IR does not follow them and refuses the program.
        self.project({"lib.crk": "pub fn last(comptime T: Type, a: []T, b: []T) -> []T { mut r = a if b.len > 0 { r = b[b.len - 1..] } return r }\n"
                                 "pub fn rest(a: []u8) -> []u8 { mut r = a while r.len > 1 { r = r[1..] } return r }\n",
                      "main.crk": "import lib.{last, rest}\nfn main() { let a = [3]u8 { 1, 2, 3 } mut r = last(u8, a[0..1], a[1..]) r = rest(r) print(r[0]) }\n"})
        program_join.check_program(self.store)
        program_join.verify(self.store)
        joined = program_join.join(self.store)
        self.assertEqual(len(joined.moving_views), 3)
        for kind, target in (("c", "native"), ("wasm", "direct-wasm")):
            with self.subTest(kind), verification(target): self.assertEqual(emitted(kind, joined), emitted(kind, clean(self.entry)))

    def test_a_body_edit_lowers_one_module_and_a_request_without_a_change_none(self):
        self.project()
        self.assertGreater(self.lowered(), 3)
        self.assertEqual(self.lowered(), 0)
        self.write("middle.crk", MIDDLE.replace("p.a + p.b", "p.b + p.a"))
        self.assertEqual(self.lowered(), 1)
        self.write("middle.crk", MIDDLE)
        self.assertEqual(self.lowered(), 1)

    def test_every_edit_alone_and_its_way_back(self):
        """Bodies, signatures, a generic body, a trait, imports: each answer is the clean one or the whole check is asked."""
        self.project()
        joined = 0
        for name, variants in PROJECT.items():
            for variant in variants:
                for text in (SOURCES[name].replace(*variant) if isinstance(variant, tuple) else variant + SOURCES[name], SOURCES[name]):
                    self.write(name, text)
                    try: self.lowered()
                    except WholeProgram: continue
                    joined += 1
        self.assertGreater(joined, 30)

    def test_an_error_and_its_repair(self):
        self.project()
        self.lowered()
        self.write("deep.crk", DEEP.replace("return x }", "return y }"))
        with self.assertRaises(WholeProgram): program_join.check_program(self.store)
        self.write("deep.crk", DEEP)
        self.assertEqual(self.lowered(), 1)

    def test_the_arena_answer_is_remembered_and_a_change_lowers_every_module_again(self):
        store = self.project(PLAIN)
        again = lambda: {reason: count for reason, count in program_join.COUNTS.items() if reason.startswith("lowered again: arena")}
        before = again()
        modules = self.lowered()
        self.assertEqual((again(), store.keep_lowered.provenance), (before, False))  # the texts name no arena
        self.write("main.crk", PLAIN["main.crk"].replace(*ARENA))
        self.assertGreaterEqual(self.lowered(), modules)
        self.assertTrue(store.keep_lowered.provenance)
        self.assertEqual(self.lowered(), 0)  # remembered: nothing is lowered twice from here on
        self.write("lib.crk", PLAIN["lib.crk"].replace("x + x", "x * 2"))
        self.assertEqual(self.lowered(), 1)
        self.write("main.crk", PLAIN["main.crk"])
        self.assertGreaterEqual(self.lowered(), modules)
        self.assertFalse(store.keep_lowered.provenance)

    def test_a_copy_has_the_places_of_its_declaration(self):
        """A line above a generic function changes no interface, and moves the copy that an importer holds."""
        self.project()
        self.lowered()
        self.write("deep.crk", "// a line\n" + DEEP)
        self.assertEqual(self.lowered(), 2)
        self.write("deep.crk", "// a line\n" + DEEP.replace("return value }", "return  value }"))  # inside it: another place, the same interface
        self.assertEqual(self.lowered(), 2)
        self.write("deep.crk", "// a line\n" + DEEP.replace("return value }", "return  value }").replace("7 as u64", "8 as u64"))  # below it
        self.assertEqual(self.lowered(), 1)
        self.write("middle.crk", "// a line\n" + MIDDLE)  # main holds no copy from it
        self.assertEqual(self.lowered(), 1)

    def test_a_moved_first_declaration_of_the_entry_lowers_the_modules_again(self):
        self.project()
        self.lowered()
        self.write("main.crk", "\n\n" + MAIN)
        self.assertGreater(self.lowered(), 1)

    def test_what_cannot_be_joined_is_counted_and_gives_no_program(self):
        store = self.project()
        program_join.check_program(store)
        store.modules[self.entry].kept.ir.growing = {"a chain"}
        before = program_join.COUNTS["growing chain of copies"]
        self.assertIsNone(program_join.lowered_program(store))
        self.assertEqual(program_join.COUNTS["growing chain of copies"], before + 1)

    def test_refused_programs_give_no_joined_program(self):
        for path in sorted((ROOT / "tests/reject").glob("*.crk"))[::97]:
            with self.subTest(path=path.name):
                store = program_join.keep(ModuleStore(path))
                try: program_join.check_program(store)
                except WholeProgram: continue
                joined = program_join.lowered_program(store)
                # Only a backend or the interpreter refuses it: then the lowered program is the clean one.
                if joined is not None: program_join.verify(store, joined)

    def test_emitting_and_running_leave_the_kept_code_as_it_was(self):
        store = self.project()
        program_join.check_program(store)
        before = frozen(store)
        emitted("c", program_join.join(store))
        self.assertEqual(frozen(store), before, "C")
        emitted("wasm", program_join.join(store))
        self.assertEqual(frozen(store), before, "Direct Wasm")
        try: Interpreter(program_join.join(store), lambda line: None, 20000, lambda count: b"", lambda data: None).run()
        except Fault: pass
        self.assertEqual(frozen(store), before, "interpreter")


class RequestBoundaryTests(unittest.TestCase):
    """session_request(): no collection while a request is answered, and the state from before on every way out."""

    def setUp(self):
        self.addCleanup(gc.enable if gc.isenabled() else gc.disable)

    def test_collection_is_off_inside_and_as_before_afterwards(self):
        for before in (True, False):
            with self.subTest(before=before):
                gc.enable() if before else gc.disable()
                with program_join.session_request():
                    self.assertFalse(gc.isenabled())
                    with program_join.session_request(): self.assertFalse(gc.isenabled())
                    self.assertFalse(gc.isenabled(), "the inner block must not turn it on")
                self.assertEqual(gc.isenabled(), before)

    def test_a_failed_request_restores_it(self):
        gc.enable()
        with self.assertRaises(WholeProgram):
            with program_join.session_request():
                with program_join.session_request(): raise WholeProgram("a fault")
        self.assertTrue(gc.isenabled())

    def test_nothing_changes_for_who_does_not_use_it(self):
        gc.enable()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name, text in PLAIN.items(): (Path(folder.name) / name).write_text(text)
        store = program_join.keep(ModuleStore(Path(folder.name) / "main.crk"))
        with patch.object(gc, "disable") as disable, patch.object(gc, "collect") as collect, patch.object(gc, "freeze") as freeze:
            program_join.check_program(store)
            program_join.verify(store)
        self.assertEqual((disable.call_count, collect.call_count, freeze.call_count), (0, 0, 0))
        self.assertTrue(gc.isenabled())

    def test_a_session_collects_when_idle_and_at_the_latest_after_some_requests(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name, text in PLAIN.items(): (Path(folder.name) / name).write_text(text)
        store = program_join.keep(ModuleStore(Path(folder.name) / "main.crk"))
        with program_join.session_request():
            program_join.check_program(store)
            self.assertIsNotNone(program_join.lowered_program(store, verified=True))
        with patch.object(gc, "collect") as collect:
            self.assertTrue(program_join.collect_after_request(store))
            busy = [program_join.collect_after_request(store, idle=False) for _ in range(2 * program_join.COLLECT_AFTER)]
        self.assertEqual(busy, ([False] * (program_join.COLLECT_AFTER - 1) + [True]) * 2)
        self.assertEqual(collect.call_count, 3)


class JoinWorkTests(unittest.TestCase):
    class Counted(dict):
        walks = 0

        def items(self):
            self.walks += 1
            return super().items()

        def values(self):
            self.walks += 1
            return super().values()

    def unit(self):
        ir = program_join.ProgramIR(functions=self.Counted(), records=self.Counted())
        ir.binding_starts = {}
        ir.program = Node("program", None)
        ir.source_folder = ir.source_collections = None
        return ir

    def test_classification_also_finds_copies_and_arena_facts(self):
        ir = self.unit()
        spans = {(line, 1, line): line for line in (1, 2)}
        provider = SimpleNamespace(kept=SimpleNamespace(spans=spans))
        store = SimpleNamespace(entry="main", texts={"dep": ""}, modules={"dep": provider})

        def token(line): return SimpleNamespace(file="dep", line=line, col=1, start=line)

        ir.functions["import"] = Node("fn", token(3), attrs={"allocator_effects": ()})
        ir.imported["import"] = True
        ir.functions["helper"] = Node("fn", token(4), attrs={"compiler_helper": True})
        ir.functions["copy"] = Node("fn", token(1), attrs={"specialization_identity": "copy"})
        ir.records["@data_T"] = Node("type", token(2), attrs={"module_id": 1})
        ir.records["int.X"] = Node("type", token(5))
        held = program_join.Kept(ir, 1, False, None, "unit", store)
        self.assertEqual((ir.functions.walks, ir.records.walks), (1, 1))
        self.assertIs(held.needs_provenance, True)
        self.assertEqual(held.places, {"dep": spans})
        self.assertEqual(held.copied, {"@data_T": 1})
        self.assertIsNone(program_join.Kept(ir, 1, True, None, "unit", store).needs_provenance)

    def test_join_reads_each_record_table_once_and_keeps_first_owner_and_order(self):
        self.enterContext(patch.dict(program_join.COUNTS))
        store = SimpleNamespace(entry="main", modules_checked=True, modules={}, numbers={"dep": 1, "main": 0},
                                source_collections=lambda: (),
                                names=lambda: ("", "dep"), permissions=None, keep_lowered=program_join.Keeping())
        store.keep_lowered.provenance = False
        for path, names in (("dep", ("@data_T", "First", "int.A")), ("main", ("First", "int.B", "Last", "@data_T"))):
            ir = self.unit()
            ir.records.update({name: Node("type", SimpleNamespace(file=path)) for name in names})
            held = program_join.Kept(ir, store.numbers[path], False, None, path, store)
            ir.records.walks = 0
            store.modules[path] = SimpleNamespace(kept=held, path=path, reach=("dep",), lowered=ir, tasks=False)
            store.keep_lowered.under[path] = (False, None)
        joined = program_join.join(store)
        self.assertEqual(list(joined.records), ["First", "Last", "@data_T", "int.A", "int.B"])
        for name in ("First", "@data_T"):
            self.assertIs(joined.records[name], store.modules["dep"].lowered.records[name])
        for module in store.modules.values(): self.assertEqual(module.lowered.records.walks, 1)


class ControlTests(unittest.TestCase):
    """verify() must find each of these: otherwise it proves nothing."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        folder = Path(folder.name).resolve()
        for name, text in SOURCES.items(): (folder / name).write_text(text)
        self.store = program_join.keep(ModuleStore(folder / "main.crk"))
        program_join.check_program(self.store)
        program_join.verify(self.store)
        self.kept = [module.kept for module in self.store.modules.values()]
        self.entry = self.store.modules[self.store.entry].kept

    def refused(self, *words):
        with self.assertRaises(RuntimeError) as raised: program_join.verify(self.store)
        for word in ("compiler error", *words): self.assertIn(word, str(raised.exception))

    def test_one_statement_changed_in_one_kept_function(self):
        held = next(held for held in self.kept if any(name.endswith("__sum") for name in held.own))
        name = next(name for name in held.own if name.endswith("__sum"))
        function = held.ir.functions[name]
        held.ir.functions[name] = Node(function.kind, function.token, function.value, function.children[:-1], function.attrs)
        self.refused("module middle", "functions", "sum")

    def test_one_request_dropped(self):
        asking, key = next((asking, key) for asking, keys in self.entry.ir.requests.items() for key in keys if "same__ct_" in key)
        self.entry.ir.requests[asking].remove(key)
        self.refused("module deep", "same", "only in the clean program")

    def test_one_record_missing(self):
        name = next(name for name in self.entry.ir.records if name.endswith("__Pair"))
        for held in self.kept: held.ir.records.pop(name, None)
        self.refused("module deep", "records", "Pair", "only in the clean program")

    def test_two_identities_under_one_name(self):
        name, function = next((name, function) for name, function in self.entry.instances.items() if "same__ct_" in name)
        self.entry.instances[name] = self.entry.ir.functions[name] = Node(function.kind, function.token, function.value, function.children,
                                                                         {**function.attrs, "specialization_identity": "another"})
        other = next(held for held in self.kept if held is not self.entry)
        other.instances[name] = function
        other.own.append(name)
        other.ir.functions[name] = function
        other.ends[name] = self.entry.ends[name]
        with self.assertRaises(RuntimeError) as raised: program_join.join(self.store)
        self.assertIn(f"two copies are named {name}", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
