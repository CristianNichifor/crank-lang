"""Native command and runtime text checks without invoking the toolchain."""
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend, native_build, runtime_files


class NativeCliCostTests(unittest.TestCase):
    def test_scoped_math_library_is_linux_elf_only(self):
        for system in ("Linux", "FreeBSD", "Darwin", "Windows"):
            with patch.object(native_build.platform, "system", return_value=system):
                for target in (native_build.ELF, native_build.MACHO, native_build.COFF):
                    expected = [] if target == native_build.COFF else ["-lm"]
                    self.assertEqual(target.math_library(), expected)
                    if system == "Linux" and target == native_build.ELF:
                        expected = ["-Wl,--push-state,--as-needed", "-lm", "-Wl,--pop-state"]
                    self.assertEqual(target.math_library(standalone=True), expected)

    def test_only_standalone_release_link_can_omit_unused_math(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            emitter = SimpleNamespace(
                _native_simd=True, _explicit_native_simd=False, _native_vectors_emitted=False,
                native_lines=None, watch_stack=False, file_threads=0, provider_enabled=False,
                foreign_functions={}, native_objects=SimpleNamespace(command=["clang"]))
            for release, foreign, provider, mode in ((False, False, False, "none"),
                                                     (True, True, False, "none"),
                                                     (True, False, True, "none"),
                                                     (True, False, False, "none"),
                                                     (True, False, False, "thin")):
                emitter.foreign_functions = {"external": object()} if foreign else {}
                emitter.provider_enabled = provider
                with (self.subTest(release=release, foreign=foreign, provider=provider, mode=mode),
                      patch.object(native_build.platform, "system", return_value="Linux"),
                      patch.object(native_build, "build_objects", return_value=[out / "unit.o"]),
                      patch.object(native_build, "lto_link_options", return_value=[]),
                      patch.object(native_build, "thinlto_cache_options", return_value=[]),
                      patch.object(native_build, "run_links") as link):
                    backend._build_native(emitter, "", {"__run": {}}, "clang", out, "native",
                                          release, ["clang", "-O2", str(out / "module.c")], "both",
                                          None, mode, (), (), None, (), None)
                    shared, program = link.call_args.args[0]
                    self.assertNotIn("-Wl,--push-state,--as-needed", shared)
                    self.assertIn("-lm", shared)
                    self.assertEqual(program.count("-lm"), 1)
                    self.assertLess(program.index(str(out / "unit.o")), program.index("-lm"))
                    flags = ["-lm"]
                    if release and not (foreign or provider):
                        flags = ["-Wl,--push-state,--as-needed", "-lm", "-Wl,--pop-state"]
                    self.assertEqual(program[-2-len(flags):-2], flags)
                    self.assertEqual(emitter.build_facts["link"]["program"][-2-len(flags):-2], flags)

    def test_decimal_pairs_and_bounded_native_work(self):
        header = runtime_files.read("c_runtime.h")
        body = header.split("static __attribute__((noinline, unused)) void uni_integer(", 1)[1].split("\n}", 1)[0]
        table = body.split("static const char pairs[] =", 1)[1].split(";", 1)[0]
        pairs = "".join(re.findall(r'"([0-9]+)"', table))
        self.assertEqual(pairs, "".join(f"{i:02}" for i in range(100)))
        self.assertIn("while (magnitude >= 100)", body)
        self.assertIn("magnitude /= 100;", body)
        self.assertNotIn("magnitude /= 10;", body)
        self.assertEqual(body.count("fwrite("), 1)
        self.assertIn("char text[20]", body)
        self.assertIn("uni_host_integer(x, is_unsigned)", header)
