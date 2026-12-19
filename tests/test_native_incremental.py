"""Real module-to-object compilation, invalidation and cache failure safety."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import call, patch

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.frontend.modules import compile_path
from crank_lang.backends.c import compiler_process, native_build


@unittest.skipUnless(shutil.which("clang"), "Clang required")
class NativeIncrementalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        # One runtime unit, main and dep, and one entry unit. Only Linux
        # adds a separate stack watch, also present in whole-program builds.
        self.split_units = 4 + int(sys.platform == "linux")
        self.whole_units = 1 + int(sys.platform == "linux")
        self.executable = native_build.host_target().program_name
        self.output = self.root / "out"
        self.main = self.root / "main.crk"
        self.dep = self.root / "dep.crk"
        self.main.write_text('import dep.{twice}\nfn main()->i32 {return twice(11)}')
        self.dep.write_text('export fn twice(n:i32)->i32 {return n * 2}')

    def checker(self):
        _, checker, diagnostics, _ = compile_path(self.main)
        self.assertEqual(diagnostics, [])
        return checker

    def compile(self, target="native", **kwargs):
        with patch("crank_lang.backends.c.native_build.run", wraps=subprocess.run) as compiler:
            build(self.checker(), self.output, target=target, **kwargs)
        self.report = json.loads((self.output / ".native-cache/build.json").read_text())
        return [call.args[0] for call in compiler.call_args_list if "-c" in call.args[0] and "-###" not in call.args[0]]

    def units(self):
        return {unit["module"]: unit for unit in self.report["units"]}

    def execute(self, expected):
        self.assertEqual(subprocess.run([self.output / self.executable], timeout=10).returncode, expected)

    def test_unchanged_reuses_real_objects_body_edit_rebuilds_only_its_module(self):
        first = self.compile()
        self.assertEqual(len(first), self.split_units)
        for command in first:
            self.assertEqual("-fPIC" in command, sys.platform != "win32")
        original = self.units()
        sidecar = self.output / "module.ir.json"
        original_ir = sidecar.read_bytes()
        sidecar.write_bytes(b"stale")
        self.assertEqual(self.compile(), [])
        self.assertTrue(all(unit["reused"] for unit in self.units().values()))
        self.assertEqual(sidecar.read_bytes(), original_ir)
        self.dep.write_text('export fn twice(n:i32)->i32 {return n * 3}')
        self.assertEqual(len(self.compile()), 1)
        for name, unit in self.units().items():
            self.assertEqual(unit["reused"], name != "module:" + str(self.dep))
            self.assertEqual(unit["key"] == original[name]["key"], unit["reused"])
        self.assertNotEqual(sidecar.read_bytes(), original_ir)
        self.execute(33)

    def test_abi_change_compiles_the_users_and_flags_compile_everything(self):
        self.compile()
        self.dep.write_text('export fn twice(n:i64)->i32 {return (n * 2) as i32}')
        self.main.write_text('import dep.{twice}\nfn main()->i32 {return twice(11 as i64)}')
        self.assertEqual(len(self.compile()), 2)  # not the runtime and the entry
        self.assertEqual(len(self.compile(optimize=True)), self.whole_units)
        self.assertEqual(self.compile(optimize=True), [])
        self.execute(22)

    def test_compiler_identity_and_header_dependencies_invalidate(self):
        self.compile()
        identity = native_build.tool_identity(shutil.which("clang"))
        with patch("crank_lang.backends.c.native_build.tool_identity", return_value={**identity, "target": "changed"}):
            self.assertEqual(len(self.compile()), self.split_units)
        self.assertEqual(self.compile(), [])
        real_dependencies = native_build.dependency_identity
        def changed_dependencies(command, header):
            return real_dependencies(command, header) + [("toolchain-header", "changed")]
        with patch("crank_lang.backends.c.native_build.dependency_identity", side_effect=changed_dependencies):
            self.assertEqual(len(self.compile()), self.split_units)

    def test_tool_identity_overlaps_dependency_scan(self):
        started = threading.Event()
        real_identity, real_dependencies = native_build.tool_identity, native_build.dependency_identity
        def identity(compiler):
            started.set()
            return real_identity(compiler)
        def dependencies(command, header):
            # Sequential execution would reach this wait before tool identity starts.
            self.assertTrue(started.wait(timeout=30))
            return real_dependencies(command, header)
        with patch("crank_lang.backends.c.native_build.tool_identity", side_effect=identity), \
                patch("crank_lang.backends.c.native_build.dependency_identity", side_effect=dependencies):
            self.assertEqual(len(self.compile()), self.split_units)
        self.assertEqual(self.compile(), [])
        self.execute(22)

    def test_identity_failures_keep_dependency_error_first_and_publish_nothing(self):
        def failed(name):
            return lambda *args: (_ for _ in ()).throw(ValueError(name))
        for failing, expected in ((("dependency", "tool"), "dependency"), (("tool",), "tool")):
            with self.subTest(failing=failing):
                shutil.rmtree(self.output, ignore_errors=True)
                patches = [patch("crank_lang.backends.c.native_build.dependency_identity", side_effect=failed("dependency"))
                           if "dependency" in failing else patch("crank_lang.backends.c.native_build.dependency_identity",
                                                                wraps=native_build.dependency_identity),
                           patch("crank_lang.backends.c.native_build.tool_identity", side_effect=failed("tool"))]
                with patches[0], patches[1], patch("crank_lang.backends.c.native_build.run", wraps=subprocess.run) as compiler:
                    with self.assertRaisesRegex(ValueError, f"^{expected}$"):
                        build(self.checker(), self.output, target="native")
                self.assertFalse([call for call in compiler.call_args_list if "-c" in call.args[0]
                                  and "-###" not in call.args[0] and "-M" not in call.args[0]])
                self.assertFalse(list((self.output / ".native-cache").glob("*.o")))
                self.assertFalse((self.output / self.executable).exists())

    def test_corrupt_object_or_receipt_is_recompiled(self):
        self.compile()
        unit = self.units()["module:" + str(self.dep)]
        Path(unit["object"]).write_bytes(b"corrupt")
        self.assertEqual(len(self.compile()), 1)
        Path(unit["object"]).with_suffix(".json").write_text("{}")
        self.assertEqual(len(self.compile()), 1)
        self.execute(22)

    def test_real_included_header_content_is_part_of_each_object_key(self):
        header = self.root / "toolchain.h"
        header.write_text("#define EXTERNAL_HEADER_VERSION 1\n")
        generate = CBackend.generate
        def with_header(emitter):
            result = generate(emitter)
            emitter.native_header += f'#include "{header.as_posix()}"\n'
            return result
        with patch.object(CBackend, "generate", with_header):
            self.assertEqual(len(self.compile()), self.split_units)
            self.assertEqual(self.compile(), [])
            header.write_text("#define EXTERNAL_HEADER_VERSION 2\n")
            self.assertEqual(len(self.compile()), self.split_units)
            self.assertEqual(self.compile(), [])

    def slow_compiler(self, slow):
        """A clang in front of the real one, which waits for a child where the shell test slow holds."""
        # A failed subtest may leave a marker. Only signal this build after
        # its own compiler reports a PID.
        tools = Path(tempfile.mkdtemp(dir=self.root))
        (tools / "clang").write_text(f'#!/bin/sh\nif {slow}; then sleep 60 & echo $! > {tools}/new.$$; mv {tools}/new.$$ {tools}/child; wait; fi\n'
                                     f'exec {shutil.which("clang")} "$@"\n')
        (tools / "clang").chmod(0o755)
        return {"PATH": f"{tools}:{os.environ['PATH']}"}, tools / "child"

    def assert_ended(self, child):
        """The kill takes effect a moment later; a dead process may still wait for its parent."""
        pid = int(child.read_text())
        deadline = time.monotonic() + 10
        while True:
            try:
                if sys.platform == "darwin":
                    # There is no procfs on macOS. Signal zero checks for the
                    # process without sending anything, until it is reaped.
                    os.kill(pid, 0)
                elif Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    break
            except (FileNotFoundError, ProcessLookupError):
                break  # The child has been reaped, possibly during the procfs read.
            self.assertLess(time.monotonic(), deadline, "a child of the compiler still runs")
            time.sleep(0.05)
        child.unlink()

    def test_assert_ended_accepts_a_child_reaped_during_proc_stat_read(self):
        child = self.root / "child"
        for error in (FileNotFoundError, ProcessLookupError):
            with self.subTest(error=error):
                child.write_text("123")
                with patch.object(sys, "platform", "linux"), patch.object(Path, "exists", return_value=True), \
                        patch.object(Path, "read_text", side_effect=["123", error]):
                    self.assert_ended(child)
                self.assertFalse(child.exists())

    def test_assert_ended_waits_for_reaping_without_procfs_on_macos(self):
        child = self.root / "child"
        child.write_text("123")
        with patch.object(sys, "platform", "darwin"), \
                patch.object(os, "kill", side_effect=[None, ProcessLookupError]) as probe:
            self.assert_ended(child)
        self.assertEqual(probe.call_args_list, [call(123, 0), call(123, 0)])
        self.assertFalse(child.exists())

    def test_a_compiler_that_does_not_end_is_stopped_and_its_work_named(self):
        for work, slow, target in (
                (f"the module {self.dep}", 'case "$*" in *" -c "*.c*) cat $(echo "$*" | tr " " "\\n" | grep "[.]c$") | grep -q i32_mul ;; *) false ;; esac', "native"),
                ("linking program", 'case "$*" in *" -c "*) false ;; *"/program") true ;; *) false ;; esac', "native"),
                ("the Wasm module", 'case "$*" in *--target=wasm32*) true ;; *) false ;; esac', "wasm")):
            path, child = self.slow_compiler(slow)
            shutil.rmtree(self.output, ignore_errors=True)
            started = time.monotonic()
            with self.subTest(work), patch.dict(os.environ, path), \
                    patch.object(native_build, "COMPILER_SECONDS", 4):
                with self.assertRaises(ValueError) as caught:
                    build(self.checker(), self.output, target=target)
                self.assertEqual(str(caught.exception), f"clang did not finish {work} in 4 s, so the build stopped it")
                self.assertLess(time.monotonic() - started, 40)
                self.assert_ended(child)

    def test_interrupt_during_launch_cancels_starting_and_queued_compilers(self):
        from concurrent.futures import ThreadPoolExecutor
        started, release = threading.Event(), threading.Event()
        with patch.object(compiler_process, "Popen") as launch, patch.object(compiler_process, "_stop") as stop, \
                ThreadPoolExecutor(max_workers=1) as pool:
            process = launch.return_value
            process.pid, process.returncode = 123, 0
            process.communicate.return_value = (None, None)

            def before_registration():
                started.set()
                self.assertTrue(release.wait(10))
                return process

            process.__enter__.side_effect = before_registration
            compile_unit = compiler_process.worker(compiler_process.run)
            starting = pool.submit(compile_unit, ["clang", "first.c"])
            queued = pool.submit(compile_unit, ["clang", "second.c"])
            try:
                self.assertTrue(started.wait(10))
                compiler_process.stop_all()
            finally:
                release.set()
            for future in (starting, queued):
                with self.assertRaises(KeyboardInterrupt):
                    future.result(timeout=10)
            stop.assert_called_once_with(123)
            self.assertEqual(launch.call_count, 1)
            process.communicate.assert_not_called()
            # A fresh build on the very same worker can launch normally.
            fresh = pool.submit(compiler_process.worker(compiler_process.run), ["clang", "fresh.c"])
            self.assertEqual(fresh.result(timeout=10).returncode, 0)
            self.assertEqual(launch.call_count, 2)

    def test_an_interrupted_build_ends_its_compilers(self):
        crank = Path(__file__).resolve().parents[1] / "crank"
        for target, slow in (("native", '[ -n "$(echo "$*" | grep -- " -c .*[.]c ")" ]'),
                             ("wasm", 'case "$*" in *--target=wasm32*) true ;; *) false ;; esac')):
            path, child = self.slow_compiler(slow)
            with self.subTest(target), subprocess.Popen(
                    [sys.executable, crank, "build", self.main, "--target", target, "-o", self.output], text=True,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={**os.environ, **path, "UNI_NATIVE_JOBS": "2"}) as building:
                deadline = time.monotonic() + 40
                while not child.exists() and building.poll() is None and time.monotonic() < deadline: time.sleep(0.05)
                building.send_signal(signal.SIGINT)
                _, errors = building.communicate(timeout=20)
                self.assertEqual((building.returncode, errors.strip()), (130, "Stopped."))
                self.assert_ended(child)

    def test_staged_mixed_target_builds_reuse_the_persistent_native_cache(self):
        build(self.checker(), self.output, target="wasm", wasm_memory_pages=3)
        self.assertEqual(len(self.compile(target="both")), self.split_units)
        binaries = {name: (self.output / name).read_bytes() for name in (self.executable, "module.so")}
        build(self.checker(), self.output, target="wasm", wasm_memory_pages=3)
        self.assertEqual(self.compile(target="both"), [])
        for name, binary in binaries.items():
            self.assertEqual((self.output / name).read_bytes(), binary)
        self.execute(22)

    def test_failed_staged_combined_build_preserves_existing_cache_recursively(self):
        self.compile()
        build(self.checker(), self.output, target="wasm", wasm_memory_pages=3)
        def snapshot():
            return {str(path.relative_to(self.output)): path.read_bytes() if path.is_file() else None
                    for path in self.output.rglob("*")}
        original = snapshot()
        self.dep.write_text('export fn twice(n:i32)->i32 {return n * 3}')
        real_run = subprocess.run
        def fail_wasm(command, **kwargs):
            if "--target=wasm32" in command:
                raise subprocess.CalledProcessError(1, command, stderr="injected Wasm failure")
            return real_run(command, **kwargs)
        with patch("crank_lang.backends.c.compiler_process.run", side_effect=fail_wasm):
            with self.assertRaises(subprocess.CalledProcessError):
                build(self.checker(), self.output, target="both")
        self.assertEqual(snapshot(), original)
        self.assertEqual(len(self.compile(target="both")), 1)
        self.assertEqual(self.compile(target="both"), [])
        self.execute(33)

    def test_failed_compile_publishes_no_cache_entry_and_keeps_old_program(self):
        self.compile()
        previous = (self.output / self.executable).read_bytes()
        previous_receipts = set((self.output / ".native-cache").glob("*.json"))
        self.dep.write_text('export fn twice(n:i32)->i32 {return n * 3}')
        real_run = subprocess.run
        def fail_compile(command, **kwargs):
            if "-c" in command and "-###" not in command:
                Path(command[command.index("-o") + 1]).write_bytes(b"partial object")
                raise subprocess.CalledProcessError(1, command, stderr="injected compile failure")
            return real_run(command, **kwargs)
        with patch("crank_lang.backends.c.native_build.run", side_effect=fail_compile):
            with self.assertRaises(subprocess.CalledProcessError):
                build(self.checker(), self.output, target="native")
        self.assertEqual(set((self.output / ".native-cache").glob("*.json")), previous_receipts)
        self.assertEqual((self.output / self.executable).read_bytes(), previous)
        self.assertEqual(len(self.compile()), 1)
        self.execute(33)

    def test_runtime_state_and_generic_definitions_are_shared_across_modules(self):
        self.dep.write_text('''
            import "base:mem"
            pub error StorageError { include mem.Error }
            export fn keep(comptime T:Type, value:T)->T {return value}
            export fn allocate()->StorageError!Buffer(u8) { mut heap = system_allocator() return try buffer(u8,mut heap,1)}
            export fn grow(value:mut Buffer(u8))->StorageError!void {
                assert_equal(live_allocations(),3)
                try buffer.grow(mut value,8)
                return
            }
        ''')
        (self.root / "other.crk").write_text('''import dep.{keep}
            export fn number()->i32 {return keep(i32,7)}''')
        self.main.write_text('''import dep.{keep,allocate,grow,StorageError}
            import other.{number}
            import "base:mem"
            error Error { include StorageError, include mem.ArenaError }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                let bytes=try allocate()
                assert_equal(live_allocations(),1)
                mut arena=try arena(mut heap, 128)
                mut local=try buffer.reserve(u8,mut arena,1)
                try buffer.push(mut local,7 as u8)
                try grow(mut local)
                assert_equal(arena_remaining(mut arena),64)
                assert_equal(live_allocations(),3)
                return keep(i32,11)+number()+(bytes.len as i32)+(local.len as i32)-2
            }
            export extern "C" fn probe()->i32 {
                let result=work() catch -1
                assert_equal(live_allocations(),0)
                return result
            }
            fn main()->i32 {return probe()}
        ''')
        self.compile()
        self.execute(18)
        # Call in a fresh process: dlopen must use the same runtime state too.
        script = "from crank_lang.backends.c.backend import native_call; import sys; assert native_call(sys.argv[1], 'probe', []) == 18"
        import sys
        subprocess.run([sys.executable, "-c", script, str(self.output)], check=True, timeout=10)
        self.assertEqual(self.compile(), [])


if __name__ == "__main__":
    unittest.main()
