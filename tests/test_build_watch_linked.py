"""Incremental Crank modules with ordinary native header checks and link inputs."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from crank_lang.backends.c.native_build import digest_file
from crank_lang.tooling.watch_linked import accepts_linked, linked_imports
from tests.test_build_watch import PROGRAM, Script, ordinary, printed


class LinkedPolicyTests(unittest.TestCase):
    def test_only_link_providers_enable_imports(self):
        for option in ("foreign_object", "foreign_bitcode", "link_library", "foreign_header"):
            with self.subTest(option=option):
                args = SimpleNamespace(native_artifact="exe", foreign_object=[], foreign_bitcode=[],
                                       link_library=[], foreign_header=[])
                store = SimpleNamespace(permissions=None, c_inputs=(), _has_imports=False)
                self.assertFalse(linked_imports(args))
                getattr(args, option).append("input")
                self.assertEqual(linked_imports(args), option != "foreign_header")
                self.assertTrue(accepts_linked(args, store))
                args.native_artifact = "shared"
                self.assertEqual(linked_imports(args), option != "foreign_header")
                store.permissions = object()
                self.assertFalse(accepts_linked(args, store))
                getattr(args, option).clear()
                self.assertTrue(accepts_linked(args, store))


@unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "hosted Linux with Clang")
class LinkedWatchTests(unittest.TestCase):
    def test_header_failure_dependency_edit_and_foreign_declaration_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            entry, worker, out = root / "main.crk", root / "worker.crk", root / "out"
            header, inner, obj = root / "work.h", root / "inner.h", root / "work.o"
            header.write_text('#include "inner.h"\n')
            prototype = "int c_work(int);\n"
            inner.write_text(prototype)
            subprocess.run(["clang", "-fPIC", "-x", "c", "-c", "-", "-o", obj],
                           input="int c_work(int n) { return n + 4; }\n", text=True, check=True, timeout=30)
            declaration = 'extern "C" fn c_work(n: i32) -> i32;\n'
            original = 'import worker.{bias}\n' + declaration + 'fn main() { unsafe { print(c_work(bias(3))) } }\n'
            body = "pub fn bias(n: i32) -> i32 { return n + 1 }\n"
            entry.write_text(original)
            worker.write_text(body)
            options = ("--foreign-object", obj, "--foreign-header", header, "--build-facts")
            watch = Script(entry, out, [], *options, incremental=True)

            def build(number, *changed, expected, incremental=True, status=0):
                watch.round(number, set(map(str, changed)))
                report = watch.rounds[-1]
                self.assertEqual((report.status, report.incremental), (status, incremental), report.errors)
                self.assertEqual(printed(out), [str(expected)])
                if status:
                    self.assertIn("E213", report.errors)
                    return
                facts = json.loads((out / "build.json").read_text())
                self.assertEqual(facts["inputs"]["worker.crk"], digest_file(worker))
                self.assertEqual(facts["outputs"][PROGRAM], digest_file(out / PROGRAM))
                record, = json.loads((out / "module.native.json").read_text())["foreign_objects"]
                self.assertEqual(record["sha256"], digest_file(obj))

            build(1, expected=8)
            store = watch.store
            self.assertTrue(store.scalar_imports)
            before = {name: digest_file(out / name) for name in
                      (PROGRAM, "module.imports.h", "module.native.json", "module.c", "build.json")}
            inner.write_text("long long c_work(int);\n")
            self.assertIn(str(inner), watch.files.changed())
            build(2, inner, expected=8, status=1)
            self.assertIs(watch.store, store)
            self.assertFalse(store.rechecked)
            self.assertEqual(before, {name: digest_file(out / name) for name in before})
            inner.write_text(prototype)
            build(3, inner, expected=8)
            self.assertIs(watch.store, store)
            self.assertFalse(store.rechecked)
            worker.write_text(body.replace("+ 1", "+ 2"))
            build(4, worker, expected=9)
            self.assertIs(watch.store, store)
            self.assertIn(str(worker), store.rechecked)

            # A scalar declaration can move across module boundaries
            # without forgetting the checked store or its link inputs.
            entry.write_text("import worker.{bias}\nfn main() { print(bias(3)) }\n")
            worker.write_text(declaration + "pub fn bias(n: i32) -> i32 { unsafe { return c_work(n) } }\n")
            build(5, entry, worker, expected=7)
            self.assertIs(watch.store, store)
            entry.write_text(original)
            worker.write_text(body)
            build(6, entry, worker, expected=8)
            self.assertIs(watch.store, store)
            fresh = root / "fresh"
            status, _, errors = ordinary("build", "--target", "native", "--native-artifact", "exe",
                                         "-o", fresh, *options, entry)
            self.assertEqual(status, 0, errors)
            self.assertEqual(printed(out), printed(fresh))
            for name in ("module.imports.h", "module.c", "module.h", "module.json"):
                self.assertEqual((out / name).read_bytes(), (fresh / name).read_bytes(), name)
