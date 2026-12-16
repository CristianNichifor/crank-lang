"""align(N) on record fields: parsing, E350, layouts on both targets, emitted C and module.h."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.shared.backend_layouts import BackendLayouts
from crank_lang.frontend.frontend import Fault, Ty
from crank_lang.frontend.modules import ModuleLoader, compile_path
from crank_lang.incremental.checked_dependencies import _record_layouts
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]

PADDED = """type Padded {
    align(128) value: u64
}

type Lanes {
    first: Padded
    second: Padded
    tag: u8
}

type Low {
    align(4) value: u64
    align(16) word: u32
}

fn main() -> i32 {
    let lanes = Lanes { first: Padded { value: 1 }, second: Padded { value: 2 }, tag: 3 }
    let low = Low { value: 1, word: 2 }
    return 0
}
"""

EXPORT = """extern "C" type Slots {
    head: u64
    align(128) tail: u64
    count: u32
}

export extern "C" fn tail_of(slots: Slots) -> u64 {
    return slots.tail
}
"""

HOST_C = """#include "module.h"
int main(void) { struct Slots s = {1, 2, 3}; return tail_of(s) == 2 ? 0 : 1; }
"""

HOST_CXX = """#include "module.h"
int main() { Slots s{}; s.tail = 2; return tail_of(s) == 2 ? 0 : 1; }
"""


def compiled(source):
    folder = tempfile.TemporaryDirectory()
    path = Path(folder.name) / "main.crk"
    path.write_text(source)
    _, checker, diagnostics, _ = compile_path(path)
    folder.cleanup()
    return checker, diagnostics


def codes(source):
    try: return [d.code for d in compiled(source)[1]]
    except Fault as fault: return [fault.diagnostic.code]


class ParseTest(unittest.TestCase):
    def test_rejections(self):
        for field in ("align(48) value: u64", "align(0) value: u64", "align(8192) value: u64", "align(x) value: u64"):
            with self.subTest(field=field):
                self.assertEqual(codes(f"type P {{ {field} }}\nfn main() -> i32 {{ return 0 }}\n"), ["E350"])
        self.assertEqual(codes("context C { align(64) value: u64 }\nfn main() -> i32 { return 0 }\n"), ["E350"])

    def test_accepted_forms(self):
        checker, diagnostics = compiled("type P { align(0x40) value: u64, private align(4096) page: u8, align: u8 }\n"
                                        "fn main() -> i32 { return 0 }\n")
        self.assertEqual(diagnostics, [])
        fields = {f.value: f.attrs.get("align") for f in checker.records["P"].children}
        self.assertEqual(fields, {"value": 64, "page": 4096, "align": None})
        self.assertTrue(checker.records["P"].children[1].attrs["private"])

    def test_heap_blocks_hold_at_most_sixteen(self):
        heap = "fn main() -> i32 {{ mut heap = system_allocator() let b = buffer_reserve({}, mut heap, 1) catch {{ return 1 }} return 0 }}\n"
        self.assertEqual(codes("type P { align(32) value: u64 }\ntype Q { p: P }\n" + heap.format("Q")), ["E350"])
        self.assertEqual(codes("type P { align(16) value: u64 }\n" + heap.format("P")), [])


class LayoutTest(unittest.TestCase):
    def test_both_targets_place_aligned_fields(self):
        checker, diagnostics = compiled(PADDED)
        self.assertEqual(diagnostics, [])
        layouts = BackendLayouts(lower(checker).records)
        for target in ("native64", "wasm32"):
            with self.subTest(target=target):
                lanes = layouts.layout(Ty("Lanes"), target)
                self.assertEqual((lanes.size, lanes.alignment), (384, 128))
                self.assertEqual([f.offset for f in lanes.fields], [0, 128, 256])
                self.assertEqual(lanes.fields[0].layout.size, 128)
                # align(N) never lowers alignment.
                low = layouts.layout(Ty("Low"), target)
                self.assertEqual([f.offset for f in low.fields], [0, 16])
                self.assertEqual((low.size, low.alignment), (32, 16))

    def test_layout_identity_holds_the_alignment(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(PADDED)
            _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
            self.assertEqual(diagnostics, [])
            layouts = _record_layouts(lower(checker, stable_bindings=True))
        self.assertEqual(layouts["Padded"].fields[0][-1], ("align", 128))
        self.assertEqual(len(layouts["Lanes"].fields[0]), 3)

    def test_emitted_c_keeps_the_stricter_alignment(self):
        checker, _ = compiled(PADDED)
        source, _ = CBackend(lower(checker)).generate()
        self.assertIn("_Alignas(128) _Alignas(uni_u64) uni_u64 f_value;", source)
        self.assertIn("_Alignas(4) _Alignas(uni_u64) uni_u64 f_value;", source)
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "module.c").write_text(source)
            for compiler, flags in (("clang", ()), ("gcc", ()), ("clang", ("--target=wasm32", "-ffreestanding"))):
                if not shutil.which(compiler): continue
                with self.subTest(compiler=compiler, flags=flags):
                    result = subprocess.run([compiler, "-std=c11", "-fsyntax-only", "-w", *flags, "module.c"],
                                            cwd=folder, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)


class HeaderTest(unittest.TestCase):
    def test_c_and_cxx_hosts_agree_on_the_layout(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / "slots.crk").write_text(EXPORT)
            build = subprocess.run([sys.executable, str(ROOT / "crank"), "build", "slots.crk", "-o", "out", "--target", "native"],
                                   cwd=folder, capture_output=True, text=True, timeout=120)
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            header = (folder / "out" / "module.h").read_text()
            self.assertIn("CRANK_ALIGNAS(128) uint64_t tail;", header)
            self.assertIn("_Static_assert(sizeof(struct Slots) == 256 && _Alignof(struct Slots) == 128", header)
            self.assertIn("static_assert(sizeof(struct Slots) == 256 && alignof(struct Slots) == 128", header)
            (folder / "host.c").write_text(HOST_C)
            (folder / "host.cpp").write_text(HOST_CXX)
            for compiler, standard, host in (("clang", "-std=c11", "host.c"), ("gcc", "-std=c11", "host.c"),
                                             ("clang++", "-std=c++17", "host.cpp"), ("g++", "-std=c++17", "host.cpp")):
                if not shutil.which(compiler): continue
                with self.subTest(compiler=compiler):
                    result = subprocess.run([compiler, standard, "-Wall", "-Werror", "-Wno-psabi", "-fsyntax-only", "-Iout", host],
                                            cwd=folder, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
