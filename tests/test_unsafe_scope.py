import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from crank_lang.frontend import frontend
from crank_lang.frontend.modules import ModuleLoader, bundled_core
from crank_lang.frontend.frontend import core_module_path, compile_source, Fault, Ty, in_core_collection, plain_pointee, reject_foreign_features


ROOT = Path(__file__).resolve().parents[1]


class Token:
    def __init__(self, file): self.file = file


def load(source):
    program, _, _, diagnostics = compile_source(source)
    assert not diagnostics, diagnostics
    return program


class UnsafeScopeTests(unittest.TestCase):
    def test_plain_unsafe_block_is_accepted_by_every_target(self):
        program = load("fn main() -> i32 {\n    unsafe {\n        print(1)\n    }\n    return 0\n}\n")
        for target in ("interpreter", "wasm", "direct-wasm"):
            reject_foreign_features(program, target)

    def test_extern_stays_native_only(self):
        source = 'extern "C" fn c_abs(value: i32) -> i32;\nfn main() -> i32 {\n    unsafe {\n        return c_abs(-1)\n    }\n}\n'
        program = load(source)
        with self.assertRaises(Fault) as caught:
            reject_foreign_features(program, "wasm")
        self.assertEqual(caught.exception.diagnostic.code, "E212")

    def test_c_pointer_operations_without_an_extern_stay_native_only(self):
        body = {"pointer_of": "let p = c.pointer_of(a)",
                "read": "print(c.read(view))",
                "cast": "let p = c.cast(view, i8)",
                "offset": "let p = c.offset(view, 1)",
                "write": "c.write(out, 9 as u8)",
                "slice_from": "let s = c.slice_from(view, 2)\n        print(s.len)"}
        for operation, statement in body.items():
            source = ('import "base:c"\nfn use(a: [4]u8, view: Ptr(u8), out: MutPtr(u8)) {\n    unsafe {\n        '
                      + statement + '\n    }\n}\nfn main() {}\n')
            program = load(source)
            for target in ("interpreter", "wasm", "direct-wasm"):
                with self.subTest(operation=operation, target=target):
                    with self.assertRaises(Fault) as caught:
                        reject_foreign_features(program, target)
                    self.assertEqual(caught.exception.diagnostic.code, "E212")

    def test_c_pointer_fixture_runs_natively_and_is_rejected_elsewhere(self):
        fixture = ROOT / "tests" / "native-c-interop" / "pointers.crk"
        for backend in ("interpreter", "wasm", "direct-wasm", "native"):
            if backend != "interpreter" and not shutil.which("clang"): continue
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, ROOT / "crank", "run", "--backend", backend, fixture],
                                        capture_output=True, text=True, timeout=120)
                self.assertNotIn("Traceback", result.stderr)
                if backend == "native":
                    self.assertEqual((result.returncode, result.stdout), (0, "1 9 4\n9\n"), result.stderr)
                else:
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn("error[E212]", result.stderr)
                    self.assertEqual(result.stdout.count("1 9 4"), 0)

    @unittest.skipUnless(shutil.which("clang"), "Clang is required")
    def test_a_view_of_c_memory_moves_on_inside_its_block(self):
        fixture = ROOT / "tests" / "native-c-interop" / "view-moves.crk"
        result = subprocess.run([sys.executable, ROOT / "crank", "run", "--backend", "native", fixture], capture_output=True, text=True, timeout=120)
        self.assertEqual((result.returncode, result.stdout), (0, "1234 3 2\n"), result.stderr)

    def test_plain_pointees(self):
        for ty in (Ty("u8"), Ty("f64"), Ty("bool"), Ty("Opaque"), Ty("array", Ty("u32"), 4),
                   Ty("Ptr", args=(Ty("u8"),))):
            self.assertTrue(plain_pointee(ty), ty)
        for ty in (Ty("str"), Ty("slice", Ty("u8")), Ty("buffer", Ty("u8")), Ty("error", Ty("u8")),
                   Ty("Point"), Ty("Ptr", args=(Ty("str"),))):
            self.assertFalse(plain_pointee(ty), ty)

    def test_core_collection_membership(self):
        self.assertTrue(in_core_collection(Token(ROOT / "core" / "bytes.crk")))
        self.assertFalse(in_core_collection(Token(ROOT / "examples" / "bytes.crk")))
        self.assertFalse(in_core_collection(Token(None)))
        self.assertTrue(in_core_collection(Token(ROOT / "core" / "nested" / "deeper" / "bytes.crk")))
        self.assertFalse(in_core_collection(Token(ROOT / "core.crk")))
        self.assertFalse(in_core_collection(Token(ROOT / "examples" / "core" / "bytes.crk")))
        self.assertTrue(bundled_core(ROOT / "core" / "bytes.crk"))
        self.assertTrue(bundled_core(ROOT / "core" / "nested" / "deeper" / "bytes.crk"))
        self.assertFalse(bundled_core(ROOT / "examples" / "core" / "bytes.crk"))

    def test_nested_core_module_has_no_unsafe_and_no_extern(self):
        # import "core:nested/probe" reads core/nested/probe.crk: the rule follows the collection, not one folder.
        sources = {"unsafe block": "fn main() {\n    unsafe {\n        print(1)\n    }\n}\n",
                   "extern": 'extern "C" fn c_abs(value: i32) -> i32;\nfn main() {}\n'}
        for folder in (ROOT / "core", ROOT / "core" / "nested", ROOT / "core" / "nested" / "deeper"):
            for name, source in sources.items():
                with self.subTest(folder=folder.relative_to(ROOT), source=name):
                    loader = ModuleLoader()
                    entry = folder / "unsafe_probe.crk"
                    loader.inline_sources[entry] = source
                    try: codes = [d.code for d in loader.load(entry)[2]]
                    except Fault as error: codes = [error.diagnostic.code]
                    self.assertEqual(codes, ["E374"])


class BundledFolderTests(unittest.TestCase):
    def test_nested_bundled_modules_belong_to_no_library(self):
        from crank_lang.frontend.modules import PROJECT_COLLECTION, _BUNDLED_FOLDERS, module_owners
        from crank_lang.semantics.host_uses import Libraries, UNOWNED
        project = ROOT / "examples"
        entry = project / "main.crk"
        direct, nested = ROOT / "core" / "bytes.crk", ROOT / "core" / "nested" / "bytes.crk"
        beside, in_base = ROOT / "core" / "nested" / "helper.crk", ROOT / "base" / "nested" / "atomic.crk"
        imports = [(entry, "core:bytes", direct, None), (entry, "core:nested/bytes", nested, None),
                   (nested, "helper", beside, None), (entry, "base:nested/atomic", in_base, None)]
        owners, unclear = module_owners(entry, imports, {PROJECT_COLLECTION: project})
        self.assertEqual((owners, unclear), ({str(entry): PROJECT_COLLECTION}, []))
        libraries = Libraries(owners, _BUNDLED_FOLDERS)
        for path in (direct, nested, beside, in_base):
            self.assertIsNone(libraries.owner(str(path)), path)
        for path in (ROOT / "core.crk", ROOT / "corelike" / "bytes.crk", project / "core" / "bytes.crk"):
            self.assertEqual(libraries.owner(str(path)), UNOWNED, path)
        self.assertEqual(libraries.owner(""), UNOWNED)

    def test_enum_not_in_scope_hint_spells_the_nested_core_import(self):
        loader = ModuleLoader()
        folder, entry = ROOT / "core" / "nested", ROOT / "examples" / "shade_probe.crk"
        loader.inline_sources[folder / "shade.crk"] = (
            "pub enum Shade(comptime T: Type) { Dark(T), Light }\n"
            "pub fn pick() -> Shade(u8) { return Shade(u8).Dark(1) }\n")
        loader.inline_sources[folder / "user.crk"] = (
            'import "core:nested/shade"\npub fn pick() -> shade.Shade(u8) { return shade.pick() }\n')
        loader.inline_sources[entry] = (
            'import "core:nested/user"\nfn main() {\n    match user.pick() {\n'
            '        Shade.Dark(v) { print(v) }\n        Shade.Light { print(2) }\n    }\n}\n')
        try: found = loader.load(entry)[2][0]
        except Fault as error: found = error.diagnostic
        self.assertEqual(found.code, "E190")
        self.assertEqual(found.hint, 'Write import "core:nested/shade" and name the variant shade.Shade.Dark.')

    def test_core_module_path(self):
        self.assertEqual(core_module_path(Token(ROOT / "core" / "option.crk")), "option")
        self.assertEqual(core_module_path(Token(ROOT / "core" / "nested" / "deeper" / "shade.crk")), "nested/deeper/shade")
        self.assertIsNone(core_module_path(Token(ROOT / "examples" / "option.crk")))
        self.assertIsNone(core_module_path(Token(None)))


if __name__ == "__main__":
    unittest.main()
