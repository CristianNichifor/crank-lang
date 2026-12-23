"""Frontend passes free what a request built when it ends, without the cyclic collector."""
import gc
from pathlib import Path
import tempfile
import unittest
from weakref import ref

from crank_lang.frontend import instance_chains
from crank_lang.frontend.c_interop import c_array_names, c_struct_definitions
from crank_lang.frontend.frontend import Fault, Node, Ty, compile_source
from crank_lang.frontend.modules import ModuleLoader, ParseCache
from crank_lang.ir.ir import lower

LIBRARY = '''pub const LIMIT: i32 = 4
pub type Box(comptime T: Type) { value: T }
pub type Pair(comptime T: Type) { left: Box(T), right: Box(T) }
pub fn twice(x: i32) -> i32 { return x * 2 }
'''
PROGRAM = '''import library.{Box, Pair, twice}
import "base:mem"

distinct type UserId = i32
error Low { Small }
error All { include Low, Big }
const TABLE: [2]i32 = [2]i32 { 3, 4 }

fn check(x: i32) -> All!i32 {
    if x < 1 { fail All.Small }
    return x
}
fn main(host: Host) -> i32 {
    let pair = Pair(i32) { left: Box(i32) { value: 1 }, right: Box(i32) { value: TABLE[1] } }
    let id = UserId.wrap(2)
    let checked = check(pair.right.value) catch |why| { return 1 }
    return twice(checked) - 8 + pair.left.value - 1
}
'''


class CycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        (self.folder / "library.crk").write_text(LIBRARY)
        self.entry = self.folder / "main.crk"
        self.entry.write_text(PROGRAM)
        # Only reference counts may free anything between here and the end of a test.
        gc.collect()
        enabled = gc.isenabled()
        gc.disable()
        self.addCleanup(gc.enable if enabled else gc.disable)

    def failing(self, action):
        """The code of the fault that action raises; the fault and its frames are gone on return."""
        try:
            action()
        except Fault as fault:
            return fault.diagnostic.code
        self.fail("no fault")

    def test_a_finished_load_dies_with_its_last_reference(self):
        loader = ModuleLoader(parse_cache=ParseCache())
        program, checker, diagnostics, _ = loader.load(self.entry)
        self.assertEqual([str(d.message) for d in diagnostics], [])
        dead = [ref(loader), ref(checker), ref(checker.data)]
        del loader, program, checker, diagnostics
        self.assertEqual([item() for item in dead], [None] * 3)

    def test_warm_edits_do_not_pile_up_loaders(self):
        cache, dead = ParseCache(), []
        for revision in range(4):
            self.entry.write_text(PROGRAM + f"fn edit() -> i32 {{ return {revision} }}\n")
            loader = ModuleLoader(parse_cache=cache)
            self.assertEqual(loader.load(self.entry)[2], [])
            dead.append(ref(loader))
            del loader
            self.assertIsNone(dead[-1](), revision)
        self.assertGreater(cache.hits, 0)

    def test_failed_resolution_releases_the_loader(self):
        cases = {
            "E205": "import library.{twice}\nfn main() { let twice = 1 }\n",  # a local walk
            "E294": 'import "base:mem"\nfn main() { let x = mem }\n',  # the rewriting walk
            "E220": 'import "base:mem"\nfn f(comptime T: Type, x: T) where T: Missing {}\nfn main() {}\n',  # before both
        }
        for code, source in cases.items():
            with self.subTest(code):
                self.entry.write_text(source)
                loader = ModuleLoader()
                self.assertEqual(self.failing(lambda: loader.discover(self.entry)), code)
                self.assertIsNone(loader._release_visit)
                dead = ref(loader)
                del loader
                self.assertIsNone(dead())

    def test_a_fault_in_an_import_releases_every_visit(self):
        (self.folder / "library.crk").write_text("pub fn twice(x: i32) -> i32 { let twice = x\n return twice }\n")
        loader = ModuleLoader()
        self.assertEqual(self.failing(lambda: loader.discover(self.entry)), "E205")
        dead = ref(loader)
        del loader
        self.assertIsNone(dead())

    def test_a_program_with_diagnostics_is_released(self):
        self.entry.write_text(PROGRAM.replace("return twice(checked)", "return true"))
        loader = ModuleLoader()
        _, checker, diagnostics, _ = loader.load(self.entry)
        self.assertTrue(diagnostics)
        dead = [ref(loader), ref(checker)]
        del loader, checker, _
        self.assertEqual([item() for item in dead], [None] * 2)

    def test_lowering_releases_its_checkers(self):
        seen, release = [], instance_chains.release_owner
        import crank_lang.ir.ir as ir_module

        def record(checker):
            seen.append(ref(checker))
            release(checker)
        self.addCleanup(setattr, ir_module, "release_owner", release)
        ir_module.release_owner = record
        _, checker, _, _ = ModuleLoader().load(self.entry)
        lowered = lower(checker)
        self.assertIn("main", lowered.functions)
        self.assertTrue(seen)
        self.assertEqual([item() for item in seen], [None] * len(seen))

    def test_chains_still_name_functions_after_release(self):
        _, checker, _, _ = ModuleLoader().load(self.entry)
        checker.display_names = {"each__closure3": "each"}
        self.assertEqual(checker.chains.spell("each__closure3"), "each")

        class Owner:
            def spell(self, name): return name.upper()
        owner = Owner()
        chains = instance_chains.InstanceChains(None, owner.spell)
        owner.chains = chains
        self.assertEqual(chains.spell("f"), "F")
        dead = ref(owner)
        del owner
        self.assertIsNone(dead())

    def test_substitution_reaches_nested_arguments(self):
        source = ("type Box(comptime T: Type) { value: T }\n"
                  "type Deep(comptime T: Type) { boxes: [3]Box(T), plain: i32 }\nfn main() {}\n")
        data = compile_source(source)[2].data
        fields = data.applied_fields(Ty("Deep", args=(Ty("u8"),)))
        self.assertEqual([ty for _, ty in fields],
                         [Ty("array", Ty("Box", args=(Ty("u8"),)), 3), Ty("i32")])

    def test_c_arrays_are_defined_inner_first_and_once(self):
        inner = Ty("array", Ty("i32"), 2)
        outer = Ty("array", inner, 3)
        fields = [Node("field", None, name, attrs={"type": ty}) for name, ty in (("a", outer), ("b", inner))]
        records = {"R": Node("type", None, "R", fields, {"c_layout": True})}
        names = c_array_names(records)
        self.assertEqual(names, {inner: "uni_c_array_0", outer: "uni_c_array_1"})
        typedefs = [line for line in c_struct_definitions(records, names) if line.startswith("typedef")]
        self.assertEqual([line.split("}")[-1] for line in typedefs], [" uni_c_array_0;", " uni_c_array_1;"])


if __name__ == "__main__":
    unittest.main()
