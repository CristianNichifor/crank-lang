"""One program gives the same files, whatever folder holds its source, its output or the shell."""
from contextlib import chdir
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build
from crank_lang.backends.c.backend import CBackend, _link_reusing, _macho_staged_objects, _shared_link_options, build
from crank_lang.backends.c.native_build import MACHO
from crank_lang.frontend.modules import compile_path
from tests.test_stable_c_names import PROGRAM, write

EXE = native_build.host_target().program_name
LTO_LINKER = "lld-link" if native_build.host_target() == native_build.COFF else "ld.lld"
LIBRARY = {'lib.crk': 'import part.{twice}\nexport extern "C" fn four(n: i32) -> i32 { return twice(twice(n)) }\n',
           'part.crk': 'pub fn twice(n: i32) -> i32 { return n + n }\n'}
# The names change the order of the source paths: "a" sorts before the shipped modules, "zz" after them.
FOLDERS = ("a", "zz/second and longer")


@unittest.skipUnless(shutil.which("clang"), "Clang required")
class ReproducibleBuilds(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def build(self, source, output, shell, *, path="", **options):
        """The files of one build, started in the folder shell with one more folder on PATH."""
        shell.mkdir(parents=True, exist_ok=True)
        with chdir(shell), patch.dict(os.environ, {"PATH": os.environ["PATH"] + path}):
            _, checker, diagnostics, _ = compile_path(source)
            self.assertEqual(diagnostics, [])
            build(checker, output, **options)
        return {name: (output / name).read_bytes()
                for name in (EXE, "module.so", "module.wasm", "module.o", "libmodule.a", "module.c")
                if (output / name).exists()}

    def both(self, files, entry, **options):
        """The files of two builds that share nothing but the text of the source."""
        found = []
        for index, name in enumerate(FOLDERS):
            folder = self.root / name
            write(folder / "source", files)
            found.append(self.build(folder / "source" / entry, folder / "out", folder / "shell",
                                    path=os.pathsep + str(self.root / "unused" / str(index)), **options))
        self.assertEqual(*map(sorted, found))
        return found

    def assert_same(self, expected, files, entry, **options):
        first, second = self.both(files, entry, **options)
        self.assertEqual(sorted(first), sorted([*expected, "module.c"]))
        for name in first:
            self.assertEqual(first[name], second[name], name + " depends on a folder")
            self.assertNotIn(str(self.root).encode(), first[name])

    def macho_driver(self):
        # Cross-link without an Apple SDK or any system libraries.
        driver = ["clang", "--target=arm64-apple-macos11"]
        linker = subprocess.run([*driver, "-print-prog-name=ld64.lld"], check=True,
                                capture_output=True, text=True, timeout=30).stdout.strip()
        resolved = shutil.which(linker)
        if not resolved:
            self.skipTest("Mach-O cross-linking requires ld64.lld")
        # Clang can find its sibling linker outside PATH. Append its directory
        # for the Darwin LTO check without shadowing the Clang we just queried.
        path = os.pathsep.join((os.environ["PATH"], str(Path(resolved).parent)))
        self.enterContext(patch.dict(os.environ, PATH=path))
        return driver

    def test_macho_lto_links_freestanding_dylibs_without_an_sdk(self):
        driver = self.macho_driver()
        folder = self.root / "thin, full"
        folder.mkdir()
        dest = folder / "module.so"
        with patch.object(native_build, "host_target", return_value=MACHO):
            for mode in ("thin", "full"):
                with self.subTest(mode=mode):
                    command = [*driver, "-dynamiclib", "-nostdlib", "-Wl,-undefined,error",
                               *native_build.lto_link_options(mode),
                               *native_build.thinlto_cache_options(mode, folder),
                               "-flto=" + mode, "-x", "c", "-", "-o", dest]
                    subprocess.run(command, input="int answer(void) { return 42; }",
                                   check=True, text=True, timeout=60)
                    data = dest.read_bytes()
                    self.assertEqual(data[:4], b"\xcf\xfa\xed\xfe")  # MH_MAGIC_64
                    self.assertEqual(int.from_bytes(data[12:16], "little"), 6)  # MH_DYLIB
                    self.assertIn(b"_answer\0", data)
                    self.assertNotIn(b"libSystem", data)
                    if mode == "thin":
                        self.assertTrue(native_build.thinlto_cache_entries(folder))
                    dest.unlink()
                    failed = subprocess.run(command, input="int missing(void); int answer(void) { return missing(); }",
                                            capture_output=True, text=True, timeout=60)
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertIn("missing", failed.stderr)
                    self.assertFalse(dest.exists())

    def check_coff_symbols(self, change_time):
        # Mach-O's -oso_prefix can remove a path prefix but cannot restore a
        # Windows drive letter. Check the equivalent PE and PDB pair instead.
        results = []
        for i, folder in enumerate(FOLDERS):
            root = self.root / folder
            obj = root / ".native-cache" / "entry.o"
            obj.parent.mkdir(parents=True)
            subprocess.run(["clang", "--target=x86_64-pc-windows-msvc", "-g", "-ffile-compilation-dir=.",
                            "-mno-incremental-linker-compatible", "-x", "c", "-", "-c", "-o", "entry.o"],
                           input="int entry(void) { return 7; }", cwd=obj.parent, text=True, check=True, timeout=30)
            # Changing PATH changes the object cache key even for identical
            # object bytes. Such keys must stay out of CodeView records.
            if not change_time:
                obj = obj.rename(obj.with_name(f"machine-{i}.o"))
            stamp = 1_500_000_000 + (i * 1000 if change_time else 0)
            os.utime(obj, (stamp, stamp))
            image = root / "program.exe"
            command = ["clang", "--target=x86_64-pc-windows-msvc", *native_build.COFF.link_options(), "-g",
                       "-Wl,/nodefaultlib,/entry:entry,/subsystem:console", "-Wl,/pdbsourcepath:.",
                       str(obj), "-o", str(image)]
            _link_reusing(command, root, reusable=True)
            data, symbols = image.read_bytes(), image.with_suffix(".pdb").read_bytes()
            self.assertIn(b"program.pdb\0", data)
            self.assertIn(b"entry.o", symbols)
            self.assertIn(b"unit-0.o", symbols)
            if not change_time:
                self.assertNotIn(obj.name.encode(), symbols)
            self.assertNotIn(os.fsencode(root), symbols)
            results.append((data, symbols))
        self.assertEqual(*results)

    @unittest.skipUnless(shutil.which("lld-link"), "requires lld-link")
    def test_coff_cache_keys_do_not_change_symbols(self):
        with patch.object(native_build, "host_target", return_value=native_build.COFF):
            self.check_coff_symbols(False)

    def test_macho_debug_map_names_published_objects_even_on_the_first_link(self):
        if native_build.host_target() == native_build.COFF:
            return self.check_coff_symbols(False)
        driver = self.macho_driver()
        published = self.root / "published, library"
        staging = self.root / "temporary, build"
        cached = published / ".native-cache" / "cached.o"
        fresh = staging / ".native-cache" / "fresh.o"
        for path, code in ((cached, "int value(void) { return 7; }"),
                           (fresh, "int value(void); int main(void) { return value(); }")):
            path.parent.mkdir(parents=True)
            subprocess.run([*driver, "-g", "-c", "-x", "c", "-", "-o", path],
                           input=code, text=True, check=True, timeout=30)

        dest = published / "program"
        def link(objects):
            inputs, options = _macho_staged_objects(objects, staging, published)
            subprocess.run([*driver, "-fuse-ld=lld", "-nostdlib", *options, *inputs, "-o", dest],
                           check=True, timeout=30)
            return dest.read_bytes()

        first = link([cached, fresh])
        final = cached.parent / fresh.name
        self.assertFalse(final.exists())
        self.assertNotIn(os.fsencode(staging), first)
        for obj in (cached, final):
            self.assertIn(os.fsencode(obj) + b"\0", first)
        fresh.replace(final)
        shutil.rmtree(staging)
        self.assertEqual(link([cached, final]), first)

    @unittest.skipIf(os.name == "nt", "Mach-O debug maps require POSIX paths")
    def test_macho_staged_receipts_match_for_clean_and_cached_links(self):
        driver = self.macho_driver()
        published = self.root / "published, library"
        cached = published / ".native-cache" / "entry.o"
        cached.parent.mkdir(parents=True)
        subprocess.run([*driver, "-g", "-c", "-x", "c", "-", "-o", cached],
                       input="int main(void) { return 7; }", text=True, check=True, timeout=30)
        results = []
        with patch.object(native_build, "host_target", return_value=MACHO):
            for name in ("first stage", "another stage", "cached"):
                stage = self.root / name
                (stage / ".native-cache").mkdir(parents=True)
                obj = cached if name == "cached" else shutil.copyfile(cached, stage / ".native-cache" / cached.name)
                inputs, options = _macho_staged_objects([obj], stage, published)
                dest = stage / "program"
                command = [*driver, "-fuse-ld=lld", "-nostdlib", *options, *map(str, inputs), "-o", str(dest)]
                _link_reusing(command, stage, reusable=True, published=published)
                results.append((dest.read_bytes(), (stage / ".native-cache/link-program.json").read_bytes()))
                self.assertIn(os.fsencode(cached) + b"\0", results[-1][0])
            dest.replace(published / dest.name)
            native_build.publish_cache(stage, published)
            with patch("crank_lang.backends.c.backend.compiler_process.run") as linker:
                _link_reusing(command, stage, reusable=True, published=published)
                linker.assert_not_called()
            self.assertTrue(os.access(dest, os.X_OK))
            self.assertEqual(dest.read_bytes(), results[0][0])
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], results[2])

    def test_macho_link_ignores_object_modification_times(self):
        if native_build.host_target() == native_build.COFF:
            return self.check_coff_symbols(True)
        driver = self.macho_driver()
        published = self.root / "published, library"
        staging = self.root / "temporary, build"
        fresh = staging / ".native-cache" / "main.o"
        final = published / ".native-cache" / fresh.name
        fresh.parent.mkdir(parents=True)
        final.parent.mkdir(parents=True)
        subprocess.run([*driver, "-g", "-c", "-x", "c", "-", "-o", fresh],
                       input="int main(void) { return 7; }", text=True, check=True, timeout=30)

        with patch.dict(os.environ, {"ZERO_AR_DATE": "0"}), \
                patch("crank_lang.backends.c.native_build.host_target", return_value=MACHO):
            os.utime(fresh, (1_500_000_000, 1_500_000_000))
            inputs, options = _macho_staged_objects([fresh], staging, published)
            command = [*driver, "-fuse-ld=lld", "-nostdlib"]
            staged = staging / "program"
            _link_reusing([*command, *options, *map(str, inputs), "-o", str(staged)], staging, reusable=False)
            first = staged.read_bytes()
            self.assertIn(os.fsencode(final) + b"\0", first)

            fresh.replace(final)
            shutil.rmtree(staging)
            os.utime(final, (1_600_000_000, 1_600_000_000))
            program = published / "program"
            _link_reusing([*command, str(final), "-o", str(program)], published, reusable=True)
            self.assertEqual(program.read_bytes(), first, "link depends on the object's modification time")
            self.assertEqual(os.environ["ZERO_AR_DATE"], "0")

    @unittest.skipUnless(shutil.which("llvm-objdump"), "LLVM objdump required")
    def test_macho_install_name_survives_staging(self):
        driver = self.macho_driver()
        fixture = Path(__file__).parent / "fixtures/profiles/base-views.crk"
        _, checker, diagnostics, _ = compile_path(fixture)
        self.assertEqual(diagnostics, [])
        emitter = CBackend(checker, profile="freestanding")
        source, manifest = emitter.generate()
        published = self.root / "published, library"
        options = _shared_link_options(MACHO, emitter, manifest, require_defined=True, published_dir=published)
        command = [*driver, "-fuse-ld=lld", "-shared", "-ffreestanding", "-O2",
                   "-nostdlib", *options, "-x", "c", "-", "-o"]
        libraries = []
        for name in FOLDERS:
            folder = self.root / name
            folder.mkdir(parents=True)
            dest = folder / "module.so"
            link = subprocess.run([*command, dest], input=source, cwd=folder,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(link.returncode, 0, link.stderr)
            info = subprocess.run(["llvm-objdump", "--macho", "--dylib-id", dest],
                                  capture_output=True, text=True, check=True, timeout=30)
            self.assertEqual(info.stdout.splitlines()[-1], str(published / "module.so"))
            libraries.append(dest.read_bytes())
            self.assertNotIn(str(folder).encode(), libraries[-1])
        self.assertEqual(*libraries)
        # dyld must see distinct identities even though both names end in
        # module.so. Use data references so the host needs no SDK stubs.
        shared = []
        for symbol in ("one", "two"):
            folder = self.root / symbol
            folder.mkdir()
            options = _shared_link_options(MACHO, emitter, manifest, require_defined=True, published_dir=folder)
            shared.append(folder / "module.so")
            subprocess.run([*driver, "-fuse-ld=lld", "-shared", "-nostdlib", *options,
                            "-x", "c", "-", "-o", shared[-1]], input=f"int {symbol} = 1;",
                           text=True, check=True, timeout=30)
        client = self.root / "client"
        subprocess.run([*driver, "-fuse-ld=lld", "-nostdlib", *shared, "-x", "c", "-", "-o", client],
                       input="extern int one, two; int main(void) { return one + two; }",
                       text=True, check=True, timeout=30)
        dependencies = subprocess.run(["llvm-objdump", "--macho", "--dylibs-used", client],
                                      capture_output=True, text=True, check=True, timeout=30).stdout
        for library in shared:
            self.assertIn(str(library), dependencies)
        unresolved = subprocess.run([*command, self.root / "bad.so"],
                                    input="extern int missing(void); int f(void) { return missing(); }",
                                    capture_output=True, text=True, timeout=60)
        self.assertNotEqual(unresolved.returncode, 0)
        self.assertIn("missing", unresolved.stderr)

    def test_clean_native_rebuilds_at_the_same_published_path(self):
        # Even with absolute Mach-O debug and library names the source and
        # working folders may move. Hold the tool environment constant.
        output = self.root / "published"
        for name in FOLDERS:
            write(self.root / name / "source", PROGRAM)
        for options in ({"optimize": True}, {"trap_reports": False}):
            with self.subTest(**options):
                images = []
                for name in FOLDERS:
                    folder = self.root / name
                    images.append(self.build(folder / "source/app/main.crk", output, folder / "shell",
                                             target="native", native_artifact="both", native_lto="none", **options))
                    self.assertEqual(sorted(images[-1]), sorted([EXE, "module.so", "module.c"]))
                    self.assertNotIn(os.fsencode(folder), images[-1][EXE])
                    shutil.rmtree(output)
                self.assertEqual(*images)

    def test_one_unit(self):
        self.assert_same([EXE, "module.so"], PROGRAM, "app/main.crk", target="native", optimize=True,
                         native_lto="none", native_artifact="both")

    @unittest.skipUnless(shutil.which(LTO_LINKER), f"{LTO_LINKER} required")
    def test_thin_lto(self):
        self.assert_same([EXE, "module.so"], PROGRAM, "app/main.crk", target="native", optimize=True,
                         native_lto="thin", native_artifact="both")

    @unittest.skipUnless(shutil.which(LTO_LINKER), f"{LTO_LINKER} required")
    def test_full_lto(self):
        self.assert_same([EXE], PROGRAM, "app/main.crk", target="native", optimize=True,
                         native_lto="full", native_artifact="exe")

    def test_clang_wasm(self):
        self.assert_same(["module.wasm"], PROGRAM, "app/main.crk", target="wasm", optimize=True)

    def test_clang_wasm_with_a_memory_limit(self):
        self.assert_same(["module.wasm"], PROGRAM, "app/main.crk", target="wasm", optimize=True, memory_limit=64 << 20)

    def test_libraries(self):
        for expected, options in (("libmodule.a", {"optimize": True, "native_artifact": "static"}),
                                  ("module.o", {"profile": "freestanding"})):
            with self.subTest(expected):
                self.assert_same([expected], LIBRARY, "lib.crk", target="native", **options)
                for name in FOLDERS: shutil.rmtree(self.root / name)

    def test_units_without_reports(self):
        # Several units at -O0. A build that reports traps names the source, see below.
        self.assert_same([EXE, "module.so"], PROGRAM, "app/main.crk", target="native",
                         native_artifact="both", trap_reports=False)

    def test_debug_files_name_the_source_folder_only(self):
        # Trap reports hold the path of the source, so that people and debuggers find it.
        write(self.root / "source", PROGRAM)
        found = [self.build(self.root / "source/app/main.crk", self.root / name / "out", self.root / name / "shell",
                            target="both", native_artifact="both") for name in FOLDERS]
        self.assertEqual(sorted(found[0]), ["module.c", "module.so", "module.wasm", EXE])
        for name, data in found[0].items():
            self.assertEqual(data, found[1][name], name + " depends on the output or the working folder")
            # Generated C escapes backslashes as octal. Linked artifacts
            # contain the decoded path bytes.
            source = str(self.root / "source/app/main.crk")
            output = str(self.root / "a")
            if name == "module.c":
                source = source.replace("\\", r"\134")
                output = output.replace("\\", r"\134")
            self.assertIn(source.encode(), data)
            self.assertNotIn(output.encode(), data)

    def test_another_working_folder_reuses_every_object(self):
        write(self.root, PROGRAM)
        options = {"target": "both", "optimize": True, "native_lto": "none", "native_artifact": "exe"}
        self.build(self.root / "app/main.crk", self.root / "out", self.root / "one", **options)
        real, commands = subprocess.run, []
        def record(command, *args, **kwargs):
            commands.append(command)
            return real(command, *args, **kwargs)
        with patch("crank_lang.backends.c.native_build.run", record), patch("subprocess.run", record):
            self.build(self.root / "app/main.crk", self.root / "out", self.root / "two", **options)
        self.assertTrue(commands)
        self.assertEqual([command for command in commands if "-o" in command], [])


if __name__ == "__main__":
    unittest.main()
