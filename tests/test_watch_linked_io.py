"""Linked incremental builds of a native stream consumer and its C adapter."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.incremental import module_c, program_join
from crank_lang.incremental.module_store import ModuleStore, WholeProgram


DEMO = Path(__file__).resolve().parents[1] / "examples/native-c-zstd/main.crk"


class LinkedStreamTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry = self.root / "main.crk"
        self.source = DEMO.read_text()
        self.entry.write_text(self.source)
        self.enterContext(patch.dict(program_join.COUNTS))

    def test_stream_and_adapter_edits_match_clean_ir_and_c(self):
        store = module_c.keep(program_join.keep(ModuleStore(self.entry), include_tests=False))
        store.entry_exports = store.scalar_imports = store.slice_imports = True
        store.record_imports = store.dependency_imports = store.dependency_records = store.manifest_inputs = True

        def compare(source):
            self.entry.write_text(source)
            checked = program_join.check_program(store)
            self.assertFalse(checked.diagnostics)
            ir = program_join.verify(store)
            self.assertEqual(len(ir.foreign_functions), 2)
            result = module_c.emit(store)
            self.assertIsNotNone(result)
            self.assertIsNone(module_c.difference(result, module_c.clean(store)))
            store.keep_reached()
            return result

        original = compare(self.source)
        with patch("crank_lang.incremental.module_store._check_linked_tokens", side_effect=AssertionError):
            compare(self.source)
        self.assertFalse(store.rechecked)
        compare(self.source.replace("65536", "32768"))
        self.assertEqual(store.rechecked, [str(self.entry)])
        compare(self.source.replace("zstd_pack", "pack_block"))
        self.assertIsNone(module_c.difference(original, compare(self.source)))

        # A comment can change into a real pointer on the next save.
        compare(self.source + "// type Extra { raw: Ptr(u8) }\n")
        self.entry.write_text(self.source + "   type Extra { raw: Ptr(u8) }\n")
        with self.assertRaisesRegex(WholeProgram, "^C interface$"):
            program_join.check_program(store)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "hosted Linux with Clang")
    def test_linked_stream_publication_and_recovery(self):
        from tests.test_build_watch import PROGRAM, Script, ordinary
        # A deterministic copy adapter exercises the same ABI without libzstd.
        adapter = self.root / "adapter.o"
        header = DEMO.with_name("adapter.h")
        provider = """
#include <stdint.h>
#include <stddef.h>
#include <string.h>
int64_t zstd_pack(const uint8_t *src, size_t n, uint8_t *dst, size_t capacity) {
    if (n > capacity) return -1;
    memcpy(dst, src, n);
    return (int64_t)n;
}
int64_t zstd_unpack(const uint8_t *src, size_t n, uint8_t *dst, size_t capacity) {
    return zstd_pack(src, n, dst, capacity);
}
"""
        subprocess.run(["clang", "-fPIC", "-x", "c", "-c", "-", "-o", adapter],
                       input=provider, text=True, check=True, timeout=30)
        out, fresh = self.root / "watched", self.root / "fresh"
        options = ("--target", "native", "--native-artifact", "exe",
                   "--foreign-object", adapter, "--foreign-header", header, "--build-facts")
        watch = Script(self.entry, out, [], *options, incremental=True)

        def run(folder, data):
            result = subprocess.run([folder / PROGRAM], input=data, capture_output=True, timeout=15)
            return result.returncode, result.stdout, result.stderr

        def publication():
            return {name: (out / name).read_bytes() for name in
                    (PROGRAM, "module.imports.h", "module.native.json", "module.c", "build.json")}

        watch.round(1, set())
        first = watch.rounds[-1]
        self.assertEqual((first.status, first.incremental), (0, True), first.errors)
        self.assertEqual(run(out, b"before"), (0, b"before", b""))
        initial = publication()
        self.entry.write_text(self.source.replace("try transform(", "try missing("))
        watch.round(2, {str(self.entry)})
        failed = watch.rounds[-1]
        self.assertEqual((failed.status, failed.incremental), (1, False), failed.errors)
        status, _, errors = ordinary("build", "-o", fresh, *options, self.entry)
        self.assertEqual(status, 1)
        self.assertEqual(failed.errors, errors)
        self.assertEqual(publication(), initial)
        self.assertEqual(run(out, b"before"), (0, b"before", b""))

        self.entry.write_text(self.source.replace("65536", "4"))
        watch.round(3, {str(self.entry)})
        fixed = watch.rounds[-1]
        self.assertEqual((fixed.status, fixed.incremental), (0, True), fixed.errors)
        status, _, errors = ordinary("build", "-o", fresh, *options, self.entry)
        self.assertEqual(status, 0, errors)
        for name in ("module.imports.h", "module.c", "module.h", "module.json"):
            self.assertEqual((out / name).read_bytes(), (fresh / name).read_bytes(), name)
        for data in (b"next", b"before"):
            self.assertEqual(run(out, data), run(fresh, data))
        self.assertEqual(run(out, b"next"), (0, b"next", b""))
        self.assertEqual(run(out, b"before")[0], 1)
