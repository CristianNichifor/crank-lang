"""The C text of a store with kept modules is that of a clean build (private-edit-design.md, slice 4)."""
from pathlib import Path
import random
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Fault  # noqa: E402
from crank_lang.frontend.modules import ModuleLoader  # noqa: E402
from crank_lang.incremental import module_c, program_join  # noqa: E402
from crank_lang.incremental.module_schedule import ScheduledStore  # noqa: E402
from crank_lang.incremental.module_store import ModuleStore, WholeProgram  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from tools.bench.edit_stress import write_step  # noqa: E402

LIB = ("type Pair { first: i32, second: i32 }\npub fn twice(x: i32) -> i32 { return x + x }\n"
       "pub fn same(comptime T: Type, value: T) -> T { return value }\n"
       "pub fn total(x: i32) -> i32 { let pair = Pair { first: x, second: 2 } let cells = [3]i32 { x, 2, 3 } return pair.first + pair.second + cells[1] }\n")
MAIN = "import lib.{twice, same, total}\nfn local(x: i32) -> i32 { return x + 3 }\nfn main() { print(twice(same(i32, 2)) + total(1) + local(4)) }\n"
# Each file in several states: a body, a signature, a generic body, an import, a fault.
STATES = {
    "lib.crk": [LIB, LIB.replace("return x + x", "return x * 2"), LIB.replace("return value }", "let held = value return held }"),
                LIB.replace("total(x: i32)", "total(x: i32, y: i32)"),
                LIB.replace("second: 2", "second: 7")],
    "main.crk": [MAIN, MAIN.replace("x + 3", "x + 5"), MAIN.replace("x + 3", "x + true"),
                 MAIN.replace(", total}", "}").replace(" + total(1)", ""), MAIN.replace("same(i32, 2)", "same(i32, 9)"),
                 "\n\n" + MAIN],
}


class ModuleCTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(module_c.FORGET.clear)
        self.folder = Path(folder.name).resolve()
        for name, states in STATES.items(): self.write(name, states[0])
        self.store = module_c.keep(program_join.keep(ModuleStore(self.folder / "main.crk")))

    def write(self, name, text): (self.folder / name).write_text(text)

    def request(self, verified=False):
        """The bundle of one request, or None when the check found a fault."""
        try: program_join.check_program(self.store)
        except WholeProgram: return None
        result = module_c.emit(self.store, verified=verified)
        return result

    def emitted(self): return [name for _, name in self.store.keep_lowered.c.emitted]

    def wrong(self, result): return module_c.difference(result, module_c.clean(self.store))

    def test_module_profile_splits_rechecks_and_restores_methods(self):
        from crank_lang.incremental.module_unit import CheckedModule
        from crank_lang.support.compiler_profile import CompilerProfiler
        from tools.bench import benchmark_private_edits as private, private_edit_evidence as evidence

        self.request()
        original = CheckedModule.check
        # A leaf skips local reachability. Exercise the importer as well
        # so the profiler still has to report that work when it happens.
        for file, state in (("lib.crk", 1), ("lib.crk", 0), ("main.crk", 1), ("main.crk", 0)):
            self.write(file, STATES[file][state])
            with CompilerProfiler() as profiler:
                with private._module_scopes(self.store, profiler), profiler.scope("module request"):
                    program_join.check_program(self.store)
                self.assertIs(CheckedModule.check, original)
                self.assertNotIn("_check", vars(self.store))
                with profiler.scope("C emission"):
                    result = module_c.emit(self.store)
            self.assertIsNone(self.wrong(result))
            costs = evidence._phase_costs(dict(events=profiler.events, counters=profiler.counters))
            self.assertEqual(sum(costs.values()), sum(event["inclusive_ns"] for event in profiler.events
                                                      if event["parent_id"] is None))
            for label in ("module setup", "source and import resolution", "source bytes and digest",
                          "module syntax", "import targets", "dependency validation",
                          "module recheck", "unit discovery", "unit preparation",
                          "imported declaration copies",
                          "interface inference", "interface retention", "program rules and warnings"):
                self.assertIn(label, costs)
            if file == "lib.crk":
                self.assertIn("interface declarations", costs)
                self.assertIn("interface comparison", costs)
            self.assertEqual("local declaration mentions" in costs, file == "main.crk")
        with self.assertRaisesRegex(ValueError, "abort replay"):
            with CompilerProfiler() as profiler, private._module_scopes(self.store, profiler):
                raise ValueError("abort replay")
        self.assertIs(CheckedModule.check, original)
        self.assertNotIn("_check", vars(self.store))

    def test_a_store_keeps_no_text_unless_asked(self):
        store = program_join.keep(ModuleStore(self.folder / "main.crk"))
        program_join.check_program(store)
        self.assertIsNone(module_c.difference(module_c.emit(store), module_c.clean(store)))
        self.assertFalse(hasattr(store.keep_lowered, "c"))

    def test_a_body_edit_emits_that_function_and_what_read_it(self):
        self.assertIsNone(self.wrong(self.request(verified=True)))
        self.assertEqual(len(self.emitted()), 5)
        self.write("main.crk", STATES["main.crk"][1])
        result = self.request(verified=True)
        self.assertIsNone(self.wrong(result))
        self.assertIn("local", self.emitted())
        self.assertFalse(any("twice" in name or "total" in name or "same" in name for name in self.emitted()), self.emitted())
        self.write("main.crk", MAIN)
        self.assertIsNone(self.wrong(self.request(verified=True)))
        self.assertEqual(self.request().body_hits, 5)
        self.assertEqual(self.emitted(), [])

    def test_literal_edit_reuses_linkage_but_changed_calls_and_cycles_recompute(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.support.compiler_profile import CompilerProfiler

        source = """error Input { Bad }
fn first(x: i32) -> Input!i32 {
    if x == 0 { return 7 }
    return second(x - 1)
}
fn second(x: i32) -> Input!i32 { return first(x) }
fn main() { print(first(2) catch 3) }
"""
        self.write("main.crk", source)
        self.request(verified=True)
        previous = self.store.keep_lowered.c.calls
        self.assertIsNotNone(previous)
        self.assertIn("first", previous[2])
        with self.assertRaises(TypeError):
            previous[1][0]["first"] = set()
        self.write("main.crk", source.replace("return 7", "return 8"))
        with patch.object(CBackend, "_index_calls", side_effect=AssertionError), CompilerProfiler() as profile:
            result = self.request()
        self.assertEqual(profile.counters["linkage graph reused"], 1)
        self.assertEqual(profile.counters["linkage graph over budget"], 0)
        self.assertEqual(profile.counters["linkage graph bytes"], previous[3] + sys.getsizeof(previous[2]))
        self.assertIsNone(self.wrong(result))
        self.assertIs(previous[1], self.store.keep_lowered.c.calls[1])
        self.assertIs(previous[2], self.store.keep_lowered.c.calls[2])

        self.write("main.crk", source.replace("return first(x)", "return x"))
        changed = self.request(verified=True)
        self.assertIsNone(self.wrong(changed))
        self.assertIsNot(previous[1], self.store.keep_lowered.c.calls[1])
        self.write("main.crk", source)
        self.assertIsNone(self.wrong(self.request(verified=True)))
        self.assertIn("first", self.store.keep_lowered.c.calls[2])

    def test_sparse_graph_fits_with_duplicate_sites_and_dense_hubs(self):
        from crank_lang.backends.c.backend import CBackend

        # A long sparse tail into a cycle, plus a shared callee and a
        # multi-target caller. The ordered sites still include duplicates.
        rows = [(str(i), (str(i + 1),) * 2) for i in range(500)]
        rows.append(("500", ("499",)))
        rows.append(("hub", tuple(str(i) for i in range(10))))
        rows.extend(("extra" + str(i), ("500",)) for i in range(10))
        backend = object.__new__(CBackend)
        contents = module_c._Contents(None, module_c.KeptC(), {})
        backend._call_graph = graph = contents.call_graph(backend, rows)
        self.assertIsNotNone(contents.calls)
        self.assertIsInstance(graph[0]["500"], frozenset)
        self.assertIsInstance(graph[1]["hub"], frozenset)
        self.assertEqual(graph[1]["0"], ("1",))
        self.assertEqual(backend.mutual_recursion, {"499", "500"})
        full = CBackend._index_calls(rows)
        for actual, expected in zip(graph, full):
            self.assertEqual({name: set(edges) for name, edges in actual.items()}, expected)
        # Replacing each compact list with its frozen set would grow
        # the same graph even on hosts with different object sizes.
        self.assertLess(sum(sys.getsizeof(edges) for table in graph for edges in table.values()),
                        sum(sys.getsizeof(frozenset(edges)) for table in full for edges in table.values()))
        previous = module_c.KeptC()
        previous.calls = contents.calls
        changed = module_c._Contents(None, previous, {})
        rows[0] = ("0", ("1",))
        self.assertIsNot(changed.call_graph(backend, rows), graph)

    def test_linkage_storage_limit_keeps_fresh_output(self):
        from crank_lang.support.compiler_profile import CompilerProfiler

        self.write("main.crk", """error E { Invalid }
fn fail_or(x: i32) -> E!i32 {
    if x == 0 { return 1 }
    return fail_or(x - 1)
}
fn main() { print(fail_or(4) catch 0) }
""")
        with patch.object(module_c, "CALL_GRAPH_BYTES", 0):
            for _ in range(2):
                with CompilerProfiler() as profile:
                    result = self.request()
                self.assertIsNone(self.wrong(result))
                self.assertIsNone(self.store.keep_lowered.c.calls)
                self.assertEqual(profile.counters["linkage graph bytes"], 0)
                self.assertEqual(profile.counters["linkage graph over budget"], 1)

    def test_module_emission_avoids_whole_program_parameter_scan(self):
        from crank_lang.backends.c.backend import CBackend

        self.write("main.crk", MAIN.replace("x + 3", "twice(x) + 3"))
        self.request()
        with patch.object(CBackend, "passed_positions", autospec=True, side_effect=CBackend.passed_positions) as positions:
            result = self.request()
        self.assertIsNone(self.wrong(result))
        self.assertEqual(result.body_hits, 5)
        positions.assert_not_called()
        self.write("lib.crk", STATES["lib.crk"][1])
        self.assertIsNone(self.wrong(self.request(verified=True)))

    def test_private_body_edit_reuses_runtime_scans_and_matches_fresh_output(self):
        from crank_lang.backends.c import backend

        self.request()
        before = self.store.keep_lowered.c
        self.assertTrue(before.support)
        self.write("main.crk", STATES["main.crk"][1])
        with patch.object(backend, "referenced_names", wraps=backend.referenced_names) as scan:
            changed = self.request()
        after = self.store.keep_lowered.c
        self.assertEqual(before.named, after.named)
        unchanged = before.support.keys() & after.support.keys()
        self.assertTrue(unchanged)
        self.assertTrue(unchanged.isdisjoint(call.args[0] for call in scan.call_args_list))
        self.assertIsNone(self.wrong(changed))

    def test_directory_runtime_follows_reachable_calls_across_private_edits_and_undo(self):
        source = """import "core:host" as core_host
import "core:dir"
import "core:fs"
import "core:path"
error Failure { include fs.Error, include path.Error }
fn main(host: core_host.Host) -> Failure!void {
    mut space = system_allocator()
    let at = try path.parse(mut space, "store")
    let file = try dir.create_new(host.files, at)
    try fs.close(move file)
}
"""
        for call, writes in (("create_new", True), ("open_read", False), ("create_new", True)):
            self.write("main.crk", source.replace("create_new", call))
            result = self.request(verified=True)
            self.assertIsNotNone(result)
            self.assertEqual("#define UNI_DIR_CHANGES 1" in result.source, writes)
            self.assertIsNone(self.wrong(result))

    def test_passed_buffer_change_rechecks_callers_with_unchanged_sources(self):
        from crank_lang.backends.c import backend

        self.write("main.crk", """fn size(items: ref Buffer(i32)) -> usize { return items.len }
fn forward(items: ref Buffer(i32), extra: usize) -> usize { return size(ref items) + extra }
fn main() { print(1) }
""")
        # Only size changes its calling convention. The key of forward
        # stays equal while its C call and hence the text to scan change.
        with patch.object(backend.CBackend, "ARGUMENT_REGISTERS", 2):
            first = self.request(verified=True)
        previous = self.store.keep_lowered.c
        key = next(key for key in previous.names if key[0] == "forward")
        with patch.object(backend.CBackend, "ARGUMENT_REGISTERS", 0):
            with patch.object(backend, "referenced_names", wraps=backend.referenced_names) as scan:
                changed = self.request()
            current = self.store.keep_lowered.c
            self.assertEqual(previous.named, current.named)
            text = current.fragments[key].body.text
            self.assertNotEqual(previous.fragments[key].body.text, text)
            self.assertIn(text, [call.args[0] for call in scan.call_args_list])
            self.assertIsNotNone(module_c.difference(first, changed))
            self.assertIsNone(self.wrong(changed))
            self.assertEqual(self.request().body_hits, 3)
        with patch.object(backend.CBackend, "ARGUMENT_REGISTERS", 2):
            self.assertIsNone(module_c.difference(first, self.request(verified=True)))

    def test_reused_text_skips_compression_within_a_per_store_budget(self):
        original = self.request()
        fragments = self.store.keep_lowered.c.fragments
        limit = min(sys.getsizeof(fragment.body.text) for fragment in fragments.values())
        with (patch.object(module_c, "PLAIN_BYTES", limit),
              patch.object(module_c, "packed", wraps=module_c.packed) as pack,
              patch.object(module_c, "_inflate", wraps=module_c._inflate) as decompress):
            self.assertIsNone(module_c.difference(original, self.request()))
            self.assertEqual(pack.call_count, len(fragments) - 1)
            decompress.assert_not_called()
            self.assertIsNone(module_c.difference(original, self.request()))
            self.assertEqual(pack.call_count, len(fragments) - 1)
            self.assertEqual(decompress.call_count, len(fragments) - 1)
            current = self.store.keep_lowered.c.fragments.values()
            plain = [f.body.text for f in current if isinstance(f.body.text, str)]
            self.assertEqual(sum(map(sys.getsizeof, plain)), limit)
            self.write("main.crk", STATES["main.crk"][1])
            self.assertIsNone(self.wrong(self.request(verified=True)))

    def test_packed_edit_and_undo_preserve_fresh_bytes_across_codecs(self):
        with patch.object(module_c, "PLAIN_BYTES", 0):
            original = self.request()
            with patch.object(module_c, "_zstd", return_value=None):
                self.assertIsNone(module_c.difference(original, self.request()))
                bodies = [f.body.text for f in self.store.keep_lowered.c.fragments.values()]
                self.assertTrue(all(module_c.zlib.decompress(body) for body in bodies))
            for state in (1, 0):
                self.write("main.crk", STATES["main.crk"][state])
                self.assertIsNone(self.wrong(self.request(verified=True)))
                self.assertIsNone(self.wrong(self.request(verified=True)))
            self.assertIsNone(module_c.difference(original, self.request()))

    def test_packed_unicode_and_corrupt_checksum(self):
        codec = module_c._zstd()
        data = module_c.packed("π" * 4000)
        self.assertEqual(module_c.unpacked(data), "π" * 4000)
        self.assertEqual(data.startswith(module_c._ZSTD_FRAME), codec is not None)
        with self.assertRaises(codec.ZstdError if codec else module_c.zlib.error):
            module_c.unpacked(data[:-1] + bytes([data[-1] ^ 1]))

    def test_text_that_only_moved_is_kept(self):
        self.request()
        self.write("main.crk", STATES["main.crk"][5])
        result = self.request(verified=True)
        self.assertEqual(self.emitted(), [])
        self.assertIsNone(self.wrong(result))

    def test_a_changed_signature_emits_that_function_and_its_callers_and_keeps_others(self):
        self.request()
        self.write("lib.crk", STATES["lib.crk"][3])
        self.write("main.crk", MAIN.replace("total(1)", "total(1, 2)"))
        result = self.request(verified=True)
        self.assertIsNone(self.wrong(result))
        # The bindings of a module are numbered in one row, so the functions after the changed call are other content.
        self.assertLessEqual({"main", "total"}, {name.rpartition("__")[2] for name in self.emitted()})
        self.assertFalse(any("twice" in name for name in self.emitted()))

    def test_one_function_more_emits_only_itself(self):
        self.request()
        self.write("lib.crk", LIB + "fn added(x: i32) -> i32 { return x + 41 }\n")
        result = self.request(verified=True)
        self.assertIsNone(self.wrong(result))
        self.assertEqual([name.rpartition("__")[2] for name in self.emitted()], ["added"])
        self.write("lib.crk", LIB)
        self.assertEqual(self.request(verified=True).body_hits, 5)

    def test_random_edits_with_faults_and_reverts(self):
        choose = random.Random(304)
        answered = faults = 0
        for _ in range(16):
            name = choose.choice(sorted(STATES))
            self.write(name, choose.choice(STATES[name]))
            result = self.request(verified=True)
            if result is None: faults += 1
            else:
                answered += 1
                self.assertIsNone(self.wrong(result))
        self.assertGreater(answered, 5)
        self.assertGreater(faults, 0)

    def test_fragment_staging_error_preserves_prior_bundle_and_retry(self):
        self.request()
        held = self.store.keep_lowered.c
        self.write("main.crk", STATES["main.crk"][1])
        with patch.object(module_c._Recorder, "_dependencies", side_effect=ValueError("fragment dependency")):
            with self.assertRaisesRegex(ValueError, "fragment dependency"):
                self.request()
        self.assertIs(self.store.keep_lowered.c, held)
        self.assertIsNone(self.wrong(self.request(verified=True)))
        self.write("main.crk", MAIN)
        self.assertIsNone(self.wrong(self.request(verified=True)))

    def test_signature_declarations_survive_a_private_edit_fault_and_undo(self):
        source = """type Box { item: i32 }
fn read(box: Box) -> i32 { return box.item + 1 }
fn main() { print(read(Box { item: 3 })) }
"""
        self.write("main.crk", source)
        first = self.request(verified=True)
        snapshot = self.store.keep_lowered.c.signature_types
        self.assertTrue(snapshot.declarations)
        self.write("main.crk", source.replace("+ 1", "+ 2"))
        self.assertIsNotNone(module_c.difference(first, self.request(verified=True)))
        self.assertIs(self.store.keep_lowered.c.signature_types, snapshot)
        self.write("main.crk", source.replace("+ 1", "+ true"))
        self.assertIsNone(self.request())
        self.assertIs(self.store.keep_lowered.c.signature_types, snapshot)
        self.write("main.crk", source)
        self.assertIsNone(module_c.difference(first, self.request(verified=True)))
        self.assertIs(self.store.keep_lowered.c.signature_types, snapshot)
        self.write("main.crk", source.replace("i32", "i64"))
        self.request(verified=True)
        self.assertIsNot(self.store.keep_lowered.c.signature_types, snapshot)
        self.write("main.crk", source)
        self.assertIsNone(module_c.difference(first, self.request(verified=True)))

    def test_a_fault_leaves_what_was_kept(self):
        self.request()
        held = self.store.keep_lowered.c
        self.write("main.crk", STATES["main.crk"][2])
        self.assertIsNone(self.request())
        self.assertIs(self.store.keep_lowered.c, held)
        self.write("main.crk", MAIN)
        self.assertEqual(self.request(verified=True).body_hits, 5)

    def test_invalidation_and_recovery_match_a_clean_build(self):
        lib = """pub trait Read { fn read(self: ref Self) -> i32 }
pub type Item { n: i32 }
impl Read for Item { fn read(self: ref Self) -> i32 { return self.n + 1 } }
pub fn adjust(value: i32) -> i32 { return value + 1 }
pub fn read(comptime T: Type, item: ref T) -> i32 where T: Read { return Read.read(item) + 1 }
"""
        main = """import lib.{Item, adjust, read}
import side.{other}
fn main() {
    let item = Item { n: 1 }
    print(adjust(read(Item, ref item)) + other())
}
"""
        side = "fn helper() -> i32 { return 7 }\npub fn other() -> i32 { return helper() }\n"
        signature = lib.replace("adjust(value: i32)", "adjust(value: i32, offset: i32)").replace(
            "return value + 1", "return value + offset")
        generic = signature.replace("Read.read(item) + 1", "Read.read(item) + 4")
        implementation = "impl Read for Item { fn read(self: ref Self) -> i32 { return self.n + 9 } }\n"
        trait_body = generic.replace("self.n + 1", "self.n + 9")
        caller = main.replace("ref item))", "ref item), 5)")
        allowed = '[permissions]\nproject = ["output"]\n'
        steps = (
            ("initial", {"main.crk": main, "lib.crk": lib, "side.crk": side}, "in-place", None),
            ("private body", {"side.crk": side.replace("return 7", "return 8")}, "keep-times", None),
            ("public signature", {"lib.crk": signature}, "replace", "E108"),
            ("repair caller", {"main.crk": caller}, "replace", None),
            ("generic body", {"lib.crk": generic}, "in-place", None),
            ("trait body", {"lib.crk": trait_body}, "replace", None),
            ("remove trait implementation", {"lib.crk": trait_body.replace(implementation, "")}, "in-place", "E223"),
            ("restore trait implementation", {"lib.crk": trait_body}, "replace", None),
            ("delete import", {"side.crk": None}, "in-place", "E202"),
            ("restore import", {"side.crk": side}, "replace", None),
            ("allow output", {"crank.toml": allowed}, "in-place", None),
            ("deny output", {"crank.toml": allowed.replace('"output"', '')}, "replace", "E410"),
            ("restore output", {"crank.toml": allowed}, "replace", None),
            ("broken sources", {"main.crk": caller.replace("main()", "main(")}, "in-place", "E002"),
            ("same broken sources", {}, "in-place", "E002"),
            ("repaired sources", {"main.crk": caller}, "replace", None),
            ("parse fault precedes unreadable import", {"lib.crk": "fn broken( {", "side.crk": "// \udcff\n"}, "replace", "E002"),
            ("original sources", {"main.crk": main, "lib.crk": lib, "side.crk": side, "crank.toml": None}, "in-place", None),
        )
        for store_type in (ModuleStore, ScheduledStore):
            folder = self.folder / store_type.__name__
            entry = folder / "main.crk"
            store = module_c.keep(store_type(entry))
            for name, files, mode, code in steps:
                with self.subTest(store=store_type.__name__, step=name):
                    write_step(folder, {"files": files, "write": mode})
                    loader = ModuleLoader()
                    try:
                        _, checker, diagnostics, _ = loader.load(entry)
                        if not diagnostics:
                            checker.first_binding = 1 << 40
                            fresh_ir = lower(checker)
                    except Fault as fault:
                        diagnostics = fault.diagnostics

                    self.assertEqual(diagnostics[0].code if diagnostics else None, code)
                    if code:
                        held = store.keep_lowered.c
                        with self.assertRaises(WholeProgram):
                            program_join.check_program(store)
                        with patch.object(store, "_check_whole", wraps=store._check_whole) as fallback:
                            found = store.check()
                        fallback.assert_called_once()
                        self.assertEqual([(d.token.file, d.issue()) for d in found.diagnostics],
                                         [(d.token.file, d.issue()) for d in diagnostics])
                        self.assertTrue(module_c.emit(store) is None, "emitted C after the check failed")
                        self.assertIs(store.keep_lowered.c, held)
                    else:
                        found = program_join.check_program(store)
                        self.assertEqual(found.diagnostics, [])
                        self.assertEqual([d.issue() for d in found.warnings], [d.issue() for d in checker.warnings])
                        self.assertEqual(program_join.difference(program_join.join(store), fresh_ir), [])
                        self.assertIsNone(module_c.difference(module_c.emit(store), module_c.clean(store)))
            with self.subTest(store=store_type.__name__, step="missing C fragments"):
                store.keep_lowered.c.fragments.clear()
                result = module_c.emit(store)
                self.assertEqual(result.body_hits, 0)
                self.assertGreater(result.eligible_bodies_emitted, 0)
                self.assertIsNone(module_c.difference(result, module_c.clean(store)))

    def test_verify_names_the_module_of_a_stale_text(self):
        self.request()
        fragments = self.store.keep_lowered.c.fragments
        key = next(key for key in fragments if "total" in key[0])
        stale = fragments[key]
        text = module_c.packed(module_c.unpacked(stale.body.text).replace("return", "return  ", 1))
        fragments[key] = type(stale)(type(stale.body)(text, stale.body.helpers), *[stale.dependencies, stale.types, stale.selections])
        self.write("main.crk", STATES["main.crk"][1])
        program_join.check_program(self.store)
        with self.assertRaises(RuntimeError) as raised: module_c.emit(self.store, verified=True)
        self.assertIn("lib.crk", str(raised.exception))
        self.assertIn("C text", str(raised.exception))

    def test_verify_finds_a_kept_function_that_was_written_into(self):
        self.request(verified=True)
        held = program_join.join(self.store).functions
        function = next(function for name, function in held.items() if "total" in name)
        function.children.pop()
        with self.assertRaises(RuntimeError) as raised: module_c.verify(self.store, module_c.emit(self.store))
        self.assertIn("was written into", str(raised.exception))

    def test_every_read_of_a_recording_table_is_recorded_or_whole_or_refused(self):
        class Observed:
            def __init__(self): self.read, self.whole = {}, False
        def tables():
            seen = Observed()
            table = module_c._Table({"f": "u_f"}); table.observed, table.kind = (lambda: seen), "symbol"
            names = module_c._Names(); names.names, names.observed, names.kind = {"f"}, (lambda: seen), "external"
            memo = module_c._Memo({"f": 1}); memo.observed, memo.reads, memo.open = (lambda: seen), {"f": (("g",), False)}, []
            functions = module_c._Functions({"f": 1})
            return seen, table, names, memo, functions
        seen, table, names, memo, functions = tables()
        self.assertEqual((table["f"], table.get("g"), "h" in table, "f" in names, memo["f"]), ("u_f", None, False, True, 1))
        self.assertEqual(list(seen.read), [("symbol", "f"), ("symbol", "g"), ("symbol", "h"), ("external", "f"), "g"])
        self.assertEqual(("x" in functions, functions.get("y"), functions["f"]), (False, None, 1))
        self.assertEqual(list(functions.read), ["x", "y", "f"])
        self.assertFalse(seen.whole or functions.whole)
        whole = [lambda t: dict(t), lambda t: sorted(t), lambda t: len(t), lambda t: t == {}, lambda t: t != {}, lambda t: t | {}, lambda t: {} | t,
                 lambda t: t.copy(), lambda t: list(t.items()), lambda t: list(t.values()), lambda t: t.keys(), lambda t: {**t}, lambda t: repr(t)]
        refused = [lambda t: t.pop("f"), lambda t: t.setdefault("g", 1), lambda t: t.update({}), lambda t: t.clear(), lambda t: t.popitem(),
                   lambda t: t.__delitem__("f"), lambda t: t.__ior__({})]
        for at, read in enumerate(whole):
            for which in (1, 3, 4):
                with self.subTest(read=at, table=which):
                    made = tables()
                    read(made[which])
                    self.assertTrue(made[4].whole if which == 4 else made[0].whole)
        for at, write in enumerate(refused + [lambda t: t.__setitem__("g", 1)]):
            for which in (1, 3, 4):
                if which == 3 and at == len(refused): continue  # a memo is filled
                with self.subTest(write=at, table=which), self.assertRaises(TypeError): write(tables()[which])
        with self.assertRaises(TypeError): tables()[3].get("f")
        for at, read in enumerate([lambda n: sorted(n), lambda n: len(n), lambda n: n == {"f"}, lambda n: set(n)]):
            with self.subTest(names=at):
                made = tables()
                read(made[2])
                self.assertTrue(made[0].whole)
        for at, read in enumerate([lambda n: n | set(), lambda n: set() | n, lambda n: n - set(), lambda n: n & set(), lambda n: n.union(()), lambda n: n.isdisjoint(()), lambda n: hash(n)]):
            with self.subTest(names_refused=at), self.assertRaises((TypeError, AttributeError)): read(tables()[2])

    # Controls: each of these must give a text that is not the clean one.

    def control(self, forget, name, state):
        self.request()
        module_c.FORGET.add(forget)
        self.write(name, STATES[name][state])
        program_join.check_program(self.store)
        return module_c.emit(self.store)

    def test_control_a_changed_content_that_is_ignored(self):
        self.assertIsNotNone(self.wrong(self.control("content", "lib.crk", 4)))

    def test_control_a_missing_side_output(self):
        # Only the kept text of total() spells its array. Forgotten from the first request on: a kept text is made there.
        module_c.FORGET.add("types")
        self.assertIsNotNone(self.wrong(self.control("types", "main.crk", 1)))

    def test_what_an_emission_read_is_recorded_and_can_be_forgotten(self):
        # No edit of this size changes the text of a reader, so this is not a control: it shows that the record exists.
        self.request()
        kept = self.store.keep_lowered.c.fragments
        self.assertTrue(any(fragment.dependencies for fragment in kept.values()))
        module_c.FORGET.add("dependencies")
        self.write("main.crk", STATES["main.crk"][4])
        self.request()
        self.assertEqual([fragment.dependencies for key, fragment in self.store.keep_lowered.c.fragments.items() if key[0] == "main"], [()])


if __name__ == "__main__":
    unittest.main()
