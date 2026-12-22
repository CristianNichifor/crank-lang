"""COFF shared links expose the Crank ABI, including non-manifest helpers."""
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend, _link_reusing, _shared_link_options, build
from crank_lang.backends.c.native_build import COFF, ELF, MACHO, publish_cache, thinlto_cache_options
from tools.checks.conformance import checked

FIXTURE = Path(__file__).parent / "fixtures/profiles/base-views.crk"


class SharedExports(unittest.TestCase):
    def test_shared_library_options_follow_the_object_format(self):
        for required in False, True:
            self.assertEqual(_shared_link_options(ELF, None, {}, require_defined=required, published_dir=FIXTURE.parent),
                             ["-Wl,--no-undefined"] if required else [])
            self.assertEqual(_shared_link_options(MACHO, None, {}, require_defined=required, published_dir=FIXTURE.parent),
                             ["-install_name", str(FIXTURE.parent / "module.so")]
                             + (["-Wl,-undefined,error"] if required else []))

    def test_hosted_export_helpers_match_the_build(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "digits.crk"
            source.write_text('''error Parse { Invalid }
export extern "C" fn digit(n: i32) -> Parse!i32 {
    if n < 0 { fail Parse.Invalid }
    return n
}
test "digit" { assert_equal(try digit(2), 2) }
''')
            emitter = CBackend(checked(source))
            emitter.trap_hook = True
            emitter.memory_limit = 65536
            _, manifest = emitter.generate()
            options = _shared_link_options(COFF, emitter, manifest, require_defined=True, published_dir=Path(folder))
            self.assertCountEqual(options, ["-Wl,/noimplib", "-Wl,/export:digit",
                "-Wl,/export:digits_Parse_message", "-Wl,/export:digits_on_trap",
                "-Wl,/export:uni___test_0", "-Wl,/export:crank_watch_stack", "-Wl,/export:crank_run_guarded",
                "-Wl,/export:crank_live_allocations", "-Wl,/export:crank_live_bytes"])

    @unittest.skipUnless(shutil.which("clang") and shutil.which("llvm-objdump"), "requires Clang and LLVM objdump")
    def test_coff_export_table_without_windows_sdk(self):
        # The freestanding fixture uses no Windows headers, import libraries or CRT.
        linker = subprocess.run(["clang", "--target=x86_64-pc-windows-msvc", "-print-prog-name=lld-link"],
                                capture_output=True, text=True, check=True, timeout=30).stdout.strip()
        if not (shutil.which(linker) or shutil.which("lld-link")):
            self.skipTest("cross-linking requires lld-link")
        emitter = CBackend(checked(FIXTURE), profile="freestanding")
        source, manifest = emitter.generate()
        options = _shared_link_options(COFF, emitter, manifest, require_defined=False, published_dir=FIXTURE.parent)
        with tempfile.TemporaryDirectory() as folder:
            run = subprocess.run(["clang", "--target=x86_64-pc-windows-msvc", *COFF.link_options(),
                                  "-shared", "-ffreestanding", "-O2", "-Wl,/nodefaultlib,/noentry",
                                  *options, "-x", "c", "-", "-o", "module.so"],
                                 input=source, cwd=folder, capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stderr)
            table = subprocess.run(["llvm-objdump", "-p", "module.so"], cwd=folder,
                                   capture_output=True, text=True, check=True, timeout=30).stdout
            self.assertEqual([line.split()[-1] for line in table.split("Export Table:")[-1].splitlines()
                              if line.strip() and line.split()[0].isdigit() and "0x" in line],
                             ["probe", "uni___test_0"])
            self.assertFalse((Path(folder) / "module.lib").exists())

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_pe_relinks_use_a_fixed_timestamp_and_keep_debug_information(self):
        # Reuse the same object and paths so the only variable is link time.
        # Inspect the timestamp directly: back-to-back links may share a second.
        clang = ["clang", "--target=x86_64-pc-windows-msvc"]
        linker = subprocess.run([*clang, "-print-prog-name=lld-link"], capture_output=True, text=True,
                                check=True, timeout=30).stdout.strip()
        if not (shutil.which(linker) or shutil.which("lld-link")):
            self.skipTest("cross-linking requires lld-link")
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([*clang, "-g", "-x", "c", "-", "-c", "-o", "entry.o"], cwd=folder,
                           input="int entry(void) { return 73; }", text=True, timeout=60, check=True)
            for name, options in (("program.exe", ["-Wl,/subsystem:console,/entry:entry"]),
                                  ("module.so", ["-shared", "-Wl,/noentry,/noimplib,/export:entry"])):
                with self.subTest(name=name):
                    image = Path(folder) / name
                    def link():
                        subprocess.run([*clang, *COFF.link_options(), "-g", "-Wl,/nodefaultlib",
                                        *options, "entry.o", "-o", name], cwd=folder, timeout=60, check=True)
                        data = image.read_bytes()
                        pe, = struct.unpack_from("<I", data, 0x3c)
                        self.assertEqual(data[pe:pe + 4], b"PE\0\0")
                        self.assertEqual(struct.unpack_from("<I", data, pe + 8)[0], 0)
                        symbols = image.with_suffix(".pdb")
                        self.assertTrue(symbols.is_file())
                        # CodeView carries RSDS, a GUID, age and the PDB name.
                        # A staging path would be invalid after publication.
                        start = data.index(b"RSDS") + 24
                        self.assertEqual(data[start:].split(b"\0", 1)[0], symbols.name.encode())
                        return data
                    first = link()
                    image.unlink()
                    self.assertEqual(link(), first)

                    command = [*clang, *COFF.link_options(), "-g", "-Wl,/nodefaultlib",
                               *options, Path(folder) / "entry.o", "-o", image]
                    with patch("crank_lang.backends.c.native_build.host_target", return_value=COFF):
                        def reuse():
                            _link_reusing(list(map(str, command)), folder, reusable=True)
                        reuse()
                        symbols = image.with_suffix(".pdb")
                        expected = symbols.read_bytes()
                        with patch("crank_lang.backends.c.compiler_process.run") as compiler_run:
                            reuse()
                            compiler_run.assert_not_called()
                        symbols.unlink()
                        reuse()
                        self.assertEqual(symbols.read_bytes(), expected)
                        symbols.write_bytes(b"replaced")
                        reuse()
                        self.assertEqual(symbols.read_bytes(), expected)

    @unittest.skipUnless(shutil.which("clang") and shutil.which("lld-link"), "requires Clang and lld-link")
    def test_staged_windows_links_reuse_only_matching_images_and_symbols(self):
        clang = ["clang", "--target=x86_64-pc-windows-msvc"]
        with tempfile.TemporaryDirectory() as folder, patch(
                "crank_lang.backends.c.native_build.host_target", return_value=COFF):
            published = Path(folder).resolve() / "published, build"
            published.mkdir()
            first, second = published / "stage1", published / "stage2"
            obj = first / ".native-cache" / "entry.o"
            obj.parent.mkdir(parents=True)
            second.mkdir()
            subprocess.run([*clang, "-g", "-x", "c", "-", "-c", "-o", obj],
                           input="int entry(void) { return 73; }", text=True, timeout=60, check=True)

            def link(stage, source):
                command = [*clang, *COFF.link_options(), "-g", "-Wl,/nodefaultlib,/entry:entry,/subsystem:console",
                           *thinlto_cache_options("thin", stage), str(source), "-o", str(stage / "program.exe")]
                _link_reusing(command, stage, reusable=True, published=published)

            link(first, obj)
            publish_cache(first, published)
            obj = published / ".native-cache" / obj.name
            names = ("program.exe", "program.pdb")
            for name in names:
                (first / name).replace(published / name)
            expected = {name: (published / name).read_bytes() for name in names}
            with patch("crank_lang.backends.c.compiler_process.run") as compiler:
                link(second, obj)
                compiler.assert_not_called()
            for name in names:
                self.assertEqual((second / name).read_bytes(), expected[name])
                (second / name).unlink()

            for name in names:
                with self.subTest(damaged=name):
                    (published / name).write_bytes(b"replaced")
                    with patch("crank_lang.backends.c.compiler_process.run", wraps=subprocess.run) as compiler:
                        link(second, obj)
                        compiler.assert_called_once()
                    self.assertEqual((published / name).read_bytes(), b"replaced")
                    self.assertTrue((second / "program.exe").read_bytes().startswith(b"MZ"))
                    self.assertTrue((second / "program.pdb").read_bytes().startswith(b"Microsoft C/C++"))
                    (published / name).write_bytes(expected[name])

            # A different object key must miss even when the image and PDB match.
            changed = obj.with_name("changed.o")
            shutil.copyfile(obj, changed)
            with patch("crank_lang.backends.c.compiler_process.run", wraps=subprocess.run) as compiler:
                link(second, changed)
                compiler.assert_called_once()

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_load_shared_library_and_call_export(self):
        # A separate process releases the library before Windows removes the folder.
        with tempfile.TemporaryDirectory() as folder:
            build(checked(FIXTURE), folder, target="native", native_artifact="shared")
            result = subprocess.run([sys.executable, "-c", """
import ctypes, sys
module = ctypes.CDLL(sys.argv[1])
module.probe.restype = ctypes.c_size_t
print(module.probe())
""", str(Path(folder).resolve() / "module.so")], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "2")
