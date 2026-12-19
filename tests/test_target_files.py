"""Modules with a file per target: selection, one interface, every target checked, and cache keys."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.frontend.target_files import TARGETS, file_target, module_stem

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests/fixtures/target-files"
TOOLS = shutil.which("clang") and shutil.which("node")


def crank(*args):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, args)], capture_output=True, text=True, timeout=180, cwd=ROOT)


class TargetFileCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def files(self, **sources):
        """Write os_native=... as os.native.crk and main=... as main.crk; returns main.crk."""
        for name, source in sources.items(): (self.root / (name.replace("_", ".") + ".crk")).write_text(source)
        return self.root / "main.crk"

    def outcome(self, path, target=None):
        try: diagnostics = compile_path(path, target=target)[2]
        except Fault as fault: diagnostics = [fault.diagnostic]
        return diagnostics[0] if diagnostics else None

    def refused(self, path, code, *texts, target=None):
        found = self.outcome(path, target)
        self.assertIsNotNone(found, "accepted")
        self.assertEqual(found.code, code, found.message)
        for text in texts: self.assertIn(text, f"{found.message} {found.hint}")
        return found


MAIN = "import os.{name}\nfn main() { print(name()) }\n"


def named(text): return f'export fn name() -> str {{ return "{text}" }}\n'


class SelectionTests(TargetFileCase):
    def chosen(self, path, target=None):
        _, checker, diagnostics, sources = compile_path(path, target=target)
        self.assertEqual(diagnostics, [])
        return {Path(file).name for file in sources}, checker.target_files

    def test_the_name_tells_the_target(self):
        self.assertEqual(TARGETS, ("native", "wasm"))
        for name, target, stem in (("os.crk", None, "os"), ("os.native.crk", "native", "os"), ("os.wasm.crk", "wasm", "os"),
                                   ("os.linux.crk", None, "os.linux"), ("native.crk", None, "native"), ("a.b.wasm.crk", None, "a.b.wasm")):
            self.assertEqual((file_target(name), module_stem(name)), (target, stem), name)

    def test_one_file_is_read_for_each_target(self):
        main = self.files(main=MAIN, os_native=named("n"), os_wasm=named("w"))
        self.assertEqual(self.chosen(main), ({"main.crk", "os.native.crk"}, ("native", ("os",))))
        self.assertEqual(self.chosen(main, "wasm"), ({"main.crk", "os.wasm.crk"}, ("wasm", ("os",))))

    def test_a_plain_module_names_no_target(self):
        main = self.files(main=MAIN, os=named("all"))
        for target in (None, *TARGETS): self.assertEqual(self.chosen(main, target), ({"main.crk", "os.crk"}, None))

    def test_no_file_for_the_target(self):
        main = self.files(main=MAIN, os_wasm=named("w"))
        found = self.refused(main, "E297", "Module os has no file for target native", "os.wasm.crk", "Add os.native.crk")
        self.assertEqual((found.token.file, found.token.line), (str(main), 1))
        self.assertIsNone(self.outcome(main, "wasm"))

    def test_no_file_at_all_stays_e202(self):
        self.refused(self.files(main=MAIN), "E202", "os.crk")

    def test_two_files_for_one_target(self):
        main = self.files(main=MAIN, os=named("all"), os_wasm=named("w"))
        # Also for native, where only the plain file would fit: adding a file never changes another target silently.
        for target in TARGETS: self.refused(main, "E298", "Two files serve wasm for module os", "os.crk", "os.wasm.crk", target=target)

    def test_a_collection_selects_too(self):
        library = self.root / "library"
        library.mkdir()
        (self.root / "crank.toml").write_text('[collections]\nlib = "library"\n')
        main = self.files(main='import "lib:os"\nfn main() { print(os.name()) }\n')
        (library / "os.wasm.crk").write_text(named("w"))
        from crank_lang.frontend.lockfile import lock_command
        self.assertEqual(lock_command(self.root, out=lambda line: None), 0)
        self.refused(main, "E297", "os.wasm.crk")
        (library / "os.native.crk").write_text(named("n"))
        self.refused(main, "E802", "os.native.crk", "not in", target="wasm")
        self.assertEqual(lock_command(self.root, out=lambda line: None), 0)
        self.assertEqual(self.chosen(main)[0], {"main.crk", "os.native.crk"})

    def test_named_root_pins_other_target_files_read_for_interface_checks(self):
        from crank_lang.frontend.lockfile import lock_command, set_unlocked
        library = self.root / "library"
        library.mkdir()
        (self.root / "crank.toml").write_text('[collections]\nlib = "library"\n')
        main = self.files(main='import "lib:os"\nfn main() { print(os.name()) }\n')
        for target in TARGETS:
            (library / f"os.{target}.crk").write_bytes(named(target).encode())
        self.assertEqual(lock_command(self.root, out=lambda line: None), 0)
        for target, sibling in (("native", "wasm"), ("wasm", "native")):
            with self.subTest(target=target):
                other = library / f"os.{sibling}.crk"
                original = other.read_bytes()
                other.write_bytes(original.replace(b"\n", b"\r\n"))
                try:
                    found = self.refused(main, "E802", other.name, "differs from", target=target)
                    self.assertEqual((found.token.file, found.token.line), (str(main), 1))
                    set_unlocked(True)
                    self.assertEqual(self.chosen(main, target)[0], {"main.crk", f"os.{target}.crk"})
                finally:
                    set_unlocked(False)
                    other.write_bytes(original)
                self.assertIsNone(self.outcome(main, target))

    def test_the_entry_file_names_its_target(self):
        self.files(os_native=named("n"), os_wasm='import other.{name_of}\nexport fn name() -> str { return name_of() }\n',
                   other_native='export fn name_of() -> str { return "n" }\n', other_wasm='export fn name_of() -> str { return "w" }\n')
        self.assertEqual(self.chosen(self.root / "os.wasm.crk")[0], {"os.wasm.crk", "other.wasm.crk"})
        self.refused(self.root / "os.wasm.crk", "E297", "for target wasm, not native", target="native")

    def test_a_link_to_a_file_keeps_its_target(self):
        main = self.files(main=MAIN, os_native=named("n"), shared=named("w") + "export fn more() {}\n")
        os.symlink(self.root / "shared.crk", self.root / "os.wasm.crk")
        self.refused(main, "E299", "more")


class InterfaceTests(TargetFileCase):
    def pair(self, native, wasm):
        return self.files(main="import os.{f}\nfn main() { f() }\n", os_native=native + "\nexport fn f() {}\n", os_wasm=wasm + "\nexport fn f() {}\n")

    def test_bodies_and_private_declarations_may_differ(self):
        main = self.pair("fn helper() -> i32 { return 1 }\nexport fn g(x: i32) -> i32 { return x + helper() }",
                         "type Local { a: i32 }\nexport fn g(x: i32) -> i32 {\n    let l = Local { a: x }\n    return l.a\n}")
        for target in TARGETS: self.assertIsNone(self.outcome(main, target))

    def test_layout_order_and_comments_do_not_count(self):
        main = self.pair("pub type P { a: i32, b: i32 }\nexport fn g(p: P) -> i32 { return p.a }",
                         "// other\nexport fn g(p: P)\n    -> i32 { return p.b }\npub type P {\n    a: i32,\n    b: i32,\n}")
        self.assertIsNone(self.outcome(main))

    def test_imports_may_bind_other_names(self):
        main = self.pair('import "core:mem"\nexport fn g() -> mem.Error!void { return }',
                         'import "core:mem" as memory\nexport fn g() -> memory.Error!void { return }')
        self.assertIsNone(self.outcome(main))

    def test_the_same_spelling_of_another_import_differs(self):
        for name in ("a", "b"): (self.root / f"{name}.crk").write_text("pub type T { x: i32 }\n")
        main = self.pair("import a.{T}\nexport fn g(t: T) {}", "import b.{T}\nexport fn g(t: T) {}")
        self.refused(main, "E299", "g")

    def test_each_declared_part_counts(self):
        for native, wasm, name in (
                ("export fn g(x: i32) {}", "export fn g(x: i64) {}", "g"),
                ("export fn g(x: []u8) {}", "export fn g(x: mut []u8) {}", "g"),
                ("export fn g() -> i32 { return 1 }", "export fn g() -> i64 { return 1 }", "g"),
                ("export fn g() {}", "fn g() {}", "g"),
                ("", "export fn g() {}", "g"),
                ("pub type P { a: i32 }", "pub type P { a: i32, b: i32 }", "P"),
                ("pub type P { a: i32, b: i32 }", "pub type P { b: i32, a: i32 }", "P"),
                ("pub enum K { A, B }", "pub enum K { B, A }", "K"),
                ('pub error E { A = "a" }', 'pub error E { A = "b" }', "E"),
                ("pub const N: usize = 4", "pub const N: usize = 8", "N"),
                # A private declaration that an exported one names is part of the interface.
                ("const M: usize = 4\npub const N: usize = M", "const M: usize = 8\npub const N: usize = M", "M"),
                ("type H { a: i32 }\npub type P { h: H }", "type H { a: i64 }\npub type P { h: H }", "H"),
                ("import \"base:cleanup\"\npub type P { a: i32 }\nimpl cleanup.Cleanup for P { fn cleanup(self: mut P) {} }", "pub type P { a: i32 }", "Cleanup for P"),
                ("pub trait S { fn s(self: ref Self) -> i32 }", "pub trait S { fn s(self: ref Self) -> i64 }", "S"),
                ("export fn g(comptime N: usize, a: [N]u8) where N > 0 {}", "export fn g(comptime N: usize, a: [N]u8) where N > 1 {}", "g")):
            with self.subTest(native=native, wasm=wasm):
                main = self.pair(native, wasm)
                for target in TARGETS: self.refused(main, "E299", name, target=target)

    def test_the_error_shows_both_declarations(self):
        found = self.refused(self.pair("export fn g(x: i32) {}", "export fn g(x: i64) {}"), "E299",
                             "os.native.crk and os.wasm.crk", "fn g(x: i32)", "fn g(x: i64)")
        self.assertEqual((Path(found.token.file).name, found.token.line), ("os.native.crk", 1))
        self.refused(self.pair("export fn g() {}", "fn g() {}"), "E299", "os.native.crk declares g, but os.wasm.crk does not")

    def test_a_syntax_error_in_the_other_file_is_reported(self):
        found = self.refused(self.pair("", "export fn g( {}"), "E002")
        self.assertEqual(Path(found.token.file).name, "os.wasm.crk")


class CommandTests(TargetFileCase):
    def test_check_covers_every_target(self):
        main = self.files(main=MAIN, os_native=named("n"), os_wasm="export fn name() -> str { return 1 }\n")
        ran = crank("check", main)
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("os.wasm.crk:1:", ran.stdout + ran.stderr)
        self.assertIn("The program fails for target wasm.", ran.stdout + ran.stderr)
        self.assertEqual(crank("check", "--target", "native", main).returncode, 0)
        self.files(os_wasm=named("w"))
        ran = crank("check", main)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertIn("Checked for targets native and wasm: os has a file for each.", ran.stdout)
        self.assertTrue(json.loads(crank("check", "--json", main).stdout)["ok"])

    def test_a_native_file_may_use_c(self):
        ran = crank("check", FIXTURES / "with-c.crk")
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)

    def test_one_build_is_for_one_target(self):
        ran = crank("build", "-o", self.root / "out", FIXTURES / "main.crk")
        self.assertEqual(ran.returncode, 1)
        self.assertIn("clock has a file for each target", ran.stderr)
        self.assertIn("--target native or --target wasm", ran.stderr)

    def test_a_backend_refuses_the_files_of_another_target(self):
        from crank_lang.backends.c.backend import build
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
        _, checker, _, _ = compile_path(FIXTURES / "main.crk")
        for action in (lambda: build_direct(checker, self.root / "d"), lambda: build(checker, self.root / "c", "wasm"), lambda: build(checker, self.root / "b")):
            with self.assertRaisesRegex(ValueError, "clock"): action()

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_four_backends(self):
        ran = crank("test", "--backend", "all", FIXTURES / "main.crk")
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.count("2/2 tests passed"), 4, ran.stdout)
        for backend, name in (("interpreter", "native"), ("native", "native"), ("wasm", "wasm"), ("direct-wasm", "wasm")):
            self.assertEqual(crank("run", "--backend", backend, FIXTURES / "main.crk").stdout.split("\n")[0], f"{name} 7", backend)

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_builds_for_both_targets_in_one_folder(self):
        out = self.root / "out"
        for arguments, name in ((("--target", "native"), "native"), (("--target", "wasm"), "wasm"), (("--target", "native", "--release"), "native"),
                                (("--target", "wasm", "--wasm-backend", "direct"), "wasm"), (("--target", "wasm", "--wasi"), "wasm")):
            built = crank("build", *arguments, "-o", out, FIXTURES / "main.crk")
            self.assertEqual(built.returncode, 0, built.stderr)
            command = [out / host_target().program_name] if name == "native" else ["node", ROOT / "runtime/js/wasm-call.mjs", out]
            if "--wasi" in arguments: continue
            self.assertEqual(subprocess.run(command, capture_output=True, text=True, timeout=30).stdout, f"{name} 7\n", arguments)


class CacheKeyTests(TargetFileCase):
    def test_a_manifest_depends_on_every_file_of_the_module(self):
        from crank_lang.incremental.semantic_dependencies import capture_manifest, manifest_still_holds
        main = self.files(main=MAIN, os=named("all"))
        plain = capture_manifest(main)
        self.assertTrue(manifest_still_holds(plain, str(main)))
        self.files(os_wasm=named("w"))  # two files for wasm now
        self.assertFalse(manifest_still_holds(plain, str(main)))
        (self.root / "os.crk").rename(self.root / "os.native.crk")
        both = capture_manifest(main)
        self.assertNotEqual(both, plain)
        self.assertEqual({Path(source.path).name for source in both.sources}, {"main.crk", "os.native.crk", "os.wasm.crk"})
        self.files(os_wasm="export fn name() -> i32 { return 1 }\n")  # another interface
        self.assertFalse(manifest_still_holds(both, str(main)))

    def test_a_resolution_record_sees_a_new_file(self):
        from crank_lang.incremental.resolver_freshness import ResolutionChanged, capture_resolution
        main = self.files(main=MAIN, os_native=named("n"))
        record = capture_resolution(main)
        self.assertEqual(record.revalidate(), record)
        self.files(os_wasm=named("w"))
        with self.assertRaises(ResolutionChanged): record.revalidate()

    def test_names_in_the_output_are_those_of_the_module(self):
        from crank_lang.ir.ir import lower
        main = self.files(main=MAIN, os_native=named("n"), os_wasm=named("w"))
        names = {target: compile_path(main, target=target)[0].attrs["module_names"] for target in TARGETS}
        self.assertEqual(names, dict.fromkeys(TARGETS, ("", "os")))


class InterfaceTests(TargetFileCase):
    """crank api on a module with a file per target, and on a module that imports one."""
    def documents(self, path, declared=False, targets=(None, None)):
        from crank_lang.semantics.module_interface import Interface
        return [Interface(FIXTURES / path.format(target), chosen).document(declared) for target, chosen in zip(TARGETS, targets)]

    def test_the_files_have_one_name_and_one_declared_hash(self):
        for name in ("clock", "absolute"):
            native, wasm = self.documents(name + ".{}.crk", declared=True)
            self.assertEqual(native["module"], name)
            self.assertEqual(native, wasm)

    def test_what_is_inferred_belongs_to_one_file(self):
        native, wasm = self.documents("absolute.{}.crk")
        self.assertEqual([found["items"]["absolute"]["effects"]["host"] for found in (native, wasm)], [["extern", "unsafe"], []])
        hashes = [found["items"]["absolute"]["hash"] for found in (native, wasm)]
        self.assertEqual({group for group in hashes[0] if hashes[0][group] != hashes[1][group]}, {"effects", "task"})

    def test_an_importer_is_read_for_the_chosen_target(self):
        main = self.root / "main.crk"
        for file in FIXTURES.glob("absolute.*.crk"): shutil.copy(file, self.root)
        main.write_text("import absolute.{absolute}\npub fn size(x: i32) -> i32 { return absolute(x) }\n")
        shown = {target: crank("api", main, *target) for target in ((), ("--target", "native"), ("--target", "wasm"))}
        self.assertEqual(shown[()].stdout, shown["--target", "native"].stdout)
        self.assertIn("reaches: extern, unsafe", shown[()].stdout)
        self.assertEqual(shown["--target", "wasm"].stdout, "pub fn size(x: i32) -> i32\n")

    def test_files_that_differ_have_no_interface(self):
        self.files(os_native=named("n"), os_wasm="export fn name() {}\n")
        refused = crank("api", self.root / "os.native.crk")
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("E299", refused.stderr)


class EditorTests(TargetFileCase):
    def test_the_server_reads_the_files_of_the_open_file_s_target(self):
        import io
        from crank_lang.tooling.lsp_server import Server
        self.files(os_native='import other.{f}\nexport fn g() { f() }\n', os_wasm='import other.{f}\nexport fn g() { f() }\n',
                   other_native="export fn f() {}\n", other_wasm="export fn f() {}\n")
        for target in TARGETS:
            analysis = Server(io.BytesIO()).analyse(str(self.root / f"os.{target}.crk"))
            self.assertIn(str(self.root / f"other.{target}.crk"), analysis.sources)
            self.assertFalse(any(analysis.grouped.values()), analysis.grouped)
        self.files(other_wasm="export fn f(x: i32) {}\n")
        grouped = Server(io.BytesIO()).analyse(str(self.root / "os.native.crk")).grouped
        self.assertEqual([d.code for found in grouped.values() for d in found], ["E299"])


if __name__ == "__main__":
    unittest.main()
