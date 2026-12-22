"""A difference whose first operand only grows from its second drops its check on every backend alike."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.frontend.frontend import compile_source  # noqa: E402
from crank_lang.ir.monotone_offsets import monotone_offsets  # noqa: E402

SOURCE = """module tests.monotone_offsets
import "core:io"

error Error { include io.Error, Long = "long" }

fn word(byte: u8) -> bool { return byte >= 97 and byte <= 122 }

// The scanner shape: pos starts at start and only grows.
fn scan(data: []u8, from: usize) -> usize {
    let start = from
    mut pos = start
    while pos < data.len and word(data[pos]) { pos += 1 }
    return pos - start
}

// The base copies the counter after earlier growth.
fn copied(data: []u8) -> Error!usize {
    mut pos: usize = 0
    if data.len > 0 and data[0] == 45 { pos += 1 }
    let start = pos
    while pos < data.len and word(data[pos]) {
        if pos - start == 4 { fail Error.Long }
        pos += 1
    }
    return pos - start
}

// A plain assignment may lower the counter: the check stays.
fn reset(data: []u8) -> usize {
    let start: usize = 1
    mut pos = start
    while pos < data.len and word(data[pos]) { pos += 1 }
    if pos > 3 { pos = 0 }
    return pos - start
}

// So may a subtraction.
fn backward(data: []u8) -> usize {
    let start: usize = 0
    mut pos = start
    while pos < data.len and word(data[pos]) { pos += 1 }
    if pos > 0 { pos -= 1 }
    return pos - start
}

fn bump(n: mut usize) { n += 1 }

// A lent counter may change in the callee: the check stays.
fn lent(data: []u8) -> usize {
    let start = data.len
    mut pos = start
    bump(mut pos)
    return pos - start
}

// A signed counter can grow by a negative step: the check stays.
fn signed(data: []u8) -> i64 {
    let start: i64 = 0
    mut pos = start
    pos += (data.len as i64) - 9
    return pos - start
}

// The other order may underflow: its check stays.
fn reversed(data: []u8) -> usize {
    let start: usize = 0
    mut pos = start
    while pos < data.len and word(data[pos]) { pos += 1 }
    return start - pos
}

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    with IO = stdio(host) {
        let input = try io.read_all(mut heap)
        print(scan(input, 0), reset(input), backward(input), lent(input), signed(input))
        print(try copied(input))
        print(reversed(input))
    }
    return
}
"""
PROVEN = {'scan': 1, 'copied': 2}
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')
CHECKED_SUB = re.compile(r'= uni_checked_usize_sub\(')


def lowered(source=SOURCE):
    from crank_lang.ir.ir import lower
    _, _, checker, diagnostics = compile_source(source)
    assert not diagnostics, diagnostics
    return lower(checker)


class MonotoneOffsetAnalysisTests(unittest.TestCase):
    def test_only_growing_counters_are_proven(self):
        ir = lowered()
        found = {name: len(monotone_offsets(fn)) for name, fn in ir.functions.items()}
        self.assertEqual(found, {name: PROVEN.get(name, 0) for name in found})

    def test_verify_replays_counter_history_before_omitting_subtraction(self):
        from crank_lang.backends.c import backend
        from crank_lang.backends.direct_wasm import direct_wasm
        from crank_lang.ir.ir_verify import IRInvariantError
        from crank_lang.ir.pass_verify import nodes, verification

        for module, emitter, producer in (
                (backend, backend.CBackend, "monotone_offsets"),
                (direct_wasm, direct_wasm.DirectWasmBackend, "module_monotone_offsets")):
            expected = emitter(lowered()).generate()
            with verification(module.__name__):
                self.assertEqual(expected, emitter(lowered()).generate())
                for name in ("reset", "backward", "lent", "signed", "reversed"):
                    with self.subTest(target=module.__name__, function=name):
                        ir = lowered()

                        def forge(subject):
                            fn = subject.get(name) if isinstance(subject, dict) else subject
                            if fn is None or fn.value != name:
                                return set()
                            statement = next(n for n in nodes(fn.children) if n.kind == "return")
                            return {id(statement.children[0])}

                        with mock.patch.object(module, producer, forge):
                            with self.assertRaisesRegex(IRInvariantError, "monotone offset.*" + name):
                                emitter(ir).generate()

    def test_a_mutable_base_proves_nothing(self):
        ir = lowered(SOURCE.replace('    let start = from\n', '    mut start = from\n'))
        self.assertFalse(monotone_offsets(ir.functions['scan']))


@unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'Clang and Node are required')
class MonotoneOffsetBackendTests(unittest.TestCase):
    def test_every_backend_gives_the_same_results_and_faults(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'offsets.crk')
            source.write_text(SOURCE)
            # "": reversed is 0 - 0; "abc": reversed underflows and traps; "-abcdef": copied fails.
            for data, succeeds in ((b'', True), (b'abc', False), (b'-abcdef', False)):
                outputs = set()
                for backend in BACKENDS:
                    with self.subTest(data=data, backend=backend):
                        run = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', str(source),
                                              '--backend', backend], input=data, capture_output=True, timeout=180)
                        self.assertEqual(run.returncode == 0, succeeds, run.stderr)
                        outputs.add((run.returncode == 0, run.stdout))
                self.assertEqual(len(outputs), 1, outputs)

    def test_native_emits_the_proven_differences_unchecked(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'offsets.crk')
            source.write_text(SOURCE)
            out = Path(tmp, 'native')
            subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '--target', 'native',
                            '--release', '-o', str(out)], check=True, capture_output=True, timeout=180)
            emitted = (out / 'module.c').read_text()
            # reset, backward (and its -=), lent and reversed keep theirs.
            self.assertEqual(len(CHECKED_SUB.findall(emitted)), 5)
            # Each proven difference tells Clang what its check did.
            self.assertEqual(len(re.findall(r'UNI_ASSUME\(u_v_\d+ >= u_v_\d+\);', emitted)), 3)

    def test_direct_wasm_emits_the_proven_differences_unchecked(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build
        sizes = []
        with TemporaryDirectory() as tmp:
            for name, patch in (('proven', None), ('checked', frozenset())):
                _, _, checker, _ = compile_source(SOURCE)
                out = Path(tmp, name)
                if patch is None: build(checker, out)
                else:
                    with mock.patch('crank_lang.backends.direct_wasm.direct_wasm.module_monotone_offsets',
                                    return_value=patch):
                        build(checker, out)
                sizes.append((out / 'module.wasm').stat().st_size)
        self.assertLess(sizes[0], sizes[1])


if __name__ == '__main__':
    unittest.main()
