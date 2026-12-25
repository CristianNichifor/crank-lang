"""Bounded parallel native object compilation keeps sequential results."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future, wait
from unittest.mock import patch

from crank_lang.tooling.compiler_profile import CompilerProfiler
from crank_lang.backends.c import native_build


def emitter(modules, entry="int main(void) { return 0; }\n"):
    class Emitter:
        native_header = "/* header */\n"
        native_modules = dict(modules)
        native_entry = entry
    return Emitter()


def source_of(command, cwd):
    return (Path(cwd) / command[command.index("-c") + 1]).read_text()


def compilation_events(profile):
    return [(event["phase"], event["error"]) for event in profile.events
            if event["phase"] == "native compilation"]


def output_of(command):
    return Path(command[len(command) - 1 - command[::-1].index("-o") + 1])


class HeldPool:
    """A pool without threads: every task runs at once, except the held ones.

    A held task stays pending until the build waits for it, like a task whose
    worker took it from the queue but did not get the processor yet.
    """

    def __init__(self, held):
        self.held, self.pending = held, []

    def __call__(self, *, max_workers, thread_name_prefix=""):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *details):
        return False

    def submit(self, function, *args):
        future = Future()
        if self.held(args):
            self.pending.append((future, function, args))
        else:
            self.execute(future, function, args)
        return future

    @staticmethod
    def execute(future, function, args):
        if not future.set_running_or_notify_cancel():
            return
        try:
            result = function(*args)
        except BaseException as error:
            future.set_exception(error)
        else:
            future.set_result(result)

    def wait(self, futures, *, timeout):
        while self.pending:
            self.execute(*self.pending.pop(0))
        return wait(futures, timeout=timeout)

    def shutdown(self, wait=True, cancel_futures=False):
        assert not self.pending


class NativeJobsTests(unittest.TestCase):
    def test_default_is_bounded_by_cpu_count(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UNI_NATIVE_JOBS", None)
            self.assertGreaterEqual(native_build.native_jobs(), 1)

    def test_override_and_invalid_values(self):
        for value, jobs in (("1", 1), ("8", 8), ("012", 12)):
            with patch.dict(os.environ, {"UNI_NATIVE_JOBS": value}):
                self.assertEqual(native_build.native_jobs(), jobs)
        for value in ("", "0", "-1", "abc", "1.5", " 2", "+3", chr(0x663)):
            with patch.dict(os.environ, {"UNI_NATIVE_JOBS": value}):
                with self.assertRaisesRegex(ValueError, "UNI_NATIVE_JOBS must be a positive integer"):
                    native_build.native_jobs()

    def test_invalid_jobs_fail_before_any_cache_write(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"UNI_NATIVE_JOBS": "0"}), \
                patch.object(native_build, "run") as compiler:
            with self.assertRaisesRegex(ValueError, "UNI_NATIVE_JOBS"):
                native_build.build_objects(emitter({"a": "int a;\n"}), directory, ["cc", "-o", "p"])
            compiler.assert_not_called()
            self.assertFalse((Path(directory) / ".native-cache").exists())


class FakeCompilerTests(unittest.TestCase):
    modules = {name: f"int {name}(void) {{ return {index}; }}\n"
               for index, name in enumerate(("alpha", "beta", "gamma", "delta", "epsilon"))}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name)
        self.cache = self.output / ".native-cache"
        for target, value in (("dependency_identity", []), ("tool_identity", {"tool": "test"})):
            stub = patch.object(native_build, target, return_value=value)
            stub.start()
            self.addCleanup(stub.stop)

    def build(self, jobs, run, modules=None):
        with patch.dict(os.environ, {"UNI_NATIVE_JOBS": str(jobs)}), \
                patch.object(native_build, "run", side_effect=run):
            return native_build.build_objects(emitter(modules or self.modules), self.output,
                                              ["cc", "-o", "program"])

    @staticmethod
    def compile_ok(command, **kwargs):
        if "-c" in command:
            output_of(command).write_bytes(b"object:" + source_of(command, kwargs["cwd"]).encode())

    def snapshot(self):
        return {path.name: path.read_bytes() for path in self.cache.iterdir()}

    def test_compiles_overlap_up_to_the_job_bound(self):
        changed, active, peak = threading.Condition(), [0], [0]
        def run(command, **kwargs):
            with changed:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                changed.notify_all()
                # The first ones wait until three overlap, however late the threads start.
                changed.wait_for(lambda: peak[0] >= 3, timeout=30)
            time.sleep(0.05)  # time for a fourth one, which must not come
            self.compile_ok(command, **kwargs)
            with changed:
                active[0] -= 1
        self.build(3, run)
        self.assertEqual(peak[0], 3)
        self.assertEqual(len(list(self.cache.glob("*.json"))), 8)  # 7 receipts and build.json

    def test_parallel_cache_matches_sequential_cache(self):
        objects = self.build(4, self.compile_ok)
        parallel = self.snapshot()
        shutil.rmtree(self.cache)
        self.assertEqual(self.build(1, self.compile_ok), objects)
        self.assertEqual(self.snapshot(), parallel)

    def test_failure_is_first_in_unit_order_and_leaves_nothing_for_later_units(self):
        def run(command, **kwargs):
            if "-c" not in command:
                return
            source = source_of(command, kwargs["cwd"])
            # A later unit fails first; the earlier failure is still reported.
            if "gamma" in source:
                output_of(command).write_bytes(b"partial")
                raise subprocess.CalledProcessError(1, command, stderr="gamma failed")
            if "beta" in source:
                time.sleep(0.2)
                output_of(command).write_bytes(b"partial")
                raise subprocess.CalledProcessError(2, command, stderr="beta failed")
            if "alpha" in source:
                time.sleep(0.1)
            self.compile_ok(command, **kwargs)

        for jobs in (8, 1):
            shutil.rmtree(self.cache, ignore_errors=True)
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                self.build(jobs, run)
            self.assertEqual(raised.exception.stderr, "beta failed")
            if jobs == 8:
                parallel = self.snapshot()
        # The parallel build leaves exactly the files a sequential build leaves.
        self.assertEqual(self.snapshot(), parallel)
        receipts = {json.loads(path.read_text())["key"] for path in self.cache.glob("*.json")}
        sources = [path.read_text() for path in self.cache.glob("*.c")]
        # Runtime and alpha are published; beta keeps only its source, as before.
        self.assertEqual(len(receipts), 2)
        self.assertEqual(sorted(path.stem for path in self.cache.glob("*.o")), sorted(receipts))
        self.assertEqual(len(sources), 3)
        self.assertTrue(any("beta" in text for text in sources))
        self.assertFalse(any("gamma" in text or "delta" in text for text in sources))
        self.assertFalse((self.cache / "build.json").exists())

    def test_later_failure_does_not_cancel_a_pending_earlier_unit(self):
        # Units compile in name order: alpha, beta, delta, epsilon, gamma.
        for failing, held, reported, compiled in (
                (("delta",), ("beta",), "delta failed", ["alpha", "beta", "delta"]),
                (("beta", "delta"), ("beta",), "beta failed", ["alpha", "beta", "delta"]),
                (("alpha", "beta", "delta"), ("alpha", "beta"), "alpha failed",
                 ["alpha", "beta", "delta"])):
            with self.subTest(failing=failing, held=held):
                shutil.rmtree(self.cache, ignore_errors=True)
                started = []
                def run(command, **kwargs):
                    name = next((name for name in self.modules if name in source_of(command, kwargs["cwd"])), None)
                    if name:
                        started.append(name)
                    if name in failing:
                        raise subprocess.CalledProcessError(1, command, stderr=name + " failed")
                    self.compile_ok(command, **kwargs)
                def is_held(args):
                    return len(args) == 4 and any(name in args[2].read_text() for name in held)
                pool = HeldPool(is_held)
                with patch.object(native_build, "ThreadPoolExecutor", pool), \
                        patch.object(native_build, "wait", pool.wait), \
                        self.assertRaises(subprocess.CalledProcessError) as raised:
                    self.build(4, run)
                self.assertEqual(raised.exception.stderr, reported)
                self.assertEqual(sorted(started), compiled)
                # Every unit before the reported one is published, nothing after it.
                before = 1 + compiled.index(reported.split()[0])
                self.assertEqual(len(list(self.cache.glob("*.o"))), before)
                self.assertEqual(len(list(self.cache.glob("*.json"))), before)
                self.assertEqual(len(list(self.cache.glob("*.c"))), before + 1)

    def test_failure_keeps_previous_build_receipt_and_existing_sources(self):
        self.build(4, self.compile_ok)
        previous = self.snapshot()
        changed = {name: body + "/* edit */\n" for name, body in self.modules.items()}
        def run(command, **kwargs):
            if "-c" in command and "alpha" in source_of(command, kwargs["cwd"]):
                raise subprocess.CalledProcessError(1, command)
            self.compile_ok(command, **kwargs)
        with self.assertRaises(subprocess.CalledProcessError):
            self.build(4, run, changed)
        current = self.snapshot()
        self.assertEqual({name: current[name] for name in previous}, previous)
        added = sorted(name for name in current if name not in previous)
        # Only alpha's new source: the failed unit has no object or receipt and
        # later units never reached by a sequential build leave nothing.
        self.assertEqual([name[-2:] for name in added], [".c"])

    def test_empty_object_is_rejected_without_receipt(self):
        def run(command, **kwargs):
            if "-c" in command and "delta" in source_of(command, kwargs["cwd"]):
                return  # leaves the temporary empty
            self.compile_ok(command, **kwargs)
        with self.assertRaisesRegex(ValueError, "empty object"):
            self.build(4, run)
        published = {json.loads(path.read_text())["key"] for path in self.cache.glob("*.json")}
        self.assertEqual(sorted(path.stem for path in self.cache.glob("*.o")), sorted(published))
        self.assertEqual(len(published), 3)  # runtime, alpha and beta precede delta

    def test_counters_and_single_compilation_scope(self):
        with CompilerProfiler() as profile:
            self.build(4, self.compile_ok)
        self.assertEqual(profile.counters, {"native_objects_compiled": 7})
        self.assertEqual(compilation_events(profile), [("native compilation", False)])
        changed = {**self.modules, "gamma": "int gamma(void) { return 99; }\n"}
        with CompilerProfiler() as profile:
            self.build(4, self.compile_ok, changed)
        self.assertEqual(profile.counters, {"native_objects_compiled": 1, "native_objects_reused": 6})
        with CompilerProfiler() as profile:
            self.build(4, self.compile_ok, changed)
        self.assertEqual(profile.counters, {"native_objects_reused": 7})
        self.assertEqual(compilation_events(profile), [])

    def test_failed_compile_marks_the_compilation_scope(self):
        def run(command, **kwargs):
            if "-c" in command and "beta" in source_of(command, kwargs["cwd"]):
                raise subprocess.CalledProcessError(1, command)
            self.compile_ok(command, **kwargs)
        with self.assertRaises(subprocess.CalledProcessError):
            with CompilerProfiler() as profile:
                self.build(4, run)
        self.assertEqual(compilation_events(profile), [("native compilation", True)])
        self.assertEqual(profile.counters, {"native_objects_compiled": 2})


@unittest.skipUnless(shutil.which("clang"), "Clang required")
class RealCompilerTests(unittest.TestCase):
    def test_coff_objects_are_independent_of_time_and_temporary_paths(self):
        command = [shutil.which("clang"), "--target=x86_64-pc-windows-msvc", "-std=c11", "-g", "-Werror"]
        with tempfile.TemporaryDirectory() as directory, patch.object(native_build, "host_target", return_value=native_build.COFF):
            results = []
            for folder in ("first", "a different folder"):
                objects = native_build.build_objects(emitter({}), Path(directory) / folder, command)
                results.append([path.read_bytes() for path in objects])
            self.assertEqual(len(results[0]), 2)
            for data in results[0]:
                self.assertEqual(data[:2], b"\x64\x86")  # AMD64 COFF
                self.assertEqual(data[4:8], bytes(4))  # back-to-back compiles could share a second
                self.assertIn(b".debug$S", data)  # CodeView symbols are still present
                self.assertNotIn(str(Path(directory).resolve()).encode(), data)
            self.assertEqual(*results)

    def test_parallel_objects_match_sequential_objects(self):
        modules = {f"m{index}": f"int m{index}(int x) {{ return x * {index} + {index}; }}\n"
                   for index in range(6)}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out"
            results = []
            for jobs in ("1", "4"):
                shutil.rmtree(output, ignore_errors=True)
                with patch.dict(os.environ, {"UNI_NATIVE_JOBS": jobs}):
                    objects = native_build.build_objects(
                        emitter(modules), output, [shutil.which("clang"), "-std=c11", "-O1", "-g"])
                results.append(([(path.name, path.read_bytes()) for path in objects],
                                (output / ".native-cache/build.json").read_text()))
            self.assertEqual(results[0], results[1])
            self.assertEqual(len(results[0][0]), 8)


if __name__ == "__main__":
    unittest.main()
