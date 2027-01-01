"""A native save overlaps independent work without trusting the preceding save."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend, build_facts, native_build
from crank_lang.tooling import watch_shared


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def test_compiler_identity_uses_sorted_relative_names_and_current_bytes(self):
        sources = {"crank": b"script", "crank.py": b"entry", "crank_lang/a.py": b"one",
                   "crank_lang/inner/a-b.py": b"two", "crank_lang/inner/a/b.py": b"three",
                   "crank_lang/inner/other.txt": b"ignored"}
        for name, body in reversed(sources.items()):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        del sources["crank_lang/inner/other.txt"]

        def expected():
            return sha256(b"".join(name.encode() + b"\0" + sha256(sources[name]).digest()
                                  for name in sorted(sources))).hexdigest()

        with patch.object(build_facts, "_COMPILER_ROOT", self.root):
            self.assertEqual(build_facts.compiler_sha256(), expected())
            path = self.root / "crank_lang/a.py"
            stamp = path.stat()
            sources["crank_lang/a.py"] = b"new"
            path.write_bytes(b"new")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertEqual(build_facts.compiler_sha256(), expected())

    def test_bitcode_uses_one_digest_and_checks_for_replacement_during_analysis(self):
        bitcode = self.root / "bitcode.bc"
        data = b"BC\xc0\xdeunchanged"
        bitcode.write_bytes(data)
        pin = dict(producer="compiler", target_triple="target", data_layout="layout")
        with (patch.object(native_build, "compiler_bitcode_identity", return_value=pin),
              patch.object(native_build, "bitcode_identity", return_value=pin) as analyze,
              patch.object(native_build, "sha256", wraps=sha256) as digest):
            inputs, _ = native_build.foreign_bitcode_inputs([bitcode], "cc", "thin")
            digest.assert_called_once_with(data)
            self.assertEqual(inputs[0]["sha256"], sha256(data).hexdigest())
            def replace(path):
                path.write_bytes(b"BC\xc0\xderewritten")
                return pin
            analyze.side_effect = replace
            with self.assertRaisesRegex(ValueError, "changed while staging"):
                native_build.foreign_bitcode_inputs([bitcode], "cc", "thin")


class TraceWordTests(unittest.TestCase):
    def test_large_quoted_job_preserves_empty_arguments_spaces_and_order(self):
        import shlex
        row = ' "/tool chain/ld" "-o" "image" "" "one #.o" ' + " ".join(
            f'"path to objects/{n}.o"' for n in range(250))
        expected = shlex.split(row)
        with patch.object(native_build.shlex, "split", side_effect=AssertionError):
            self.assertEqual(native_build._trace_words(row), expected)

    def test_mixed_escaped_and_malformed_jobs_still_use_shlex(self):
        import shlex
        for line in ('"clang"  "-c"', '"a""b"', 'clang "job"', r'"a\"b" "c"',
                     r'"C:\tools\ld.exe" "file"', '"tool" "-o" "one" --script=bad', '', '""'):
            with self.subTest(line=line):
                self.assertEqual(native_build._trace_words(line), shlex.split(line))
        for line in ('"tool" "unfinished', '"tool" "x" "y', '"tool" \\'):
            with self.assertRaises(ValueError):
                native_build._trace_words(line)


class LinkOrderTests(unittest.TestCase):
    def test_two_links_report_first_failure_after_joining_all_jobs(self):
        completed = []
        gate = threading.Barrier(3, timeout=5)

        def fail(name):
            gate.wait()
            completed.append(name)
            raise ValueError(name)

        with self.assertRaisesRegex(ValueError, "shared"):
            native_build.run_links(["shared", "exe"], fail, lambda name: fail("probe:" + name))
        self.assertCountEqual(completed, ["shared", "exe", "probe:shared"])

    def test_interruption_stops_compilers_before_draining_the_pool(self):
        stopped = threading.Event()

        def run(command):
            self.assertTrue(stopped.wait(5))

        with (patch.object(native_build, "_wait_for_compilers", side_effect=KeyboardInterrupt),
              patch.object(native_build, "stop_all", side_effect=stopped.set) as cancel,
              self.assertRaises(KeyboardInterrupt)):
            native_build.run_links(["shared"], run, run)
        cancel.assert_called_once_with()


@unittest.skipUnless(sys.platform == "linux", "only staged ELF links overlap their trace")
class LinkedProbeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.out = self.root / "published"
        self.out.mkdir()
        self.clang, self.ld = self.root / "clang", self.root / "ld"
        self.clang.write_bytes(b"\x7fELFcompiler")
        self.ld.write_bytes(b"\x7fELFlinker")
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def save(self, data, *, artifact="shared", serial=False, failed=()):
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            stage = Path(temporary)
            obj, provider = stage / "unit.o", stage / "provider.o"
            obj.write_bytes(b"generated")
            provider.write_bytes(data)
            info = {"path": "provider.o", "sha256": sha256(data).hexdigest()}
            compiler = str(self.clang)
            driver = f'clang version 22\n "{compiler}" "-cc1" "-emit-obj" "-o" "unit.o" "-x" "c" "-"'
            if serial: driver += "\nConfiguration file: local.cfg"
            emitter = SimpleNamespace(
                _native_simd=True, _explicit_native_simd=False, _native_vectors_emitted=False,
                native_lines=None, watch_stack=False, provider_enabled=False, file_threads=0,
                native_objects=native_build.NativeObjectSummary((compiler,), {str(obj): native_build.digest_file(obj)}, 1),
                native_tool={"driver": driver, "binary": native_build.digest_file(self.clang)},
                native_linking=f' "{self.ld}" "-o" "a.out" "unit.o"')
            gate = threading.Barrier(2, timeout=5)
            finished = threading.Event()

            def trace(command, **options):
                if serial:
                    self.assertTrue(finished.is_set())
                else:
                    gate.wait()
                if "trace" in failed: raise ValueError("trace failed")
                return SimpleNamespace(stderr=f' "{self.ld}" "-shared"')

            def link(command, **options):
                if not serial: gate.wait()
                Path(command[-1]).write_bytes(provider.read_bytes())
                if "link" in failed: raise subprocess.CalledProcessError(1, command)
                finished.set()

            read = native_build.digest_file

            def digest(path):
                if Path(path) == self.ld:
                    self.assertTrue(finished.is_set(), "linker must be read after linking")
                return read(path)

            with (patch.object(native_build, "build_objects", return_value=[obj]),
                  patch.object(native_build, "digest_file", digest),
                  patch.object(native_build, "run", side_effect=trace) as probe,
                  patch.object(backend.compiler_process, "run", side_effect=link) as invoke):
                paths = backend._build_native(emitter, "", {"__run": {}}, compiler, stage, "native",
                                              False, [compiler, str(stage / "module.c")], artifact,
                                              self.out, "none", [provider], [info], None, (), None)
            self.assertEqual(invoke.call_count, 1)
            self.assertEqual(probe.call_count, 1)
            self.assertEqual(probe.call_args.args[0], [*invoke.call_args.args[0], "-###"])
            receipt = json.loads((stage / "module.native.json").read_text())
            self.assertEqual(receipt["linker"]["binary"], native_build.digest_file(self.ld))
            self.assertEqual(receipt["foreign_objects"], [info])
            self.assertEqual(receipt["commands"], [invoke.call_args.args[0]])
            watch_shared.install(paths, self.out, {})
            return receipt["key"]

    def test_foreign_edits_and_serial_config_use_the_exact_driver_command(self):
        for artifact, filename in (("exe", "program"), ("shared", "module.so")):
            key = self.save(b"old", artifact=artifact)
            self.assertEqual(self.save(b"old", artifact=artifact), key)
            self.assertNotEqual(self.save(b"new", artifact=artifact), key)
            self.assertEqual((self.out / filename).read_bytes(), b"new")
            self.save(b"serial", serial=True, artifact=artifact)

    def test_same_stamp_linker_replacement_is_observed_on_next_save(self):
        key = self.save(b"old")
        stamp = self.ld.stat()
        self.ld.write_bytes(b"\x7fELFsecond")
        os.utime(self.ld, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertNotEqual(self.save(b"old"), key)

    def test_link_failure_precedes_probe_failure_and_neither_publishes(self):
        self.save(b"old")
        before = {path: path.read_bytes() for path in self.out.iterdir()}
        for failed, error in ((("trace",), ValueError), (("link", "trace"), subprocess.CalledProcessError)):
            with self.assertRaises(error):
                self.save(b"failed", failed=failed)
            self.assertEqual({path: path.read_bytes() for path in self.out.iterdir()}, before)
        self.save(b"repaired")
        self.assertEqual((self.out / "module.so").read_bytes(), b"repaired")

    def test_failed_install_restores_prior_foreign_receipt(self):
        self.save(b"old")
        before = {path: path.read_bytes() for path in self.out.iterdir()}
        replace = Path.replace

        def fail(path, target):
            if path.name == "module.so": raise OSError("install failed")
            return replace(path, target)

        with patch.object(Path, "replace", fail), self.assertRaisesRegex(OSError, "install failed"):
            self.save(b"new")
        self.assertEqual({path: path.read_bytes() for path in self.out.iterdir()}, before)
