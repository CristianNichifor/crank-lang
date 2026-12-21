"""Differential evidence for ordinary entry and successful-return predicates."""

from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from test_native_bounds_facts import function_bodies
from tools.checks.conformance import checked, command


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "contract-predicates.crk"
CRANK = [sys.executable, ROOT / "crank"]
BACKENDS = ["interpreter"]
if shutil.which("clang"):
    BACKENDS.append("native")
if shutil.which("node"):
    if shutil.which("clang") and shutil.which("wasm-ld"):
        BACKENDS.append("wasm")
    BACKENDS.append("direct-wasm")

ENTRY = ("R010", "assert(at < bytes.len")
SUCCESS = ("R010", "assert(result > base)")
CASES = {
    "empty": ('trace("", 0, 0, 0)', ["index 0", "base 0"], ENTRY),
    "first_invalid": ('trace("AB", 2, 0, 0)', ["index 2", "base 0"], ENTRY),
    "negative_base": ('trace("AB", 0, -1, 0)', ["index 0", "base -1"], ENTRY),
    "last_valid_early_return": (
        'trace("AB", 1, 0, 3)',
        ["index 1", "base 0", "body 66", "compute", "body cleanup", "published 1", "caller cleanup"],
        None,
    ),
    "maximum_success": (
        'trace("AB", 0, 2147483646, 0)',
        ["index 0", "base 2147483646", "body 65", "fallthrough", "compute",
         "body cleanup", "published 2147483647", "caller cleanup"],
        None,
    ),
    "signed_overflow": (
        'trace("AB", 0, 2147483647, 0)',
        ["index 0", "base 2147483647", "body 65", "fallthrough", "compute"],
        ("R002", "return base + 1"),
    ),
    "early_success_violation": (
        'trace("AB", 0, 0, 2)', ["index 0", "base 0", "body 65", "body cleanup"], SUCCESS,
    ),
    "typed_error_bypasses_success_check": (
        'trace("AB", 1, 0, 1)',
        ["index 1", "base 0", "body 66", "body cleanup", "typed error", "caller cleanup"],
        None,
    ),
    "unproved_control": ('print(unguarded_byte("AB", 2))', [], ("R004", "return bytes[at]")),
}

RELEASE_WASM = """
import {readFileSync} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const guest = await instantiate(readFileSync(process.argv[2]), text => process.stdout.write(text));
try {
    process.exitCode = guest.exports.uni_run();
} catch (error) {
    if (!(error instanceof WebAssembly.RuntimeError)) throw error;
    process.exitCode = 1;
}
"""


class ContractPredicateTests(unittest.TestCase):
    def write_case(self, directory, name):
        call, _, _ = CASES[name]
        program = FIXTURE.read_text() + f"\nfn main() {{ {call} }}\n"
        source = directory / f"{name}.crk"
        source.write_text(program)
        return source

    def test_entry_body_cleanup_and_success_trace_on_each_backend(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            for name, (_, output, fault) in CASES.items():
                source = self.write_case(directory, name)
                span_column = None
                if fault is not None:
                    code, marker = fault
                    snippet = source.read_text()
                    # Both byte lookups have the same return expression.
                    start = snippet.index("fn unguarded_byte") if name == "unproved_control" else 0
                    line = snippet.count("\n", 0, snippet.index(marker, start)) + 1
                    diagnostic = rf"^(?P<path>[^\r\n]+):{line}:(?P<column>\d+): error\[{code}\]"
                for backend in BACKENDS:
                    with self.subTest(case=name, backend=backend):
                        run = command([*CRANK, "run", "--backend", backend, source], cwd=directory, timeout=30)
                        self.assertEqual(run.stdout.decode().splitlines(), output, run.stderr)
                        if fault is None:
                            self.assertEqual(run.returncode, 0, run.stderr)
                            continue
                        self.assertNotEqual(run.returncode, 0)
                        located = re.search(diagnostic, run.stderr.decode(), re.MULTILINE)
                        self.assertIsNotNone(located, run.stderr)
                        # Windows may spell the temp directory with an 8.3
                        # alias while the compiler reports its resolved path.
                        self.assertTrue(source.samefile(located["path"]), run.stderr)
                        if span_column is None:
                            span_column = located["column"]
                        self.assertEqual(located["column"], span_column, run.stderr)

    def test_release_preserves_entry_and_success_traps(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            for name in ("first_invalid", "early_success_violation"):
                source = self.write_case(directory, name)
                for backend in BACKENDS[1:]:
                    with self.subTest(case=name, backend=backend):
                        output = directory / f"{name}-{backend}"
                        flags = ["--target", "native"] if backend == "native" else ["--target", "wasm"]
                        if backend == "direct-wasm":
                            flags += ["--wasm-backend", "direct"]
                        build = command([*CRANK, "build", "--release", *flags, "-o", output, source],
                                        cwd=directory, timeout=30)
                        self.assertEqual(build.returncode, 0, build.stderr)
                        executable = [output / ("program.exe" if sys.platform == "win32" else "program")]
                        if backend != "native":
                            runtime = (ROOT / "runtime" / "js" / "wasm-runtime.mjs").as_uri()
                            executable = ["node", "--input-type=module", "-e", RELEASE_WASM,
                                          runtime, output / "module.wasm"]
                        run = command(executable, cwd=directory, timeout=30)
                        self.assertNotEqual(run.returncode, 0)
                        self.assertEqual(run.stdout.decode().splitlines(), CASES[name][1], run.stderr)

    def test_ordinary_entry_guard_elides_the_check_on_both_emitters(self):
        fixture = ROOT / "tests" / "pass" / "stable-length-guards.crk"
        text = fixture.read_text().split('test "')[0]
        check = "    if into.len < limit { return false }\n"
        self.assertIn(check, text)
        index_trap = MemoryEmitter.index_trap
        checks = []

        def observe(emitter, node):
            if emitter.fn.value == "copy_checked":
                checks.append(node)
            return index_trap(emitter, node)

        with TemporaryDirectory() as folder, patch.object(MemoryEmitter, "index_trap", observe):
            path = Path(folder) / "copy.crk"
            for guard in (True, False):
                with self.subTest(guard=guard):
                    path.write_text(text if guard else text.replace(check, "", 1))
                    ir = checked(path)
                    checks.clear()
                    DirectWasmBackend(ir).generate()
                    emitted, _ = CBackend(ir).generate()
                    body = function_bodies(emitted, ("copy_checked",))["copy_checked"]
                    self.assertEqual(len(checks), int(not guard))
                    self.assertEqual(body.count("uni_index("), int(not guard))
