"""Explicit LTO preserves module caching, ABI and transactional builds."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.backends.c import native_build
from tests import test_native_incremental as support


LINKER = {"win32": "lld-link", "darwin": "ld64.lld"}.get(sys.platform, "ld.lld")


@unittest.skipUnless(shutil.which("clang") and shutil.which(LINKER), "Clang and LLD required")
class NativeLTOTests(unittest.TestCase):
    setUp = support.NativeIncrementalTests.setUp
    checker = support.NativeIncrementalTests.checker
    compile = support.NativeIncrementalTests.compile
    units = support.NativeIncrementalTests.units
    execute = support.NativeIncrementalTests.execute

    def test_modes_reuse_objects_and_preserve_multimodule_shared_abi(self):
        self.main.write_text('import dep.{twice}\nexport extern "C" fn probe()->i32{return twice(11)} fn main()->i32{return probe()}')
        self.compile(optimize=True)
        for mode in ("thin", "full"):
            with self.subTest(mode=mode):
                self.assertEqual(len(self.compile(optimize=True, native_lto=mode)), self.split_units)
                self.assertIn("-flto=" + mode, self.report["command"])
                self.assertIn("binary", self.report["link"]["linker"])
                self.execute(22)
                subprocess.run([sys.executable, "-c", "from crank_lang.backends.c.backend import native_call; import sys; assert native_call(sys.argv[1],'probe',[])==22",
                                str(self.output)], check=True, timeout=10)
                self.assertEqual(self.compile(optimize=True, native_lto=mode), [])
        self.assertEqual(self.compile(optimize=True, native_lto="thin"), [])
        self.dep.write_text('export fn twice(n:i64)->i32{return (n*2) as i32}')
        self.main.write_text('import dep.{twice}\nfn main()->i32{return twice(11 as i64)}')
        self.assertEqual(len(self.compile(optimize=True, native_lto="thin")), self.split_units)
        self.execute(22)

    def test_lto_flags_do_not_reach_wasm_and_debug_flags_remain(self):
        with patch("crank_lang.backends.c.compiler_process.run", wraps=subprocess.run) as link:
            self.compile(target="both", native_lto="thin")
        commands = [call.args[0] for call in link.call_args_list]
        wasm = next(command for command in commands if "--target=wasm32" in command)
        self.assertFalse(any(arg.startswith(("-flto", "-fuse-ld")) for arg in wasm))
        self.assertIn("-O0", self.report["command"])
        self.assertIn("-g", self.report["command"])
        self.execute(22)

    def test_a_long_function_compiles_in_release(self):
        # With -g Clang needs minutes for a function of this form.
        self.main.write_text('import dep.{twice}\nfn main()->i32{\n    mut total: i32 = 0\n'
                             + ''.join(f'    let part_{i}: i32 = twice({i})\n    total += part_{i} % 97\n' for i in range(100))
                             + '    return total % 100\n}\n')
        self.compile(optimize=True, native_lto="thin")
        self.assertIn("-gline-tables-only", self.report["command"])
        self.assertNotIn("-g", self.report["command"])
        self.execute(sum(2 * i % 97 for i in range(100)) % 100)

    def test_linker_content_identity_invalidates_lto_objects(self):
        self.compile(optimize=True, native_lto="thin")
        linker = Path(self.report["link"]["linker"]["path"])
        digest_file = native_build.digest_file
        def changed_linker(path):
            return "changed-linker-content" if Path(path).resolve() == linker.resolve() else digest_file(path)
        with patch("crank_lang.backends.c.native_build.digest_file", side_effect=changed_linker):
            self.assertEqual(len(self.compile(optimize=True, native_lto="thin")), self.split_units)
            self.assertEqual(self.compile(optimize=True, native_lto="thin"), [])
        self.execute(22)

    def test_failed_lto_link_preserves_verified_directory_and_existing_cache(self):
        self.compile()
        build(self.checker(), self.output, target="wasm", wasm_memory_pages=3)
        snapshot = lambda: {str(p.relative_to(self.output)): p.read_bytes() if p.is_file() else None
                            for p in self.output.rglob("*")}
        before = snapshot()
        real_run = subprocess.run
        def fail_link(command, **kwargs):
            if "-shared" in command:
                raise subprocess.CalledProcessError(1, command, stderr="injected LTO link failure")
            return real_run(command, **kwargs)
        with patch("crank_lang.backends.c.compiler_process.run", side_effect=fail_link):
            with self.assertRaises(subprocess.CalledProcessError):
                build(self.checker(), self.output, target="both", native_lto="thin")
        self.assertEqual(snapshot(), before)
        self.assertEqual(len(self.compile(target="both", native_lto="thin")), self.split_units)
        self.assertEqual(self.compile(native_lto="thin"), [])

    def test_thin_link_reuses_cached_backends_of_unchanged_modules(self):
        self.main.write_text('import dep.{twice}\nfn main()->i32 {return twice(11)}')
        self.dep.write_text('export fn twice(n:i32)->i32 {return n * 2}\nexport fn other(n:i32)->i32 {return n + 1}')
        self.compile(optimize=True, native_lto="thin")
        first = native_build.thinlto_cache_entries(self.output)
        self.assertTrue(first)
        self.execute(22)
        self.compile(optimize=True, native_lto="thin")
        self.assertEqual(native_build.thinlto_cache_entries(self.output), first)
        # Editing a function nothing imports rebuilds its module's backend
        # only; the runtime, entry and importing modules keep their entries.
        self.dep.write_text('export fn twice(n:i32)->i32 {return n * 2}\nexport fn other(n:i32)->i32 {return n + 2}')
        self.compile(optimize=True, native_lto="thin")
        added = native_build.thinlto_cache_entries(self.output) - first
        self.assertTrue(added)
        self.assertLess(len(added), len(first))
        self.execute(22)

    def test_profile_counts_backend_jobs_not_reused(self):
        from crank_lang.support.compiler_profile import CompilerProfiler
        with CompilerProfiler() as profile:
            self.compile(optimize=True, native_lto="thin")
        self.assertGreater(profile.counters["native_thinlto_backends_compiled"], 0)
        with CompilerProfiler() as profile:
            self.compile(optimize=True, native_lto="thin")
        self.assertEqual(profile.counters["native_thinlto_backends_compiled"], 0)
        with CompilerProfiler() as profile:
            self.compile(optimize=True)
        self.assertNotIn("native_thinlto_backends_compiled", profile.counters)

    def test_staged_thin_link_publishes_cache_entries_only_on_success(self):
        self.compile(optimize=True, native_lto="thin")
        before = native_build.thinlto_cache_entries(self.output)
        build(self.checker(), self.output, target="wasm", wasm_memory_pages=3)
        self.dep.write_text('export fn twice(n:i32)->i32 {return n * 3}')
        real_run = subprocess.run
        def fail_link(command, **kwargs):
            if "-shared" in command:
                raise subprocess.CalledProcessError(1, command, stderr="injected LTO link failure")
            return real_run(command, **kwargs)
        with patch("crank_lang.backends.c.compiler_process.run", side_effect=fail_link):
            with self.assertRaises(subprocess.CalledProcessError):
                build(self.checker(), self.output, target="both", optimize=True, native_lto="thin")
        self.assertEqual(native_build.thinlto_cache_entries(self.output), before)
        self.compile(target="both", optimize=True, native_lto="thin")
        self.assertLess(before, native_build.thinlto_cache_entries(self.output))
        self.execute(33)

    def test_single_call_shared_functions_are_marked_for_inlining(self):
        self.dep.write_text('export fn once(n:i32)->i32 {return n * 2}\n'
                            'export fn twice(n:i32)->i32 {return n + 1}')
        self.main.write_text('import dep.{once,twice}\n'
                             'fn main()->i32 {return once(twice(10)) - twice(0) + 1}')
        emitter = CBackend(self.checker())
        emitter.generate()
        marked = [line for body in emitter.native_modules.values()
                  for line in body.splitlines() if "UNI_SINGLE_CALL" in line]
        once = emitter.function_symbols[next(name for name in emitter.ir.functions if name.endswith("once"))]
        twice = emitter.function_symbols[next(name for name in emitter.ir.functions if name.endswith("twice"))]
        self.assertTrue(any(once + "(" in line for line in marked))
        self.assertFalse(any(twice + "(" in line for line in marked))
        self.compile(optimize=True, native_lto="thin")
        self.execute(22)
        self.compile()
        self.execute(22)

    def test_a_context_function_called_once_is_copied_into_its_caller_unit(self):
        # io.read_all calls core.host capability functions, which every unit
        # has inline; its caller must inline it before optimizing, as it did
        # the builtin io.read_all replaced, not only at link time.
        self.main.write_text('import "core:io"\n'
                             'error Error { include io.Error }\n'
                             'fn size() -> Error!i32 using IO {\n'
                             '    mut heap = system_allocator()\n'
                             '    let input = try io.read_all(mut heap)\n'
                             '    return input.len as i32\n}\n'
                             'fn main(host: Host) -> Error!i32 {\n'
                             '    mut n: i32 = 0\n'
                             '    with IO = stdio(host) { n = size() catch 0 }\n'
                             '    return n\n}\n')
        emitter = CBackend(self.checker())
        emitter.generate()
        read_all = emitter.function_symbols[next(name for name in emitter.ir.functions if name.endswith("read_all"))]
        [unit] = [body for body in emitter.native_modules.values() if read_all + "(u_v" in body]
        [definition] = [line for line in unit.splitlines() if read_all + "(" in line and not line.endswith(";")
                        and "=" not in line]
        self.assertTrue(definition.startswith("UNI_SINGLE_CALL static inline "), definition)
        self.compile(optimize=True, native_lto="thin")
        self.execute(0)

    def test_calls_from_unreachable_library_exports_do_not_count(self):
        self.dep.write_text('export fn helper(n:i32)->i32 {return n * 2}\n'
                            'export fn unused(n:i32)->i32 {return helper(n) + 1}')
        self.main.write_text('import dep.{helper}\nfn main()->i32 {return helper(11)}')
        emitter = CBackend(self.checker())
        emitter.generate()
        helper = next(name for name in emitter.ir.functions if name.endswith("helper"))
        self.assertIn(helper, emitter.single_call_functions())
        self.compile(optimize=True, native_lto="thin")
        self.execute(22)

    def test_calls_from_drop_bodies_count(self):
        self.dep.write_text('import "base:cleanup"\n'
                            'export fn helper(n:i32)->i32 {return n * 2}\n'
                            'pub type N { n: i32 }\n'
                            'impl cleanup.Cleanup for N { fn cleanup(self: mut Self) { assert(helper(self.n) == 10) } }')
        self.main.write_text('import dep.{helper,N}\nfn main()->i32 {\nlet n = N { n: 5 }\nreturn helper(11) + n.n - 5}')
        emitter = CBackend(self.checker())
        emitter.generate()
        helper = next(name for name in emitter.ir.functions if name.endswith("helper"))
        self.assertNotIn(helper, emitter.single_call_functions())
        self.assertFalse([name for name in emitter.single_call_functions() if "drop" in name])
        self.compile(optimize=True, native_lto="thin")
        self.execute(22)

    def test_new_shared_function_recompiles_only_units_that_use_it(self):
        other = self.root / "other.crk"
        other.write_text('export fn three()->i32 {return 3}')
        self.main.write_text('import dep.{twice}\nimport other.{three}\n'
                             'fn main()->i32 {return twice(11) + three() - 3}')
        self.compile()
        self.execute(22)
        self.dep.write_text('export fn twice(n:i32)->i32 {return n * 2}\n'
                            'export fn plus(n:i32)->i32 {return n + 1}')
        self.main.write_text('import dep.{twice,plus}\nimport other.{three}\n'
                             'fn main()->i32 {return plus(twice(11)) - 1 + three() - 3}')
        # dep defines the new shared function and main calls it; the runtime,
        # other and the entry keep their objects.
        self.assertEqual(len(self.compile()), 2)
        self.execute(22)

    def test_thin_cache_options_stay_out_of_object_keys(self):
        self.compile(optimize=True, native_lto="thin")
        for options in (self.report["link"]["options"], self.report["command"]):
            self.assertFalse(any("thinlto-cache" in option or "lldltocache" in option or "-cache_path_lto" in option for option in options))
        self.assertEqual(native_build.thinlto_cache_options("full", self.output), [])
        self.assertEqual(native_build.thinlto_cache_options("none", self.output), [])

    def test_invalid_selection_fails_before_creating_output(self):
        for target, mode in (("native", "bad"), ("wasm", "thin")):
            with self.assertRaises(ValueError):
                build(self.checker(), self.output, target=target, native_lto=mode)
        self.assertFalse(self.output.exists())
        with patch("crank_lang.backends.c.native_build.shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, LINKER):
                build(self.checker(), self.output, target="native", native_lto="thin")
        self.assertFalse(self.output.exists())

    def test_cli_selects_thin_lto(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run([sys.executable, root / "crank", "build", self.main, "--target", "native",
                        "--release", "--native-lto", "thin", "-o", self.output],
                       check=True, capture_output=True, timeout=30)
        report = json.loads((self.output / ".native-cache/build.json").read_text())
        self.assertIn("-flto=thin", report["command"])
        self.execute(22)

    def test_lld_symlink_preserves_invocation_flavor_and_hashes_resolved_binary(self):
        generic = shutil.which("lld")
        if generic is None:
            self.skipTest("generic lld executable required")
        directory = self.root / "toolchain"
        directory.mkdir()
        (directory / "lld").symlink_to(Path(generic).resolve())
        alias = directory / LINKER
        alias.symlink_to("lld")
        expected = ["-fuse-ld=" + str(alias)]
        if sys.platform == "darwin":
            # The Darwin driver needs the literal lld spelling. Put the
            # alias ahead of a possible sibling ld64.lld for both Clang's
            # -print-prog-name query and the actual links.
            expected = ["-fuse-ld=lld"]
            driver = directory / "clang"
            command = shlex.join([shutil.which("clang"), "-B", str(directory)])
            driver.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
            driver.chmod(0o755)
        with patch.dict(os.environ, {"PATH": str(directory) + os.pathsep + os.environ["PATH"]}):
            self.assertEqual(native_build.lto_link_options("thin"), expected)
            self.compile(optimize=True, native_lto="thin")
            linker = self.report["link"]["linker"]
            self.assertEqual(linker["path"], str(alias))
            self.assertEqual(linker["resolved_path"], str(Path(generic).resolve()))
            self.assertEqual(linker["binary"], native_build.digest_file(generic))
            self.assertEqual(self.compile(optimize=True, native_lto="thin"), [])
        self.execute(22)

    def test_ci_inventory_rejects_incompatible_tool_versions(self):
        from scripts import ci_verify
        versions = {"node": "v24.11.1", "clang": "clang version 22.1.8",
                    "wasm-ld": "LLD 22.1.8", "ld.lld": "LLD 22.1.8",
                    "rustc": "rustc 1.99.0 (b940084d7 2026-09-28)",
                    "go": "go version go1.27.4 linux/amd64", "zig": "0.17.1"}
        for tool, version, error in (
            ("ld.lld", "LLD 21.1.8", "native LLD 22"),
            ("zig", "0.16.0", "Zig 0.17.1"),
            ("go", "go version go1.27.3 linux/amd64", "Go 1.27.4"),
            ("rustc", "rustc 1.98.0 (example)", "Rust 1.99.0"),
        ):
            inventory = {**versions, tool: version}
            with self.subTest(tool=tool), \
                 patch.dict(os.environ, {}, clear=True), \
                 patch.object(ci_verify.sys, "version_info", (3, 14, 0)), \
                 patch.object(ci_verify.importlib.metadata, "version", return_value="51.0.0"), \
                 patch.object(ci_verify.shutil, "which", side_effect=lambda name: "/tool/" + name), \
                 patch.object(ci_verify, "sha", return_value="digest"), \
                 patch.object(ci_verify, "capture", side_effect=lambda command: inventory[Path(command[0]).name]):
                with self.assertRaisesRegex(RuntimeError, error):
                    ci_verify.metadata()

    def test_thin_lto_objects_preserve_sanitized_owner_cleanup(self):
        self.dep.write_text('import "base:mem"\npub error StorageError { include mem.Error }\nexport fn make()->StorageError!Buffer(u8){ mut heap = system_allocator() return try buffer.fill(mut heap,3,7 as u8)}')
        self.main.write_text('''import dep.{make,StorageError}
            error Error { include StorageError }
            fn work()->Error!i32 {let p=try make() return p[2] as i32}
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
            fn main()->i32 {return probe()}''')
        emitter = CBackend(self.checker())
        emitter.generate()
        self.output.mkdir()
        command = [shutil.which("clang"), "-std=c11", "-O1", "-g", "-flto=thin",
                   "-ffp-contract=off", "-fno-fast-math", "-fsanitize=address,undefined"]
        link_options = native_build.lto_link_options("thin")
        objects = native_build.build_objects(emitter, self.output, command, link_options=link_options)
        subprocess.run([*command, *link_options, *map(str, objects), "-lm", "-o", self.output / "program"],
                       check=True, capture_output=True, timeout=60)
        # LSan's ptrace restrictions make it unsuitable for this unit test;
        # the source checks the shared runtime's live-owner count explicitly.
        result = subprocess.run([self.output / "program"], capture_output=True, timeout=10,
                                env={**os.environ, "ASAN_OPTIONS": "detect_leaks=0:halt_on_error=1",
                                     "UBSAN_OPTIONS": "halt_on_error=1"})
        self.assertEqual(result.returncode, 7, result.stderr.decode())
        self.assertEqual(result.stderr, b"")



@unittest.skipUnless(shutil.which("clang"), "Clang required")
class DefaultReleaseLTOTests(unittest.TestCase):
    """`auto` (the CLI default) picks ThinLTO for release when LLD exists."""
    setUp = support.NativeIncrementalTests.setUp
    checker = support.NativeIncrementalTests.checker
    compile = support.NativeIncrementalTests.compile
    execute = support.NativeIncrementalTests.execute

    def tearDown(self):
        native_build.release_thinlto_linker.cache_clear()

    def test_macho_explicit_lto_uses_darwin_linker_and_cache(self):
        with patch.object(native_build, "host_target", return_value=native_build.MACHO):
            with patch.object(shutil, "which", return_value=None):
                with self.assertRaisesRegex(ValueError, "ld64.lld"):
                    native_build.lto_link_options("thin")
            with patch.object(shutil, "which", return_value="/tools/ld64.lld") as which:
                for mode in ("full", "thin"):
                    self.assertEqual(native_build.lto_link_options(mode), ["-fuse-ld=lld"])
                    which.assert_called_with("ld64.lld")
            root = self.root / "dir, with spaces"
            flags = native_build.thinlto_cache_options("thin", root)
            cache = native_build.thinlto_cache_directory(root)
            self.assertTrue(cache.is_dir())
            self.assertEqual(flags[:4], ["-Xlinker", "-cache_path_lto", "-Xlinker", str(cache)])
            self.assertIn("-Wl,--thinlto-cache-policy=" + native_build.THINLTO_CACHE_POLICY, flags)
            self.assertIn("-Wl,--thinlto-jobs=" + str(native_build.native_jobs()), flags)

    def test_resolution_rule(self):
        with patch("crank_lang.backends.c.native_build.release_thinlto_linker", return_value="/usr/bin/ld.lld"):
            resolve = native_build.resolve_native_lto
            self.assertEqual(resolve("auto", optimize=True, target="native"), "thin")
            self.assertEqual(resolve("auto", optimize=True, target="both"), "thin")
            self.assertEqual(resolve("auto", optimize=True, target="wasm"), "none")
            self.assertEqual(resolve("auto", optimize=False, target="native"), "none")
            self.assertEqual(resolve("full", optimize=True, target="native"), "full")
        with patch("crank_lang.backends.c.native_build.release_thinlto_linker", return_value=None):
            self.assertEqual(native_build.resolve_native_lto("auto", optimize=True, target="native"), "none")
        with self.assertRaises(ValueError):
            native_build.resolve_native_lto("bad", optimize=True, target="native")

    def test_detection_runs_once(self):
        native_build.release_thinlto_linker.cache_clear()
        with patch("crank_lang.backends.c.native_build.shutil.which", return_value="/usr/bin/ld.lld") as which:
            for _ in range(3):
                native_build.resolve_native_lto("auto", optimize=True, target="native")
        # Auto only probes for ELF LLD on ELF hosts.
        self.assertEqual(which.call_count, int(native_build.host_target() == native_build.ELF))

    @unittest.skipUnless(shutil.which(LINKER), "LLD required")
    def test_auto_release_links_thin_with_the_persistent_cache(self):
        mode = "auto"
        if sys.platform == "darwin":
            # Auto is ELF-only. Verify the default even with ld64.lld
            # installed, then request ThinLTO in the same output folder.
            self.assertEqual(len(self.compile(optimize=True, native_lto=mode)), self.whole_units)
            self.assertFalse(any(arg.startswith("-flto") for arg in self.report["command"]))
            self.assertFalse(native_build.thinlto_cache_directory(self.output).exists())
            self.execute(22)
            self.assertEqual(self.compile(optimize=True, native_lto=mode), [])
            mode = "thin"
        self.assertEqual(len(self.compile(optimize=True, native_lto=mode)), self.split_units)
        self.assertIn("-flto=thin", self.report["command"])
        self.assertTrue(native_build.thinlto_cache_directory(self.output).is_dir())
        self.assertTrue(native_build.thinlto_cache_entries(self.output))
        self.execute(22)
        self.assertEqual(self.compile(optimize=True, native_lto=mode), [])

    def test_auto_release_without_lld_compiles_one_unit(self):
        with patch("crank_lang.backends.c.native_build.release_thinlto_linker", return_value=None):
            self.assertEqual(len(self.compile(optimize=True, native_lto="auto")), self.whole_units)
        self.assertFalse(any(arg.startswith("-flto") for arg in self.report["command"]))
        self.assertFalse(native_build.thinlto_cache_directory(self.output).exists())
        self.execute(22)

    def test_auto_debug_and_wasm_builds_do_not_use_lto(self):
        self.assertEqual(len(self.compile(native_lto="auto")), self.split_units)
        self.assertIn("-O0", self.report["command"])
        self.assertFalse(any(arg.startswith("-flto") for arg in self.report["command"]))
        build(self.checker(), self.root / "wasm", target="wasm", optimize=True, native_lto="auto")

    def test_cli_release_defaults_to_auto(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run([sys.executable, root / "crank", "build", self.main, "--target", "native",
                        "--release", "-o", self.output], check=True, capture_output=True, timeout=60)
        report = json.loads((self.output / ".native-cache/build.json").read_text())
        thin = native_build.host_target() == native_build.ELF and shutil.which("ld.lld") is not None
        self.assertEqual("-flto=thin" in report["command"], thin)
        self.execute(22)
