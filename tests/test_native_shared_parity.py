"""Successive hosted shared-library builds against a clean output per edit."""
import json
import os
import shutil
import sys
import unittest

from crank_lang.backends.c.native_build import digest_file
from tests.test_c_exports import CLANG, CExportTestCase


@unittest.skipUnless(sys.platform == "linux" and CLANG and shutil.which("nm"), "Linux, Clang and nm required")
class NativeSharedParityTests(CExportTestCase):
    def library_build(self, output, *options, status=0):
        return self.crank("build", self.root / "main.crk", "--target", "native",
                          "--native-artifact", "shared", "--build-facts", "-o", output,
                          *options, status=status)

    def clients(self, output, symbol, expected):
        # A fresh process prevents the dynamic loader from returning an old
        # library handle. The Python client also skips cached bytecode.
        client = self.source('#include "module.h"\n#include <stdio.h>\n'
                             f'int main(void) {{ printf("%d\\n", (int){symbol}(40)); }}\n', "client.c")
        self.run_tool(CLANG, "-std=c11", "-I", output, client, output / "module.so",
                      "-o", "client", check=True)
        binding = ("import sys; sys.path.insert(0, sys.argv[1]); import module_ctypes as library; "
                   "print(getattr(library, sys.argv[2])(40))")
        for command in ((self.root / "client",), (sys.executable, "-I", "-B", "-c", binding, output, symbol)):
            result = self.run_tool(*command)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, f"{expected}\n", ""))

    def observe(self, output, symbol, expected):
        self.assertFalse((output / "program").exists())
        manifest = json.loads((output / "module.json").read_text())
        self.assertEqual(set(manifest), {symbol})
        self.assertEqual(manifest[symbol]["symbol"], symbol)
        listed = self.run_tool("nm", "-D", "--defined-only", output / "module.so", check=True)
        symbols = {line.split()[-1] for line in listed.stdout.splitlines() if line.strip()}
        self.assertEqual(symbols & {"scalar_adjust", "scalar_offset"}, {symbol})
        self.clients(output, symbol, expected)
        facts = json.loads((output / "build.json").read_text())
        self.assertEqual(facts["native_artifact"], "shared")
        for name in ("main.crk", "worker.crk"):
            self.assertEqual(facts["inputs"][name], digest_file(self.root / name))
        for name, digest in facts["outputs"].items():
            self.assertEqual(digest, digest_file(output / name), name)
        self.assertIn("module.so", facts["outputs"])
        # Each image is verified against its own receipt. Debug paths can
        # differ between output directories, unlike the public interface.
        interface = {name: facts["outputs"][name] for name in
                     ("module.h", "module.hpp", "module_ctypes.py", "module.json", "module.layouts.json")}
        return symbols, interface, facts["inputs"]

    def compare(self, stage, symbol, expected):
        clean = self.root / stage
        self.library_build(self.out)
        self.library_build(clean)
        actual = self.observe(self.out, symbol, expected)
        self.assertEqual(actual, self.observe(clean, symbol, expected))
        return actual

    def test_import_edit_failed_staged_link_and_export_rename(self):
        original = ('import worker.{apply_delta}\n'
                    'export extern "C" fn scalar_adjust(value: i32) -> i32 { return apply_delta(value) }\n')
        entry = self.source(original)
        worker = self.source("pub fn apply_delta(value: i32) -> i32 { return value + 1 }\n", "worker.crk")
        initial = self.compare("initial", "scalar_adjust", 41)

        stamp = worker.stat()
        worker.write_text(worker.read_text().replace("+ 1", "+ 2"))
        os.utime(worker, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.compare("edited", "scalar_adjust", 42)

        # Only the foreign-input build below promises staging before link
        # success. Exercise a real unresolved reference while changing the ABI.
        entry.write_text(original.replace("scalar_adjust", "scalar_offset"))
        bad = self.source("extern int missing_host_value(void);\n"
                          "int host_value(void) { return missing_host_value(); }\n", "bad.c")
        self.run_tool(CLANG, "-fPIC", "-c", bad, "-o", "bad.o", check=True)

        def publication():
            return {path.relative_to(self.out): digest_file(path)
                    for path in self.out.rglob("*") if path.is_file()}

        before = publication()
        empty = self.root / "failed"
        for output in (self.out, empty):
            failed = self.library_build(output, "--foreign-object", self.root / "bad.o", status=1)
            self.assertIn("missing_host_value", failed)
        self.assertFalse((empty / "module.so").exists())
        self.assertFalse((empty / "build.json").exists())
        self.assertEqual(publication(), before)
        self.clients(self.out, "scalar_adjust", 42)

        self.compare("repaired", "scalar_offset", 42)
        entry.write_text(original)
        worker.write_text(worker.read_text().replace("+ 2", "+ 1"))
        self.assertEqual(self.compare("reverted", "scalar_adjust", 41), initial)
