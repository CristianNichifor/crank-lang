"""Independent digest oracle and allocation-free read-graph checks."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import os
import shutil
import subprocess
import unittest
from unittest.mock import patch

from crank_lang.semantics.allocator_effects import require_allocation_free_effects
from crank_lang.backends.c.backend import CBackend, build
from crank_lang.backends.c.native_build import COFF, host_target
from native_fixture import workload_results
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import expression_children
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'benchmarks/borrowing/main.crk'


def expected_digest(rounds):
    """Independent byte-level fixture/oracle; no compiler or map implementation."""
    labels = [b'parcel' + bytes((97 + i // 26, 97 + i % 26)) for i in range(64)]
    keys = [b'k' + bytes((97 + i // 26, 97 + i % 26)) + b'x' for i in range(64)]
    digest = 17
    for iteration in range(rounds):
        first = (iteration * 17 + 3) % 64
        second = (first + 11) % 64
        values = [first, *labels[first], second, *labels[second], *keys[first]]
        if iteration % 16 == 0:
            for i, label in enumerate(labels):
                values.extend((i, *label))
        for value in values:
            digest = (digest * 131 + value) % 2147483647
    return digest


class BorrowingWorkloadTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    @classmethod
    def setUpClass(cls):
        cls.ir = checked(SOURCE)

    def test_read_phase_has_no_allocator_effect_or_allocating_intrinsic(self):
        # Unchanged live-count alone cannot detect a balanced heap alloc/free.
        # Independently inspect the complete reachable concrete read call graph.
        pending, seen, intrinsics = ['read_phase'], set(), set()
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            function = self.ir.functions[name]
            require_allocation_free_effects(function.attrs.get('allocator_effects'), function=name)
            nodes = list(function.children)
            while nodes:
                node = nodes.pop()
                if node.kind == 'call':
                    callee, _ = self.ir.call_parts(node)
                    if callee in self.ir.functions:
                        pending.append(callee)
                    else:
                        intrinsics.add(callee)
                nodes.extend(expression_children(node))
                for key in ('body', 'else'):
                    nodes.extend(node.attrs.get(key, ()))
        # Key hashing adds only pure integer intrinsics; nothing may allocate.
        self.assertEqual(intrinsics, {'view', 'fail', 'load_little_endian',
                                      'int.wrapping_add', 'int.wrapping_mul', 'int.wrapping_sub'})
        self.assertGreater(len(seen), 5)

    def test_read_phase_proof_rejects_unrecognized_summary_fields(self):
        function = self.ir.functions['read_phase']
        for field in ('unknown_foreign', 'unknown_native_provider', 'future_effect'):
            effect = {**function.attrs['allocator_effects'], field: False}
            with self.subTest(field=field), patch.dict(function.attrs, allocator_effects=effect):
                with self.assertRaisesRegex(ValueError, 'read_phase'):
                    self.test_read_phase_has_no_allocator_effect_or_allocating_intrinsic()

    def test_small_and_boundary_rounds_match_oracle_across_four_engines(self):
        cases = [('verify', [n]) for n in (0, 1, 12, 17, 65)]
        cases.extend([('probe', []), ('control', [0]), ('control', [65]), ('benchmark', [1]), ('verify_clone', [0]), ('verify_clone', [17]), ('clone_benchmark', [1])])
        expected = [expected_digest(n) for n in (0, 1, 12, 17, 65, 12)] + [8447, 8447, expected_digest(1), expected_digest(0), expected_digest(17), expected_digest(1)]
        vm = Interpreter(self.ir, limit=12000000)
        for (name, args), digest in zip(cases, expected):
            vm.steps = 0
            bindings = {'rounds': Cell(args[0])} if args else {}
            with redirect_stdout(StringIO()):
                result = vm.invoke(self.ir.functions[name], bindings)
            self.assertEqual(result, digest)
            self.assertEqual(vm.live, 0)
        with tempfile.TemporaryDirectory() as directory:
            build(self.ir, directory, target='native', optimize=True)
            self.assertEqual(workload_results(directory, cases), expected)
        for engine in ('direct', 'clang'):
            with tempfile.TemporaryDirectory() as directory:
                if engine == 'direct':
                    build_direct(self.ir, directory, wasm_memory_pages=32)
                else:
                    build(self.ir, directory, target='wasm', optimize=True, wasm_memory_pages=32)
                self.assertEqual(self.execute(Path(directory), cases),
                                 [{'value': str(value)} for value in expected])

    def test_clone_control_performs_expected_default_heap_copies(self):
        class CountingInterpreter(Interpreter):
            copies = 0
            def call(self, node):
                name, _ = self.checker.call_parts(node)
                if name == 'buffer': self.copies += 1
                return super().call(node)
        for name, count in [('verify', 0), ('verify_clone', 3 * 17 + 64 * 2)]:
            vm = CountingInterpreter(self.ir, limit=12000000)
            result = vm.invoke(self.ir.functions[name], {'rounds': Cell(17)})
            self.assertEqual(result, expected_digest(17))
            self.assertEqual(vm.copies, count)
            self.assertEqual(vm.live, 0)
        effects = self.ir.functions['read_phase_clone'].attrs['allocator_effects']
        self.assertEqual([a['kind'] for a in effects['allocates_from']], ['system'])

    def test_native_sanitizers_cover_borrowed_and_cloning_cleanup(self):
        source, manifest = CBackend(self.ir).generate()
        shared = manifest['verify']['symbol']
        copied = manifest['verify_clone']['symbol']
        control = manifest['control']['symbol']
        driver = (f"\n#undef main\nint main(void) {{ for(int i=0;i<3;i++) {{ "
                  f"if({shared}(17)!={expected_digest(17)}ULL) return 1; "
                  f"if({copied}(17)!={expected_digest(17)}ULL) return 2; "
                  f"if({control}(17)!=8447ULL) return 3; }} return 0; }}\n")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path/'probe.c').write_text('#define main unused_workload_main\n'+source+driver)
            target = host_target()
            program = path / target.program_name
            command = [shutil.which('clang'), '-std=c11', '-O1', '-g',
                       '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                       *target.link_options(), *target.math_library(), '-o', program]
            if target == COFF:
                # The LLVM distribution can omit compiler-rt. Probe the tools
                # independently so a broken generated program still fails.
                probe = subprocess.run([*command, '-x', 'c', '-'], input=b'int main(void) { return 0; }',
                                       capture_output=True, timeout=60)
                if probe.returncode:
                    self.skipTest('Windows Clang cannot link ASan and UBSan: ' + probe.stderr.decode(errors='replace'))
                if subprocess.run([program], capture_output=True, timeout=30).returncode == 0xC0000135:
                    self.skipTest('Windows sanitizer runtime DLL missing')
            subprocess.run([*command, path/'probe.c'], check=True, capture_output=True, timeout=60)
            result = subprocess.run([program], capture_output=True, timeout=30,
                                    env={**os.environ, 'ASAN_OPTIONS':'detect_leaks=0:halt_on_error=1',
                                         'UBSAN_OPTIONS':'halt_on_error=1'})
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertEqual(result.stderr, b'')
            self.assertEqual(result.stdout, b'BORROW_BEGIN\nBORROW_END\n'*3)

    def test_marker_protocol_surrounds_one_read_phase_and_preserves_checksum(self):
        vm = Interpreter(self.ir, limit=12000000)
        output = StringIO()
        with redirect_stdout(output):
            result = vm.invoke(self.ir.functions['benchmark'], {'rounds': Cell(1)})
        self.assertEqual(result, expected_digest(1))
        self.assertEqual(output.getvalue(), 'BORROW_BEGIN\nBORROW_END\n')
        self.assertEqual(vm.live, 0)


if __name__ == '__main__':
    unittest.main()
