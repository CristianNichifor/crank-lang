"""One shared C struct declared independently in two imported Crank modules."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import CBackend, module_header
from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.c_interop import foreign_prototype, run_foreign_header_probe
from crank_lang.frontend.modules import compile_path


class SharedRecordTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def compile_modules(self, left, right):
        for name, alignment in (("left", left), ("right", right)):
            (self.folder / f"{name}.crk").write_text(f'''pub extern "C" type Packet {{
    tag: u8,
    {alignment}count: u64,
}}
extern "C" fn {name}_c(p: Packet) -> Packet;
export extern "C" fn {name}_call(p: Packet) -> Packet {{
    unsafe {{ return {name}_c(p) }}
}}
''')
        root = self.folder / "client.crk"
        root.write_text('''import left.{left_call}
import right.{right_call}
export extern "C" fn ready() -> bool { return true }
''')
        _, checker, diagnostics, _ = compile_path(root, target="native")
        return checker, diagnostics

    def test_alignment_is_part_of_both_header_definitions(self):
        for left, right in (("", "align(16) "), ("align(32) ", "align(16) ")):
            with self.subTest(left=left, right=right):
                _, diagnostics = self.compile_modules(left, right)
                self.assertCountEqual([d.code for d in diagnostics], ["E325", "E325"])
                for header in ("module.imports.h", "module.h"):
                    self.assertTrue(any(header in d.hint for d in diagnostics))
        # Neither an equal nor a weaker request changes the natural alignment.
        for alignment in ("align(4) ", "align(8) "):
            with self.subTest(alignment=alignment):
                _, diagnostics = self.compile_modules("", alignment)
                self.assertEqual(diagnostics, [])

    def emit(self):
        checker, diagnostics = self.compile_modules("align(16) ", "align(16) ")
        self.assertEqual(diagnostics, [])
        emitter = CBackend(checker)
        code, _ = emitter.generate()
        (self.folder / "module.c").write_text(code)
        for name, header in (("module.h", module_header(emitter)), ("module.imports.h", emitter.foreign_header())):
            self.assertEqual(header.count("struct Packet {"), 1)
            self.assertIn("_Alignof(struct Packet) == 16", header)
            self.assertIn("alignof(struct Packet) == 16", header)
            (self.folder / name).write_text(header)
        return emitter

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_tagless_foreign_header(self):
        emitter = self.emit()
        declarations = [foreign_prototype(fn, fn.attrs["c_symbol"]) + ";"
                        for fn in emitter.foreign_functions.values()]
        # Neither loader prefix removal nor typedef substitution may rewrite a path.
        header = self.folder / "m1__api struct Packet.h"
        api = '''typedef struct { uint8_t tag; _Alignas(16) uint64_t count; } Packet;
Packet left_c(Packet);
Packet right_c(Packet);
'''
        header.write_text(api)
        run_foreign_header_probe("clang", declarations, emitter.c_records, [header], self.folder)
        header.write_text(api.replace("_Alignas(16)", ""))
        with self.assertRaisesRegex(ValueError, "Packet.count offset"):
            run_foreign_header_probe("clang", declarations, emitter.c_records, [header], self.folder)

    def write_consumer(self):
        self.emit()
        (self.folder / "host.c").write_text('''#include "module.h"
#include "module.imports.h"
struct Packet left_c(struct Packet p) { p.count += p.tag; return p; }
struct Packet right_c(struct Packet p) { p.count *= 2; return p; }
int main(void) {
    struct Packet p = {1, 20};
    p = right_call(left_call(p));
    return p.count != 42 || p.tag != 1;
}
''')

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_consumer_without_target_sdk(self):
        self.write_consumer()
        for arch in ("x86_64", "aarch64"):
            for system in ("unknown-linux-gnu", "apple-macos11", "pc-windows-msvc"):
                target = f"{arch}-{system}"
                for language, standard in (("c", "c11"), ("c++", "c++17")):
                    with self.subTest(target=target, language=language):
                        subprocess.run(["clang", "--target=" + target, "-ffreestanding", "-nostdlibinc",
                                        "-x", language, "-std=" + standard, "-Werror", "-fsyntax-only", "host.c"],
                                       cwd=self.folder, check=True, timeout=30)

    @unittest.skipUnless(shutil.which("clang") or shutil.which("gcc"), "needs a native C compiler")
    def test_roundtrip(self):
        self.write_consumer()
        for driver, standard in (("clang++", "c++17"), ("g++", "c++17"), ("clang", "c11"), ("gcc", "c11")):
            if not shutil.which(driver): continue
            with self.subTest(driver=driver):
                if standard == "c++17":
                    args = ["-x", "c++", "-fsyntax-only", "host.c"]
                else:
                    # Windows CI provides lld-link. The default MSVC linker may be absent.
                    linker = host_target().link_options() if driver == "clang" else []
                    args = ["-O2", "module.c", "host.c", *linker, "-o", driver + "-host.exe"]
                subprocess.run([driver, "-std=" + standard, *args], cwd=self.folder, check=True, timeout=60)
                if standard == "c11":
                    subprocess.run([self.folder / (driver + "-host.exe")], check=True, timeout=10)
