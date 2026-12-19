"""A read-only checkpoint accepts binary values and rejects invalid input before output."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from applications.kv.oracle import MAGIC, record, store
from crank_lang.backends.c.native_build import host_target

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "applications/kv"


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class CheckpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.folder = Path(scratch.name)
        crank = [sys.executable, ROOT / "crank"]
        source = APP / "export.crk"
        cls.commands = {"interpreter": [*crank, "run", "--backend", "interpreter", source]}
        for backend in ("native", "clang", "direct"):
            out = cls.folder / backend
            options = ["--target", "native"] if backend == "native" else ["--target", "wasm", "--wasm-backend", backend]
            subprocess.run([*crank, "build", source, *options, "-o", out], check=True, cwd=ROOT,
                           stdout=subprocess.DEVNULL, timeout=120)
            cls.commands[backend] = ([out / host_target().program_name] if backend == "native" else
                                     ["node", ROOT / "runtime/js/wasm-call.mjs", out, "__run"])

    def export(self, backend, data, status=0):
        result = subprocess.run(self.commands[backend], input=data, capture_output=True, cwd=self.folder, timeout=60)
        self.assertEqual(result.returncode, status, result.stderr)
        if status:
            self.assertIn(b"kv-export: ", result.stderr)
            self.assertEqual(result.stdout, b"")
        return result.stdout

    def test_binary_round_trip_order_and_reinsert(self):
        key = "桜".encode()
        before = store({key: b"old", b"dead": b"unused", b"a": b"before"})
        before += record(b"dead", deleted=True) + record(b"a", deleted=True)
        value = b"\x00\r\n\xff\x1a"
        before += record(key, value) + record(b"a")
        expected = store({b"a": b"", key: value})
        for backend in self.commands:
            with self.subTest(backend=backend):
                checkpoint = self.export(backend, before)
                self.assertEqual(checkpoint, expected)
                self.assertEqual(self.export(backend, checkpoint), checkpoint)

    def test_damage_after_valid_record_cannot_emit_a_prefix(self):
        good = store({b"x": b"ok"})
        broken = record(b"y", b"value")[:-1] + b"!"
        for backend in self.commands:
            with self.subTest(backend=backend):
                self.export(backend, good + broken, 2)

    def test_strict_checkpoint_and_empty_stores(self):
        self.assertEqual(self.export("native", MAGIC), MAGIC)
        good = store({b"a": b"kept"})
        self.assertEqual(self.export("native", good + record(b"a", deleted=True)), MAGIC)
        for data in (b"", b"bad", good + bytes(32), good + record(b"a", b"new")[:-1],
                     good + record(b"a b"), good + record(b"\xff", deleted=True),
                     good + record(b"a", b"unexpected", deleted=True)):
            with self.subTest(data=data):
                self.export("native", data, 2)
