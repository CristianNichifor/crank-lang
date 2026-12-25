"""Documentation verification across mixed modules and release artifacts."""

import base64
from functools import partial
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.shared.wasm_reader import WasmReader
from crank_lang.frontend.modules import ModuleLoader, ParseCache, compile_path
from crank_lang.tooling import doc_tests, item_docs
from tools.checks.conformance import command


ROOT = Path(__file__).resolve().parents[1]
CRANK = [sys.executable, ROOT / "crank"]
OBJCOPY = shutil.which("llvm-objcopy") or shutil.which("objcopy")
ENTRY = '''import prices.{Ticket, LIMIT, quote}

/// A [Ticket.cents] price uses {LIMIT}.
///
/// ```crk test
/// import prices.{quote}
/// fn main() { print(quote(5)) } // output: 12
/// ```
fn main() { print(quote(5)) }
'''
PRICES = '''import settings.{BASE}

pub const LIMIT: i32 = BASE + 1
pub type Ticket { cents: i32 }

/// Add the configured {LIMIT} to a price.
///
/// ```crk test no-run
/// import settings.{BASE}
/// fn main() { assert(BASE < 0) }
/// ```
pub fn quote(amount: i32) -> i32 { return amount + LIMIT }
'''
SETTINGS = "// An ordinary comment with [missing] and {UNKNOWN}.\npub const BASE: i32 = 6\n"


def wasm_executable(wasm):
    """Drop source-position custom sections and retain all standard sections."""
    reader = WasmReader(wasm)
    executable = bytearray(reader.take(8))
    while reader:
        start = reader.pos
        kind = reader.byte()
        payload = reader.take(reader.leb())
        if kind == 0:
            custom = WasmReader(payload)
            name = bytes(custom.take(custom.leb()))
            if name in {b"crank.lines", b"crank.places"} or name.startswith(b".debug_"):
                continue
        executable.extend(reader.data[start:reader.pos])
    return bytes(executable)


class MixedModuleDocsTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.entry = self.source / "main.crk"
        self.prices = self.source / "prices.crk"
        self.settings = self.source / "settings.crk"
        self.entry.write_text(ENTRY, encoding="utf-8")
        self.prices.write_text(PRICES, encoding="utf-8")
        self.settings.write_text(SETTINGS, encoding="utf-8")

    def test_strict_report_rechecks_changed_imports_with_warm_parse_cache(self):
        from crank import evaluate

        cache = ParseCache()
        compile_cached = partial(compile_path, parse_cache=cache)
        _, _, diagnostics, _ = compile_cached(self.entry)
        self.assertEqual(diagnostics, [])

        def report():
            fresh, warm = [], []
            fresh_status = doc_tests.run([self.entry], evaluate, compile_path, fresh.append,
                                         check_items=True, as_json=True)
            with patch.object(item_docs, "ModuleLoader", partial(ModuleLoader, parse_cache=cache)):
                warm_status = doc_tests.run([self.entry], evaluate, compile_cached, warm.append,
                                            check_items=True, as_json=True)
            self.assertEqual(warm_status, fresh_status)
            fresh_result, = map(json.loads, fresh)
            warm_result, = map(json.loads, warm)
            self.assertEqual(warm_result, fresh_result)
            return warm_result

        hits = cache.hits
        initial = report()
        self.assertTrue(initial["ok"], initial)
        self.assertGreaterEqual(cache.hits - hits, 2)  # Both imported parses were warm.
        item, = initial["items"]
        link, constant = item["mentions"]
        self.assertEqual((link["symbol"], constant["rendered"]), ("Ticket.cents", "7"))
        example, = initial["examples"]

        # A same-size edit with the old timestamp still invalidates the
        # transitive import. The example must see the new constant too.
        stamp = self.settings.stat()
        self.settings.write_text(SETTINGS.replace("= 6", "= 7"), encoding="utf-8")
        os.utime(self.settings, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        changed = report()
        self.assertEqual(changed["diagnostics"], [])
        self.assertEqual(changed["items"][0]["mentions"][1]["rendered"], "8")
        self.assertIn("--- printed\n13", changed["examples"][0]["reason"])
        self.assertEqual(changed["examples"][0]["id"], example["id"])

        self.prices.write_text(PRICES.replace("cents", "amount"), encoding="utf-8")
        stale = report()
        fault, = stale["diagnostics"]
        self.assertEqual((fault["code"], fault["byte_offset"]), ("E821", self.entry.read_bytes().index(b"[Ticket.cents]")))
        # Ordinary check still accepts the same source with an invalid doc link.
        ordinary = command([*CRANK, "check", self.entry], cwd=self.root)
        self.assertEqual(ordinary.returncode, 0, ordinary.stderr)

        self.entry.write_text(ENTRY.replace("Ticket.cents", "Ticket.amount").replace("output: 12", "output: 13"),
                              encoding="utf-8")
        repaired = report()
        self.assertTrue(repaired["ok"], repaired)
        self.assertEqual(repaired["examples"][0]["id"], example["id"])
        self.assertEqual(repaired["items"][0]["mentions"][0]["symbol"], "Ticket.amount")

    def build(self, label, backend):
        output = self.root / label / backend
        target = "native" if backend == "native" else "wasm"
        flags = ["--native-artifact", "exe", "--native-lto", "none"] if target == "native" else ["--wasm-backend", backend]
        result = command([*CRANK, "build", "--release", "--target", target, *flags, "-o", output, self.entry],
                         cwd=self.root, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return output / ("program" if target == "native" else "module.wasm")

    def release_artifact(self, label, backend, expected):
        path = self.build(label, backend)
        if backend == "native":
            run = command([path], cwd=self.root)
            self.assertEqual(run.returncode, 0, run.stderr)
            actual = run.stdout
            stripped = path.with_name("normalized")
            # Keep the linked program, including executable code, data,
            # relocations and imports. Exclude DWARF and build identity.
            result = command([OBJCOPY, "--strip-debug", "--remove-section=.note.gnu.build-id", path, stripped])
            self.assertEqual(result.returncode, 0, result.stderr)
            artifact = stripped.read_bytes()
        else:
            run = command(["node", ROOT / "tools/bench/benchmark_programs_wasm.mjs", path])
            self.assertEqual(run.returncode, 0, run.stderr)
            report = json.loads(run.stdout)
            self.assertEqual(report["status"], 0)
            actual = base64.b64decode(report["stdout_base64"])
            artifact = wasm_executable(path.read_bytes())
        self.assertEqual(actual, expected)
        return artifact

    def assert_prose_identity(self, backends, *, docs_backend):
        before = {backend: self.release_artifact("before", backend, b"12\n") for backend in backends}
        self.entry.write_text(ENTRY.replace("/// A ", "/// Rewritten café prose.\n///\n/// A "), encoding="utf-8")
        self.prices.write_text(PRICES.replace("/// Add", "/// More detail about quoted amounts.\n/// Add"), encoding="utf-8")
        self.settings.write_text(SETTINGS.replace("// An ordinary", "// More ordinary prose.\n// An ordinary"),
                                 encoding="utf-8")
        strict = command([*CRANK, "test", self.source, "--docs", "--check-items", "--json",
                          "--backend", docs_backend], cwd=self.root, timeout=60)
        self.assertEqual(strict.returncode, 0, strict.stdout + strict.stderr)
        report = json.loads(strict.stdout)
        self.assertEqual(report["passed"], 2)
        self.assertEqual([row["actions"] for row in report["examples"]], [["run"], ["check"]])
        for backend in backends:
            with self.subTest(backend=backend):
                self.assertEqual(self.release_artifact("prose", backend, b"12\n"), before[backend])

        # An executable edit under the same module graph must survive normalization.
        self.settings.write_text(SETTINGS.replace("= 6", "= 7"), encoding="utf-8")
        for backend in backends:
            with self.subTest(backend=backend):
                self.assertNotEqual(self.release_artifact("semantic", backend, b"13\n"), before[backend])

    @unittest.skipUnless(sys.platform.startswith("linux") and OBJCOPY and shutil.which("clang"),
                         "ELF release comparison needs Clang and objcopy")
    def test_release_native_executable_identity_after_prose_edits(self):
        self.assert_prose_identity(["native"], docs_backend="native")

    @unittest.skipUnless(shutil.which("node"), "Wasm release comparison needs Node")
    def test_release_wasm_executable_identity_after_prose_edits(self):
        backends = ["direct"]
        if shutil.which("clang") and shutil.which("wasm-ld"):
            backends.append("clang")
        self.assert_prose_identity(backends, docs_backend="all" if "clang" in backends else "direct-wasm")
