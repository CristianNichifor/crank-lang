"""Hosted native builds are hardened by default, in debug and in release."""
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest

from unittest import mock

from crank_lang.backends.c import native_build
from crank_lang.backends.c.native_build import COFF, ELF, MACHO, Hardening

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = "fn main() -> i32 { return 7 }"


def readelf(*arguments):
    return subprocess.run(["readelf", "-W", *arguments], check=True, capture_output=True, text=True, timeout=30).stdout


class HardeningRecordTests(unittest.TestCase):
    def test_defaults_turn_every_mitigation_on(self):
        self.assertEqual(Hardening(), Hardening(stack_protector=True, position_independent=True,
                                                read_only_relocations=True, non_executable_stack=True,
                                                branch_protection=True))

    def test_objects_shared_with_a_library_stay_pic(self):
        self.assertIn("-fPIC", Hardening().compile_options(program_only=False, target=ELF))
        self.assertIn("-fPIE", Hardening().compile_options(program_only=True, target=ELF))
        self.assertIn("-fstack-protector-strong", Hardening().compile_options(program_only=True, target=ELF))

    def test_a_field_turned_off_is_passed_explicitly(self):
        self.assertIn("-fno-stack-protector",
                      Hardening(stack_protector=False).compile_options(program_only=True, target=ELF))
        self.assertNotIn("-fPIE", Hardening(position_independent=False).compile_options(program_only=True, target=ELF))


class NativeTargetTests(unittest.TestCase):
    """Each object format gets its own options, chosen in one place."""

    def test_the_host_decides_the_format(self):
        for system, target in (("Linux", ELF), ("FreeBSD", ELF), ("Darwin", MACHO), ("Windows", COFF)):
            with mock.patch.object(native_build.platform, "system", return_value=system):
                self.assertEqual(native_build.host_target(), target, system)

    @mock.patch.object(native_build.platform, "machine", return_value="x86_64")
    def test_compile_options_per_format(self, _):
        for target, program, library in (
                (ELF, ["-fstack-protector-strong", "-fPIE"], ["-fstack-protector-strong", "-fPIC"]),
                (MACHO, ["-fstack-protector-strong", "-fPIE"], ["-fstack-protector-strong", "-fPIC"]),
                (COFF, ["-fstack-protector-strong"], ["-fstack-protector-strong"])):
            self.assertEqual(Hardening().compile_options(program_only=True, target=target), program, target)
            self.assertEqual(Hardening().compile_options(program_only=False, target=target), library, target)

    def test_link_options_per_format(self):
        elf = ["-Wl,-z,relro,-z,now", "-Wl,-z,noexecstack"]
        self.assertEqual(Hardening().link_options(program=True, target=ELF), ["-pie", *elf])
        self.assertEqual(Hardening().link_options(program=False, target=ELF), elf)
        self.assertEqual(Hardening().link_options(program=True, target=MACHO), [])
        # lld-link sets /dynamicbase and /nxcompat itself; only turning one off is passed.
        self.assertEqual(Hardening().link_options(program=True, target=COFF), [])
        self.assertEqual(Hardening(position_independent=False, non_executable_stack=False)
                         .link_options(program=True, target=COFF), ["-Wl,/dynamicbase:no", "-Wl,/nxcompat:no"])

    def test_program_name_linker_and_math_library(self):
        self.assertEqual([t.program_name for t in (ELF, MACHO, COFF)], ["program", "program", "program.exe"])
        self.assertEqual([t.link_options() for t in (ELF, MACHO, COFF)], [[], [], ["-fuse-ld=lld", "-Wl,/timestamp:0", "-Wl,/pdbaltpath:%_PDB%"]])
        self.assertEqual([t.math_library() for t in (ELF, MACHO, COFF)], [["-lm"], ["-lm"], []])
        self.assertEqual([t.system_linker for t in (ELF, MACHO, COFF)], ["ld", "ld", "lld-link"])

    def test_allocation_profile_uses_target_program_name(self):
        from crank_lang.backends.c import backend
        from crank_lang.tooling import alloc_profile
        from crank_lang.frontend import modules
        with tempfile.TemporaryDirectory() as folder:
            for target, expected in ((ELF, "program"), (MACHO, "program"), (COFF, "program.exe")):
                with self.subTest(target=target.format), \
                        mock.patch.object(native_build, "host_target", return_value=target), \
                        mock.patch.object(modules, "compile_path", return_value=(None, None, [], {})), \
                        mock.patch.object(backend, "build"):
                    program = alloc_profile.build_native(Path(folder) / "main.crk", folder)
                    self.assertEqual(program, Path(folder) / expected)

    def test_differential_runner_uses_target_program_name(self):
        from crank_lang.backends.c import backend
        from crank_lang.backends.direct_wasm import direct_wasm
        from tools.checks import conformance, fuzz_differential as fuzz
        outcome = {"status": "exit:0", "output": b""}
        wasm_output = b'[{"status": "exit:0", "output": ""}, {"status": "exit:0", "output": ""}]'
        with tempfile.TemporaryDirectory() as folder:
            for target, expected in ((ELF, "program"), (MACHO, "program"), (COFF, "program.exe")):
                for release, build_mode in ((False, "debug"), (True, "release")):
                    with self.subTest(target=target.format, release=release), \
                            mock.patch.object(native_build, "host_target", return_value=target), \
                            mock.patch.object(conformance, "checked") as checked, \
                            mock.patch.object(fuzz, "interpret", return_value=outcome), \
                            mock.patch.object(backend, "build") as build, \
                            mock.patch.object(direct_wasm, "build"), \
                            mock.patch.object(fuzz.subprocess, "run", side_effect=[
                                subprocess.CompletedProcess([], 0, stdout=b""),
                                subprocess.CompletedProcess([], 0, stdout=wasm_output),
                            ]) as run:
                        results = fuzz.execute("fn main() {}", folder, release=release)
                        output = Path(folder).resolve() / build_mode
                        build.assert_called_once_with(checked.return_value, output, optimize=release)
                        self.assertEqual(run.call_args_list[0].args[0], [str(output / expected)])
                        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
                        self.assertIsNone(fuzz.divergence(results))

    def test_thread_options_per_format(self):
        self.assertEqual(ELF.thread_options(4), ["-DUNI_THREADS=4", "-pthread"])
        self.assertEqual(MACHO.thread_options(4), ["-DUNI_THREADS=4", "-pthread"])
        self.assertEqual(COFF.thread_options(4), ["-DUNI_THREADS=4"])

    def test_windows_lto_requires_its_own_linker(self):
        with mock.patch.object(native_build, "host_target", return_value=COFF), \
                mock.patch.object(native_build.shutil, "which", return_value=None) as which:
            with self.assertRaisesRegex(ValueError, "Windows requires lld-link"):
                native_build.lto_link_options("thin")
            which.assert_called_once_with("lld-link")
            self.assertEqual(native_build.lto_link_options("none"), [])
            which.return_value = "C:/Program Files/LLVM/bin/lld-link.exe"
            for mode in ("thin", "full"):
                self.assertEqual(native_build.lto_link_options(mode), COFF.link_options())


@unittest.skipUnless(shutil.which("clang"), "Clang required")
class WindowsDriverTests(unittest.TestCase):
    """Clang for x86_64-pc-windows-msvc takes the COFF options; -### runs no tool, so no Windows SDK is needed."""
    TRIPLE = "--target=x86_64-pc-windows-msvc"

    def driver(self, *arguments):
        with tempfile.TemporaryDirectory() as folder:
            # The driver only checks that its inputs exist.
            (Path(folder) / "main.c").touch()
            (Path(folder) / "main.o").touch()
            return subprocess.run(["clang", self.TRIPLE, "-###", *arguments], capture_output=True, text=True,
                                  timeout=60, cwd=folder)

    def test_compile_options_are_accepted(self):
        for program_only in (True, False):
            result = self.driver(*Hardening().compile_options(program_only=program_only, target=COFF),
                                 native_build.DEBUG_FOLDER, "-c", "-x", "c", "main.c", "-o", "main.o")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("unsupported option", result.stderr)

    def test_the_elf_options_are_what_it_rejects(self):
        result = self.driver("-fPIC", "-c", "-x", "c", "main.c")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsupported option '-fPIC'", result.stderr)

    def test_a_program_links_with_lld_link(self):
        result = self.driver(*COFF.link_options(), *Hardening().link_options(program=True, target=COFF),
                             *COFF.math_library(), "main.o", "-o", COFF.program_name)
        self.assertEqual(result.returncode, 0, result.stderr)
        [link] = [line for line in result.stderr.splitlines() if "lld-link" in line]
        self.assertIn('"-out:program.exe"', link)

    def test_a_threaded_program_links_with_lld_link(self):
        result = self.driver("-Werror", *COFF.thread_options(4), *COFF.link_options(),
                             "main.o", "-o", COFF.program_name)
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(shutil.which("clang"), "Clang required")
class NativeProgramTests(unittest.TestCase):
    """Exercise the actual host's compiler, linker and executable loader in platform CI."""

    def test_build_and_run_program(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "main.crk"
            source.write_text(PROGRAM)
            # Native builds and crank run both need the executable on Windows,
            # where the fork-based native test runner is still unavailable.
            program_name = "program.exe" if sys.platform == "win32" else "program"
            for options, name in (([], "debug"), (["--release"], "release")):
                with self.subTest(mode=name):
                    output = Path(folder) / name
                    result = subprocess.run([sys.executable, ROOT / "crank", "build", source, "-o", output,
                                             "--target", "native", "--native-artifact", "exe", *options],
                                            capture_output=True, text=True, timeout=120)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(program_name, {Path(line).name for line in result.stdout.splitlines()})
                    self.assertTrue((output / program_name).is_file())
                    self.assertEqual(subprocess.run([output / program_name], timeout=10).returncode, 7)
            result = subprocess.run([sys.executable, ROOT / "crank", "run", source, "--backend", "native"],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)

    def test_build_and_run_threaded_program(self):
        source = ROOT / "tests/pass/task-parallel.crk"
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            result = subprocess.run([sys.executable, ROOT / "crank", "build", source, "-o", output,
                                     "--target", "native", "--native-artifact", "exe", "--threads", "4"],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("uni_task_group(u_task_group", (output / "module.c").read_text())
            program_name = "program.exe" if sys.platform == "win32" else "program"
            result = subprocess.run([output / program_name], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["fan 4359862068", "failing -1", "many 80630561998"])

    def test_allocation_profile_runs_native_program(self):
        from crank_lang.tooling import alloc_profile
        source = ROOT / "tests/fixtures/alloc-profile.crk"
        with tempfile.TemporaryDirectory() as folder:
            report = alloc_profile.profile_native(source, folder)
            self.assertTrue((Path(folder) / native_build.host_target().program_name).is_file())
            self.assertEqual(report["totals"], {"allocations": 3, "bytes_allocated": 58, "frees": 3,
                                                "reallocs": None, "peak_live_bytes": 58,
                                                "live_allocations_at_exit": 0})

    def test_program_streams_preserve_bytes(self):
        source = ROOT / "tests/fixtures/host-streams.crk"
        # CRLF and Ctrl-Z exercise Windows CRT text-mode transformations.
        payload = b"\r\n\x1a\n" + bytes(range(256))
        with tempfile.TemporaryDirectory() as folder:
            for options, name in (([], "debug"), (["--release"], "release")):
                with self.subTest(mode=name):
                    output = Path(folder) / name
                    built = subprocess.run([sys.executable, ROOT / "crank", "build", source, "-o", output,
                                            "--target", "native", "--native-artifact", "exe", *options],
                                           capture_output=True, timeout=120)
                    self.assertEqual(built.returncode, 0, built.stderr.decode(errors="replace"))
                    program = output / native_build.host_target().program_name
                    result = subprocess.run([program], input=payload, capture_output=True, timeout=10)
                    self.assertEqual((result.returncode, result.stdout, result.stderr),
                                     (0, payload + b"out\n", b"err\n"))


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("clang") and shutil.which("readelf"),
                     "Linux, Clang and readelf required")
class HardenedBinaryTests(unittest.TestCase):
    def build(self, *options):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "main.crk"
        source.write_text(PROGRAM)
        output = Path(folder.name) / "out"
        subprocess.run([sys.executable, str(ROOT / "crank"), "build", "--target", "native", *options, str(source),
                        "-o", str(output)], check=True, capture_output=True, text=True, timeout=120)
        return output

    def assert_hardened(self, binary):
        segments = readelf("-l", str(binary))
        self.assertIn("GNU_RELRO", segments)
        [stack] = [line for line in segments.splitlines() if "GNU_STACK" in line]
        self.assertEqual(stack.split()[-2], "RW", stack)
        self.assertRegex(readelf("-d", str(binary)), r"BIND_NOW|FLAGS_1.*NOW")

    def assert_program(self, output):
        program = output / "program"
        self.assert_hardened(program)
        self.assertIn("DYN (Position-Independent Executable file)", readelf("-h", str(program)))
        self.assertRegex(readelf("-d", str(program)), r"FLAGS_1.*PIE")
        self.assertEqual(subprocess.run([str(program)], timeout=10).returncode, 7)

    def test_debug_program_and_library(self):
        output = self.build()
        self.assert_program(output)
        # The runtime of a debug build keeps frames with buffers; a release build may drop them all.
        self.assertIn("__stack_chk_fail", readelf("--dyn-syms", str(output / "program")))
        self.assert_hardened(output / "module.so")

    def test_release_program(self):
        self.assert_program(self.build("--release", "--native-artifact", "exe"))

    @unittest.skipUnless(platform.machine().lower() in {"aarch64", "arm64"}, "aarch64 only")
    def test_aarch64_program_is_marked_for_branch_protection(self):
        output = self.build()
        objects = sorted(output.rglob("*.o"))
        self.assertTrue(objects, "the build kept no objects to inspect")
        for item in objects:
            notes = readelf("-n", str(item))
            self.assertIn("BTI", notes, item.name)
            self.assertIn("PAC", notes, item.name)
        # The linker marks the program only when every input is marked, and the
        # C library's start files on some systems (Ubuntu 24.04 arm64) are not.
        start_files = [subprocess.run(["clang", f"-print-file-name={name}"], check=True, capture_output=True,
                                      text=True, timeout=30).stdout.strip() for name in ("Scrt1.o", "crti.o", "crtn.o")]
        if all(Path(item).is_file() and "BTI" in readelf("-n", item) for item in start_files):
            notes = readelf("-n", str(output / "program"))
            self.assertIn("BTI", notes)
            self.assertIn("PAC", notes)


if __name__ == "__main__":
    unittest.main()
