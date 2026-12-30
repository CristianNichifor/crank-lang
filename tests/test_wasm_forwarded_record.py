"""By-value forwarding from an immutable record parameter in Direct Wasm."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_code import MEMORY_COPY, decode
from crank_lang.backends.shared.wasm_binary import const
from crank_lang.frontend.frontend import compile_source
from crank_lang.ir import pass_verify
import test_wasm_binary as wasm_binary_tests


# As in log-summary, the 32-byte initial value is consumed only on a miss.
SOURCE = """
error Fault { Bad = "bad" }
type Entry { service: []u8, failed: bool, millis: u32 }
type Summary(comptime V: Type) { bad: u64, service: V }
fn parse(line: []u8) -> Fault!Entry {
    if line.len == 0 { fail Fault.Bad }
    return Entry { service: line[0..1], failed: line[0] == 120, millis: line[0] as u32 }
}
type Service { count: u64, errors: u64, total: u64, longest: u32 }
fn append(comptime V: Type, summary: mut Summary(V), value: V, place: usize) -> Fault!mut V {
    if place == 100 { fail Fault.Bad }
    summary.service = value
    return mut summary.service
}
fn get_or_add(comptime V: Type, summary: mut Summary(V), key: []u8, value: V) -> Fault!mut V {
    if key[0] == 120 { return mut summary.service }
    return try append(mut summary, move value, key[0] as usize)
}
fn add(summary: mut Summary(Service), found: Entry) -> Fault!void {
    let service = mut try get_or_add(Service, mut summary, found.service, Service {
        count: 22, errors: 0, total: 0, longest: found.millis
    })
    service.total += found.millis as u64
    service.total += found.service.len as u64
    if found.failed { service.errors += 1 }
}
fn note(summary: mut Summary(Service), why: Fault) -> Fault!void { summary.bad += 10 }
fn add_line(summary: mut Summary(Service), line: []u8) -> Fault!void {
    let found = parse(line) catch |why| { return try note(mut summary, why) }
    return add(mut summary, found)
}
export extern "C" fn entry(n: u32) -> u64 {
    mut s = Summary(Service) { bad: 0, service: Service { count: 0, errors: 0, total: 0, longest: 0 } }
    if n == 0 { add_line(mut s, "x") catch return 999 }
    if n == 1 { add_line(mut s, "y") catch return 999 }
    if n == 2 { add_line(mut s, "") catch return 999 }
    if n == 3 { add_line(mut s, "d") catch return 999 }
    return s.service.count + s.service.total + s.service.errors + s.bad
}
"""


def copies(code):
    rows = decode(code)
    return [rows[i - 1][2] for i, (op, _, _) in enumerate(rows) if op == MEMORY_COPY]


def emit(source=SOURCE):
    _, _, checker, diagnostics = compile_source(source)
    if diagnostics:
        raise AssertionError(diagnostics)
    observed = []
    generate = memory.MemoryEmitter.generate

    def inspect(emitter):
        code = generate(emitter)
        if emitter.fn.value.startswith("get_or_add"):
            observed.append((copies(emitter.setup), copies(code)))
        return code

    with pass_verify.verification("direct-wasm"), patch.object(memory.MemoryEmitter, "generate", inspect):
        backend = DirectWasmBackend(checker)
        backend.generate()
    return backend.module, observed


class ForwardedRecord(unittest.TestCase):
    def test_only_the_miss_still_copies_the_record(self):
        with patch.object(memory, "forwarded_record", return_value=False):
            _, before = emit()
        _, after = emit()
        size = const(32, "i32")
        self.assertEqual(before, [([size], [size, size])])
        self.assertEqual(after, [([], [size])])

    def test_other_reads_and_loans_keep_the_private_slot(self):
        for condition in ("empty(value)", "same(move value)"):
            source = SOURCE.replace("if key[0]", "if " + condition + " { return mut summary.service }\n    if key[0]")
            source += """
fn empty(comptime V: Type, item: ref V) -> bool { return false }
fn same(comptime V: Type, item: V) -> bool { return false }
"""
            with self.subTest(condition=condition):
                with patch.object(memory, "forwarded_record", return_value=False):
                    baseline, _ = emit(source)
                module, observed = emit(source)
                self.assertEqual(observed[0][0], [const(32, "i32")])
                self.assertEqual(module.encode(), baseline.encode())

    def test_non_integer_record_keeps_the_private_slot(self):
        source = SOURCE.replace("longest: u32", "longest: bool").replace("longest: found.millis", "longest: found.failed")
        source = source.replace("longest: 0", "longest: false")
        _, observed = emit(source)
        self.assertEqual(observed[0][0], [const(32, "i32")])

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_hit_miss_parse_failure_and_append_failure(self):
        with patch.object(memory, "forwarded_record", return_value=False):
            baseline, _ = emit()
        module, _ = emit()
        for candidate in (baseline, module):
            wasm_binary_tests.EngineTests().run_module(candidate, """
assert.equal(e.entry(0), 122n);
assert.equal(e.entry(1), 144n);
assert.equal(e.entry(2), 10n);
assert.equal(e.entry(3), 999n);
assert.equal(e.entry(1), 144n);
""")
