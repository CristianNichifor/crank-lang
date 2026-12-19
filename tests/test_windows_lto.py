"""COFF LTO driver, persistent backend cache and host execution."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build as native
from crank_lang.backends.c.backend import CBackend, build
from crank_lang.backends.c.build_facts import portable_command
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]


class WindowsLinkTests(unittest.TestCase):
    def test_coff_cache_options_are_link_only_and_jobs_are_machine_local(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(native, "host_target", return_value=native.COFF), \
                patch.dict(os.environ, {"UNI_NATIVE_JOBS": "2"}):
            self.assertEqual(native.thinlto_cache_options("full", folder), [])
            self.assertEqual(native.thinlto_cache_options("none", folder), [])
            self.assertFalse(native.thinlto_cache_directory(folder).exists())
            options = native.thinlto_cache_options("thin", folder)
            self.assertEqual(options, ["-Xlinker", f"/lldltocache:{native.thinlto_cache_directory(folder)}",
                                       f"-Wl,/lldltocachepolicy:{native.THINLTO_CACHE_POLICY}",
                                       "-Wl,/opt:lldltojobs=2"])
            receipt = portable_command(["clang", *options], folder)
            self.assertNotIn(options[-1], receipt)
            self.assertNotIn(folder, " ".join(receipt))

    @unittest.skipUnless(shutil.which("clang") and shutil.which("llvm-objdump"), "requires Clang and LLVM objdump")
    def test_coff_lto_links_exports_and_reuses_cache_without_windows_sdk(self):
        clang = ["clang", "--target=x86_64-pc-windows-msvc"]
        linker = subprocess.run([*clang, "-print-prog-name=lld-link"], capture_output=True, text=True,
                                check=True, timeout=30).stdout.strip()
        tool = shutil.which(linker) or shutil.which("lld-link")
        if not tool: self.skipTest("requires lld-link")
        emitter = CBackend(checked(ROOT / "tests/fixtures/profiles/base-views.crk"), profile="freestanding")
        source, _ = emitter.generate()
        with tempfile.TemporaryDirectory() as folder, patch.object(native, "host_target", return_value=native.COFF), \
                patch.dict(os.environ, {"PATH": str(Path(tool).parent) + os.pathsep + os.environ["PATH"]}):
            root = Path(folder) / "cache, with space"
            for mode in ("full", "thin"):
                with self.subTest(mode=mode):
                    command = [*clang, "-O2", "-ffreestanding", "-flto=" + mode]
                    subprocess.run([*command, "-x", "c", "-", "-c", "-o", "module.o"],
                                   cwd=folder, input=source, text=True, timeout=60, check=True)
                    link = [*command, *native.lto_link_options(mode), *native.thinlto_cache_options(mode, root),
                            "-shared", "module.o", "-Wl,/nodefaultlib,/noentry,/noimplib,/export:probe",
                            "-o", "module.so"]
                    subprocess.run(link, cwd=folder, timeout=60, check=True)
                    table = subprocess.run(["llvm-objdump", "-p", "module.so"], cwd=folder,
                                           capture_output=True, text=True, check=True, timeout=30).stdout
                    self.assertRegex(table, r"(?m)\bprobe\s*$")
                    entries = native.thinlto_cache_entries(root)
                    self.assertEqual(bool(entries), mode == "thin")
                    subprocess.run(link, cwd=folder, timeout=60, check=True)
                    self.assertEqual(native.thinlto_cache_entries(root), entries)

    def test_explicit_lto_builds_and_runs_the_host_program(self):
        target = native.host_target()
        linker = "lld-link" if target == native.COFF else "ld.lld"
        if target == native.MACHO or not shutil.which("clang") or not shutil.which(linker):
            self.skipTest("requires a native ELF or COFF LLD toolchain")
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "programs"
            for mode in ("thin", "full"):
                with self.subTest(mode=mode):
                    build(checked(ROOT / "tests/pass/bytes-split-once.crk"), out, target="native",
                          native_artifact="exe", optimize=True, native_lto=mode)
                    subprocess.run([out / target.program_name], timeout=30, check=True)
                    objects = json.loads((out / ".native-cache/build.json").read_text())
                    self.assertIn("binary", objects["link"]["linker"])
                    self.assertIn("-flto=" + mode, objects["command"])
                    if mode == "thin": self.assertTrue(native.thinlto_cache_entries(out))
