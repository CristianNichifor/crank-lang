"""--memory-limit: one live-heap-byte bound with identical outcomes on every backend."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c import c_concurrent
from crank_lang.backends.c.c_memory_limit import EDITS, apply_memory_limit
from crank_lang.backends.shared.resource_profile import memory_limit_pages, parse_memory_limit, resolve_wasm_memory_pages, static_pages

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
BACKENDS = ["interpreter"]
if shutil.which("clang"):
    BACKENDS.append("native")
if shutil.which("node"):
    if "native" in BACKENDS:
        BACKENDS.append("wasm")
    BACKENDS.append("direct-wasm")

# (fixture, limit) -> output; each fixture runs below, at and above its exact limit.
EXPECTED = {
    # 4080 + 16 live bytes.
    ("memory-limit.crk", "4095"): ["allocation failed", "again -1"],
    ("memory-limit.crk", "4096"): ["sum 8", "again 8"],
    ("memory-limit.crk", "4KiB"): ["sum 8", "again 8"],
    ("memory-limit.crk", "4097"): ["sum 8", "again 8"],
    ("memory-limit.crk", None): ["sum 8", "again 8"],
    # Growth peaks at 2000 + 80 + 1600 while the old slab is still live; a
    # reused larger free block is charged its request, not its capacity.
    ("memory-limit-growth.crk", "3679"): ["grow -1"],
    ("memory-limit-growth.crk", "3680"): ["grow 2000"],
    ("memory-limit-growth.crk", "3681"): ["grow 2000"],
    # Heap-backed arena budget 5000 rounds to 5008.
    ("memory-limit-arena.crk", "5007"): ["arena -1"],
    ("memory-limit-arena.crk", "5008"): ["arena 1"],
    ("memory-limit-arena.crk", "5009"): ["arena 1"],
    # Live 1008 + 1008 + 1504 after the middle 1008-byte block moves out; d
    # cannot fit that hole, but only live bytes count.
    ("memory-limit-fragment.crk", "3519"): ["allocation failed", "again -1"],
    ("memory-limit-fragment.crk", "3520"): ["fragment 1008", "again 1008"],
    ("memory-limit-fragment.crk", "3521"): ["fragment 1008", "again 1008"],
    # Source and clone are live together: 3008 + 3008.
    ("memory-limit-clone.crk", "6015"): ["allocation failed", "again -1"],
    ("memory-limit-clone.crk", "6016"): ["clone 10", "again 10"],
    ("memory-limit-clone.crk", "6017"): ["clone 10", "again 10"],
    # 1008 + 1008 + 800 earlier owners, then 2000; a failure at the last or
    # the second try must release what was already acquired.
    ("memory-limit-cleanup.crk", "1500"): ["allocation failed", "again -1"],
    ("memory-limit-cleanup.crk", "4815"): ["allocation failed", "again -1"],
    ("memory-limit-cleanup.crk", "4816"): ["gather 1005", "again 1005"],
    ("memory-limit-cleanup.crk", "4817"): ["gather 1005", "again 1005"],
}


# read_stdin follows the compiled slab schedule: a 4096-byte first slab,
# doubled while the old one is still live, so 5000 bytes peak at 4096 + 8192.
STDIN_EXPECTED = {
    (b"abcdefghij", "4095"): ["read -1"],
    (b"abcdefghij", "4096"): ["read 10"],
    # Windows text mode would collapse CRLF and stop at Ctrl-Z.
    (b"a\r\nb\x1ac", "4096"): ["read 6"],
    (b"", "4095"): ["read -1"],
    (b"", "4096"): ["read 0"],
    (b"\0" * 5000, "12287"): ["read -1"],
    (b"\0" * 5000, "12288"): ["read 5000"],
}


def run(fixture, backend, limit, stdin=b""):
    command = [sys.executable, str(ROOT / "crank"), "run", str(FIXTURES / fixture), "--backend", backend]
    if limit is not None:
        command += ["--memory-limit", limit]
    # Let the CLI resolve the native executable (program.exe on Windows).
    # Inherit a binary file rather than filling a pipe before an intentional
    # low-memory refusal that may consume only part of the input.
    with tempfile.TemporaryFile(mode="w+b") as stream:
        stream.write(stdin)
        stream.seek(0)
        result = subprocess.run(command, capture_output=True, stdin=stream, timeout=120, cwd=ROOT)
    if result.returncode:
        raise AssertionError(f"{backend} exited {result.returncode}: {result.stderr.decode(errors='replace')}")
    return result.stdout.decode().splitlines()


class MemoryLimitParse(unittest.TestCase):
    def test_units(self):
        self.assertEqual(parse_memory_limit("4096"), 4096)
        self.assertEqual(parse_memory_limit("64MiB"), 64 << 20)
        self.assertEqual(parse_memory_limit("2KB"), 2000)
        self.assertEqual(parse_memory_limit("1GiB"), 1 << 30)

    def test_rejects(self):
        for text in ("", "0", "-1", "1.5MiB", "64mib", "MiB", "16EiB"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_memory_limit(text)


class MemoryLimitDifferential(unittest.TestCase):
    def test_at_below_above_on_every_backend(self):
        for (fixture, limit), expected in EXPECTED.items():
            for backend in BACKENDS:
                with self.subTest(fixture=fixture, limit=limit, backend=backend):
                    self.assertEqual(run(fixture, backend, limit), expected)

    def test_read_stdin_charges_alike_on_every_backend(self):
        for (data, limit), expected in STDIN_EXPECTED.items():
            for backend in BACKENDS:
                with self.subTest(size=len(data), limit=limit, backend=backend):
                    self.assertEqual(run("memory-limit-stdin.crk", backend, limit, data), expected)


class MemoryLimitRuntimeText(unittest.TestCase):
    def test_each_edit_finds_its_place(self):
        plain = {name: (ROOT / "runtime/c" / name).read_text() for name in EDITS}
        limited = {name: apply_memory_limit(name, text) for name, text in plain.items()}
        for limit, headers in ((False, plain), (True, limited)):
            with self.subTest(limit=limit):
                c_concurrent.concurrent_runtime(headers["c_runtime.h"], limit)
                arena = c_concurrent.concurrent_arena_runtime(headers["c_arena_runtime.h"], limit)
                # A library reserves the bytes before malloc, so a refusal gives them back.
                refund = ("    block=malloc((size_t)(16+bytes));\n"
                          "    if (!block) { UNI_MEMORY_REFUND(bytes); return 0; }\n")
                self.assertEqual(arena.count(refund), int(limit))


class MemoryLimitWasmPages(unittest.TestCase):
    def test_formula(self):
        self.assertEqual(memory_limit_pages(1, 2), 3)
        self.assertEqual(memory_limit_pages(32 << 10, 2), 3)
        self.assertEqual(memory_limit_pages((32 << 10) + 1, 2), 4)
        self.assertEqual(memory_limit_pages(1 << 20, 2), 34)
        self.assertEqual(memory_limit_pages(1 << 20, 5), 37)
        self.assertEqual(memory_limit_pages(4 << 30, 2), 65536)
        self.assertEqual(static_pages(65536), 1)
        self.assertEqual(static_pages(65537), 2)

    def test_resolve(self):
        self.assertEqual(resolve_wasm_memory_pages(7, None, "wasm"), 7)
        self.assertIsNone(resolve_wasm_memory_pages(None, 1 << 20, "wasm"))
        with self.assertRaises(ValueError):
            resolve_wasm_memory_pages(7, 1 << 20, "wasm")

    def build(self, *options, source=FIXTURES / "memory-limit.crk", backend="direct"):
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source),
                                     "--target", "wasm", "--wasm-backend", backend, "-o", folder, *options],
                                    capture_output=True, text=True, timeout=120, cwd=ROOT)
            memory = Path(folder) / "module.memory.json"
            return result, json.loads(memory.read_text()) if memory.exists() else None

    def test_derived_pages_are_recorded(self):
        result, memory = self.build("--memory-limit", "1MiB")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((memory["initial_pages"], memory["max_pages"]), (34, 34))

    def test_static_data_past_one_page_is_provisioned(self):
        # 200 KB of string data sits above the 64 KiB stack: four static pages.
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "static.crk"
            source.write_text('fn main() {\n    print("' + "x" * 200_000 + '".len)\n}\n')
            backends = ["direct"] + (["clang"] if shutil.which("clang") else [])
            for backend in backends:
                with self.subTest(backend=backend):
                    result, memory = self.build("--memory-limit", "64KiB", source=source, backend=backend)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertGreaterEqual(memory["initial_pages"], 4 + 2)
                    self.assertEqual(memory["initial_pages"], memory["max_pages"])

    def test_page_option_is_deprecated(self):
        result, memory = self.build("--wasm-memory-pages", "4")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--wasm-memory-pages is deprecated", result.stderr)
        self.assertEqual((memory["initial_pages"], memory["max_pages"]), (4, 4))

    def test_combining_both_is_a_usage_error(self):
        result, _ = self.build("--wasm-memory-pages", "4", "--memory-limit", "1MiB")
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot be combined", result.stderr)


if __name__ == "__main__":
    unittest.main()
