"""Stored views slice 1 (docs/reference/stored-views.md): mutable subslices and
view-carrying records, compared across the four backends."""
import re
import tempfile
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault
from crank_lang.incremental.module_store import ModuleStore
from tools.checks import fuzz_differential as fuzz
import test_arena_domains as helpers

REJECTS = Path(__file__).parent / 'reject'
FIXTURES = ('stored-view-return', 'stored-view-nested', 'stored-view-temporary-source',
            'stored-view-local-write', 'stored-view-local-alias', 'stored-view-return-local',
            'stored-view-outlive', 'stored-view-returned-outlives', 'stored-view-array-value',
            'stored-view-readonly-into-mut', 'stored-view-field-assign',
            'stored-view-readonly-write', 'stored-view-mut-alias', 'mutable-subslice-overlap',
            'mutable-subslice-mutable-bound', 'mutable-subslice-unrelated-bounds',
            'stored-view-return-mut-pinned', 'stored-view-return-mut-alias', 'stored-view-return-mut-local',
            'stored-view-generic-owning', 'stored-view-generic-local-write',
            'stored-view-generic-field-assign', 'stored-view-generic-enum',
            'stored-view-destructure-write', 'stored-view-destructure-temporary',
            'stored-view-owned-field-return', 'stored-view-inline-field-return',
            'stored-view-moved-write', 'stored-view-lent-inline-field', 'stored-view-lent-owned-field',
            'stored-view-lent-write', 'stored-view-lent-number', 'stored-view-reference-static',
            'stored-view-reference-parameter')

# Every way a view inside E![]T, E!Record (slice 4), an enum (slice 5), a type argument (slice 6) or a nested value (slice 7) could outlive its storage,
# then the statements and operators that could release the storage of a view still in use.
RESULT_FIXTURES = tuple(sorted(path.stem for pattern in ('stored-view-multiple-*.crk', 'view-result-*.crk', 'view-payload-*.crk', 'view-option-*.crk', 'view-generic-*.crk',
                                                         'view-operand-*.crk', 'view-temporary-*.crk', 'view-catch-*.crk', 'view-defer-*.crk', 'view-jump-*.crk',
                                                         'view-assign-*.crk', 'view-redirect-*.crk', 'nested-view-*.crk', 'view-drop-*.crk')
                               for path in REJECTS.glob(pattern)))

SUBSLICE = '''
fn put_digits(out: mut []u8, value: u32) -> usize {
    mut v = value
    mut n: usize = 0
    mut tmp = [10]u8 {0, 0, 0, 0, 0, 0, 0, 0, 0, 0}
    while v > 0 or n == 0 {
        tmp[n] = (48 + v % 10) as u8
        v = v / 10
        n += 1
    }
    mut i: usize = 0
    while i < n {
        out[i] = tmp[n - 1 - i]
        i += 1
    }
    return n
}

export extern "C" fn probe() -> usize {
    mut buf = [8]u8 {0, 0, 0, 0, 0, 0, 0, 0}
    mut at: usize = 1
    at += put_digits(mut buf[at..], 42)
    at += put_digits(mut buf[at..6], 7)
    return at * 1000000 + (buf[1] as usize) * 10000 + (buf[2] as usize) * 100 + buf[3] as usize
}
'''

VIEW_RECORDS = '''
type Writer {
    out: mut []u8,
    at: usize,
}

type CodePoints {
    text: []u8,
    at: usize,
}

fn put(w: mut Writer, b: u8) {
    w.out[w.at] = b
    w.at += 1
}

fn next(it: mut CodePoints) -> i32 {
    if it.at >= it.text.len { return -1 }
    let lead = it.text[it.at] as i32
    if lead < 128 {
        it.at += 1
        return lead
    }
    if lead < 224 {
        let cp = (lead - 192) * 64 + (it.text[it.at + 1] as i32 - 128)
        it.at += 2
        return cp
    }
    let cp = (lead - 224) * 4096 + (it.text[it.at + 1] as i32 - 128) * 64 + (it.text[it.at + 2] as i32 - 128)
    it.at += 3
    return cp
}

fn render(scratch: mut []u8, text: []u8) -> usize {
    mut w = Writer {out: scratch, at: 0}
    mut it = CodePoints {text: text, at: 0}
    mut cp = next(mut it)
    while cp >= 0 {
        if cp < 128 { put(mut w, cp as u8) } else { put(mut w, 63) }
        cp = next(mut it)
    }
    return w.at
}

export extern "C" fn probe() -> usize {
    mut buf = [8]u8 {0, 0, 0, 0, 0, 0, 0, 0}
    let text = [6]u8 {65, 195, 169, 226, 130, 172}
    let n = render(mut buf, text)
    return n * 1000000 + (buf[0] as usize) * 10000 + (buf[1] as usize) * 100 + buf[2] as usize
}
'''

LOCAL_AND_RETURNED = '''type Writer {
    out: mut []u8,
    at: usize,
}

type Cursor {
    text: []u8,
    at: usize,
}

fn put(w: mut Writer, b: u8) {
    w.out[w.at] = b
    w.at += 1
}

fn skip(text: []u8, n: usize) -> Cursor {
    return Cursor {text: text[n..], at: 0}
}

fn peek(c: Cursor) -> u8 {
    return c.text[c.at]
}

export extern "C" fn probe() -> usize {
    mut buf = [4]u8 {0, 0, 0, 0}
    let text = [5]u8 {10, 20, 30, 40, 50}
    mut w = Writer {out: buf[0..], at: 0}
    let c = skip(text, 1)
    put(mut w, peek(c))
    put(mut w, c.text.len as u8)
    let local = Cursor {text: text[3..], at: 1}
    put(mut w, peek(local))
    let n = w.at
    return n * 1000000 + (buf[0] as usize) * 10000 + (buf[1] as usize) * 100 + buf[2] as usize
}
'''

DISJOINT_SUBSLICES = '''
fn swap_halves(left: mut []u8, right: mut []u8) {
    mut i: usize = 0
    while i < left.len {
        let t = left[i]
        left[i] = right[i]
        right[i] = t
        i += 1
    }
}

fn copy_into(out: mut []u8, src: []u8) {
    mut i: usize = 0
    while i < src.len {
        out[i] = src[i]
        i += 1
    }
}

export extern "C" fn probe() -> usize {
    mut buf = [6]u8 {1, 2, 3, 4, 5, 6}
    let k: usize = 3
    swap_halves(mut buf[0..k], mut buf[k..])
    swap_halves(mut buf[5..], mut buf[2..3])
    copy_into(mut buf[0..1], buf[5..])
    return (buf[0] as usize) * 100000 + (buf[1] as usize) * 10000 + (buf[2] as usize) * 1000 + (buf[3] as usize) * 100 + (buf[4] as usize) * 10 + buf[5] as usize
}
'''

RETURNED_MUT_VIEW = '''
type Writer {
    out: mut []u8,
    label: []u8,
    at: usize,
}

fn writer_at(out: mut []u8, label: []u8, at: usize) -> Writer {
    return Writer {out: out[at..], label: label, at: 0}
}

fn put(w: mut Writer, b: u8) {
    w.out[w.at] = b + w.label[0]
    w.at += 1
}

export extern "C" fn probe() -> usize {
    mut buf = [6]u8 {0, 0, 0, 0, 0, 0}
    let label = [1]u8 {10}
    mut w = writer_at(mut buf[0..], label[0..], 2)
    put(mut w, 1)
    put(mut w, 2)
    let n = w.at
    return n * 1000000 + (buf[1] as usize) * 10000 + (buf[2] as usize) * 100 + buf[3] as usize
}
'''

GENERIC_VIEW_RECORDS = '''
type Cursor(comptime T: Type) {
    items: []T,
    at: usize,
}

type Sink(comptime T: Type) {
    out: mut []T,
    at: usize,
}

fn take_u8(c: mut Cursor(u8)) -> u8 {
    let v = c.items[c.at]
    c.at += 1
    return v
}

fn take_u32(c: mut Cursor(u32)) -> u32 {
    let v = c.items[c.at]
    c.at += 1
    return v
}

fn push(s: mut Sink(u32), v: u32) {
    s.out[s.at] = v
    s.at += 1
}

fn sink_at(out: mut []u32, at: usize) -> Sink(u32) {
    return Sink(u32) {out: out[at..], at: 0}
}

export extern "C" fn probe() -> usize {
    let bytes = [3]u8 {7, 8, 9}
    let words = [3]u32 {100, 200, 300}
    mut out = [4]u32 {0, 0, 0, 0}
    mut a = Cursor(u8) {items: bytes[0..], at: 1}
    mut b = Cursor(u32) {items: words[0..], at: 0}
    let x = take_u8(mut a) as u32
    let y = take_u32(mut b) + take_u32(mut b)
    mut s = sink_at(mut out[0..], 1)
    push(mut s, x)
    push(mut s, y)
    return (out[1] as usize) * 1000 + out[2] as usize
}
'''


class StoredViewTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def test_mutable_subslice_writes_through(self):
        self.compare(SUBSLICE, 4525055)

    def test_writer_and_code_point_iterator_records(self):
        self.compare(VIEW_RECORDS, 3656363)

    def test_local_sources_and_returned_view_records(self):
        self.compare(LOCAL_AND_RETURNED, 3200450)

    def test_disjoint_subslices_pass_together(self):
        self.compare(DISJOINT_SUBSLICES, 653126)

    def test_returned_mut_view_record(self):
        self.compare(RETURNED_MUT_VIEW, 2001112)

    def test_multiple_mutable_origins(self):
        ir = checked(REJECTS.parent / 'pass' / 'stored-view-multiple-inputs.crk')
        for name, origins in [('writer', [0]), ('choose', [0, 1]), ('pair', [0, 1, 2])]:
            self.assertEqual(ir.functions[name].attrs['return_origins'], origins)

    def test_fallible_writable_origins(self):
        ir = checked(REJECTS.parent / 'pass' / 'fallible-writers.crk')
        for name, origins in [('writer', [0]), ('forwarded', [0]), ('choose', [0, 1]), ('prepare', [0])]:
            self.assertEqual(ir.functions[name].attrs['return_origins'], origins)

    def test_reaching_redirects_invalidate_lenders(self):
        write = ' both.left[0] = 9 print(b[0])'
        for path in (
                "if swap { b = a }" + write,
                "if swap {} else { b = a }" + write,
                "if swap { b = a } else { return }" + write,
                "for i in 0..2 { if i == 1 { b = a break } }" + write,
                "for i in 0..2 { if i == 0 { b = a continue } }" + write,
                "for i in 0..2 { if i == 0 { b = a continue }" + write + " }",
                "outer: for i in 0..2 { while swap { b = a break outer } }" + write,
                "outer: for i in 0..2 { while swap { b = a continue outer } }" + write):
            with self.subTest(path=path):
                with self.assertRaises(Fault) as caught:
                    self.compile("""
type Pair { left: mut []u8, right: mut []u8 }
fn pair(left: mut []u8, right: mut []u8) -> Pair { return Pair { left, right } }
fn change(a: mut []u8, b: mut []u8, swap: bool) {
    mut both = pair(mut a, mut b)
    %s
}
fn main() {}
""" % path)
                self.assertEqual(caught.exception.diagnostic.code, 'E172')

    def test_recursive_mutable_origins(self):
        ir = self.compile("""
type Writer { out: mut []u8 }
fn pick(a: mut []u8, b: mut []u8, n: usize) -> Writer {
    if n > 0 { return pick(mut b, mut a, n - 1) }
    return Writer { out: a }
}
fn second(a: mut []u8, b: mut []u8) -> Writer {
    a = b
    return Writer { out: a }
}
fn main() {}
""")
        self.assertEqual(ir.functions['pick'].attrs['return_origins'], [0, 1])
        self.assertEqual(ir.functions['second'].attrs['return_origins'], [1])

    def test_imported_writer_origin_edit_rechecks_caller(self):
        with tempfile.TemporaryDirectory() as folder:
            entry, helper = Path(folder) / 'main.crk', Path(folder) / 'helper.crk'
            entry.write_text("""import helper.{writer}
fn main() {
    mut a = [1]u8 { 0 }
    mut b = [1]u8 { 0 }
    mut w = writer(mut a[0..], mut b[0..])
    b[0] = 1
    w.out[0] = 2
}
""")
            store = ModuleStore(entry)
            for source, expected in [('a', None), ('b', 'E715'), ('a', None)]:
                helper.write_text("""pub type Writer { out: mut []u8 }
pub fn writer(a: mut []u8, b: mut []u8) -> Writer { return Writer { out: %s } }
""" % source)
                with self.subTest(source=source):
                    result = store.check()
                    self.assertEqual(result.whole, expected)
                    self.assertEqual([d.code for d in result.diagnostics], [expected] if expected else [])
                    if expected:
                        with self.assertRaises(Fault) as caught: checked(entry)
                        self.assertEqual(caught.exception.diagnostic.code, expected)
                    else:
                        checked(entry)

    def test_generic_view_records_per_instance(self):
        self.compare(GENERIC_VIEW_RECORDS, 8300)

    def test_generic_view_records_agree_on_four_backends(self):
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute((REJECTS.parent / 'pass' / 'generic-view-records.crk').read_text(), folder)
        self.assertEqual(set(results), {'interpreter', 'native', 'clang-wasm', 'direct-wasm'})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results['interpreter']['output'].decode().split(),
                         ['6', '15', '7', '331', '3', '6', '43', '4', '4', '33', '2', '89'])

    def test_unsound_stored_views_are_rejected(self):
        generic = sorted(path.stem for path in REJECTS.glob('generic-view-*.crk'))
        self.assertTrue(generic)
        self.assertGreaterEqual(len(RESULT_FIXTURES), 68)
        for name in (*FIXTURES, 'fallible-view-temporary', *RESULT_FIXTURES, *generic):
            path = REJECTS / f'{name}.crk'
            want = re.search(r'expect: (E\d+)', path.read_text())[1]
            with self.subTest(name=name), self.assertRaises(Fault) as caught:
                checked(path)
            self.assertEqual(caught.exception.diagnostic.code, want)


if __name__ == '__main__': unittest.main()
