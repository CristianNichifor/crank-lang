"""Direct Wasm DWARF compiler and standalone probe against compiled Crank."""
from pathlib import Path
import hashlib
import json
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import build
from crank_lang.backends.shared.wasm_binary import Module
from crank_lang.backends.direct_wasm.wasm_dwarf import (
    AliasSlot, AliasType, BorrowedRecord, BorrowedScalar, CachedScalar, FrameSlot, _slots, append_dwarf,
)
from tools.checks.conformance import checked
from tools.checks.direct_wasm_dwarf import append_debug_line
from tools.profiling.wasm_instruction_profile import Reader, sections

DUMP = shutil.which('llvm-dwarfdump-22') or shutil.which('llvm-dwarfdump')
SOURCE = '''import mathlib.{twice}

export extern "C" fn add(x: i32) -> i32 {
    let n = int.wrapping_add(x, 1)
    let a = twice(n)
    return int.wrapping_add(a, 1)
}

export extern "C" fn sub(x: i32) -> i32 {
    let b = twice(x)
    return int.wrapping_sub(b, 1)
}
'''
LIBRARY = '''pub fn twice(x: i32) -> i32 {
    return int.wrapping_add(x, x)
}
'''


MUTABLE = """export extern "C" fn step(x: i32) -> i32 {
    mut total = x
    total = int.wrapping_add(total, 1)
    let saved = total
    total = int.wrapping_add(total, saved)
    return total
}

export extern "C" fn count(x: usize) -> usize {
    mut current = x
    current = int.wrapping_add(current, 1)
    return current
}
"""


MEMORY = """fn read(x: ref i32) -> i32 { return x }

export extern "C" fn step(x: i32) -> i32 {
    let pinned = x
    let data = [2]i32 { read(ref pinned), 2 }
    mut total = int.wrapping_add(data[0], data[1])
    total = int.wrapping_add(total, 2)
    return total
}

export extern "C" fn doubled(x: i64) -> i64 {
    let twice = int.wrapping_add(x, x)
    return twice
}
"""


RECORD = """type Reading {
    active: bool,
    align(256) value: i32,
    delta: i16,
    bias: i32,
}

fn adjust(reading: ref Reading) -> Reading {
    mut n = reading.value
    while n < 0 { n = reading.bias }
    return Reading { active: reading.active, value: n, delta: reading.delta, bias: reading.bias }
}

export extern "C" fn score(x: i32) -> i32 {
    let source = Reading { active: true, value: x, delta: -2, bias: 9 }
    return adjust(ref source).value
}
"""


NESTED = """type Reading { tag: i32, value: i32 }
type Envelope { id: i32, align(16) item: Reading }

fn adjust(target: mut Envelope, shared: ref Envelope) -> i32 {
    while target.id < 0 { target.id = 1 }
    if target.id > 0 {
        let alias = mut target.item
        alias.value = int.wrapping_add(alias.value, shared.item.value)
        if alias.value > 0 {
            let cell = mut alias.value
            cell = int.wrapping_add(cell, 1)
        }
        alias.tag = 9
    }
    return target.item.value
}

export extern "C" fn score(x: i32) -> i32 {
    mut owner = Envelope { id: 1, item: Reading { tag: 2, value: x } }
    let base = Envelope { id: 3, item: Reading { tag: 4, value: 7 } }
    let updated = adjust(mut owner, ref base)
    return int.wrapping_add(updated, owner.item.value)
}
"""


VIEW = """type Row { value: i32 }

fn sum(items: []Row) -> i32 {
    mut i: usize = 0
    mut total: i32 = 0
    while i < items.len {
        let entry = items[i]
        total = int.wrapping_add(total, entry.value)
        i += 1
    }
    return total
}

export extern "C" fn score(x: i32) -> i32 {
    let rows = [2]Row { Row { value: x }, Row { value: 5 } }
    return sum(view(rows))
}
"""


class DirectWasmDwarfTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        source = self.root / 'main.crk'
        source.write_text(SOURCE, encoding='utf-8')
        (self.root / 'mathlib.crk').write_text(LIBRARY, encoding='utf-8')
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True)
        self.original = self.root / 'out/module.wasm'
        self.binary = self.original.read_bytes()
        self.probe = self.root / 'lines.wasm'
        self.probe.write_bytes(append_debug_line(self.binary))

    def test_cli_dwarf_implies_lines_and_rejects_incompatible_targets(self):
        target = ['--target', 'wasm', '--wasm-backend', 'direct']
        crank = Path(__file__).resolve().parents[1] / 'crank'
        cmd = [sys.executable, crank, 'build', self.root / 'main.crk', '--dwarf', '--build-facts',
               '-o', self.root / 'out']
        subprocess.run(cmd + target, check=True, capture_output=True, timeout=30)
        binary = self.original.read_bytes()
        self.assertTrue(binary.startswith(self.binary))
        self.assertIn(b'.debug_info', binary)
        self.assertTrue(json.loads(self.original.with_name('build.json').read_text())['wasm']['dwarf'])
        for flags in ([], ['--target', 'wasm'], target + ['--release'], target + ['--component'],
                      target + ['--no-trap'], target + ['--profile', 'bounded', '--memory-limit', '64MiB']):
            with self.subTest(flags=flags):
                run = subprocess.run(cmd + flags, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn('--dwarf requires', run.stderr)
                self.assertEqual(self.original.read_bytes(), binary)

    def test_compiler_dwarf_uses_the_checked_revision_without_recompiling(self):
        source = self.root / 'main.crk'
        checker = checked(source)
        # Renaming a binding leaves code and crank.lines unchanged. A
        # second compilation could silently use the wrong source name.
        source.write_text(SOURCE.replace('let n =', 'let renamed =').replace('twice(n)', 'twice(renamed)'))
        options = dict(trap_reports=True, line_table=True, dwarf=True)
        build(checker, self.root / 'out', **options)
        original = self.original.read_bytes()
        self.assertTrue(original.startswith(self.binary))
        self.assertIn(b'\x08n\0', sections(original)[-1][1])
        self.assertNotIn(b'renamed', original)
        build(checked(source), self.root / 'out', **options)
        renamed = self.original.read_bytes()
        self.assertTrue(renamed.startswith(self.binary))
        self.assertIn(b'\x08renamed\0', sections(renamed)[-1][1])

    def test_compiler_dwarf_matches_probe_and_tracks_rebuilds(self):
        source = self.root / 'main.crk'
        output = self.root / 'out'
        for fixture in (SOURCE, MEMORY, MUTABLE, RECORD, NESTED, VIEW):
            source.write_text(fixture)
            options = dict(trap_reports=True, line_table=True, build_facts=True)
            build(checked(source), output, **options)
            plain = self.original.read_bytes()
            expected = append_debug_line(plain, source=source)
            self.assertTrue(expected.startswith(plain))
            for enabled in (True, False):
                with self.subTest(fixture=fixture[:25], enabled=enabled):
                    build(checked(source), output, dwarf=enabled, **options)
                    actual = self.original.read_bytes()
                    self.assertEqual(actual, expected if enabled else plain)
                    facts = json.loads((output / 'build.json').read_text())
                    self.assertEqual(facts['wasm'].get('dwarf'), True if enabled else None)
                    self.assertEqual(facts['outputs']['module.wasm'], hashlib.sha256(actual).hexdigest())

    def test_compiler_empty_body_has_no_invented_statements(self):
        source = self.root / 'main.crk'
        source.write_text('export extern "C" fn empty() {}\n')
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        names = [Reader(data).name() for kind, data in sections(self.original.read_bytes()) if kind == 0]
        self.assertIn('.debug_line', names)
        self.assertNotIn('.debug_info', names)
        if DUMP:
            subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)

    def test_compiler_rejects_incompatible_dwarf_requests_before_writing(self):
        checker = checked(self.root / 'main.crk')
        output = self.root / 'unsupported'
        debug = dict(trap_reports=True, line_table=True, dwarf=True)
        for override in ({'trap_reports': False}, {'line_table': False}, {'no_trap': True},
                         {'profile': 'freestanding'}, {'component': True}, {'dwarf': 'yes'}):
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, 'dwarf'):
                build(checker, output, **(debug | override))
            self.assertFalse(output.exists())

    def test_only_debug_sections_are_appended(self):
        extended = self.probe.read_bytes()
        self.assertTrue(extended.startswith(self.binary))
        before, after = sections(self.binary), sections(extended)
        self.assertEqual(after[:-3], before)
        self.assertEqual([(kind, Reader(data).name()) for kind, data in after[-3:]],
                         [(0, '.debug_line'), (0, '.debug_abbrev'), (0, '.debug_info')])
        with self.assertRaisesRegex(ValueError, 'already has'):
            append_debug_line(extended)
        build(checked(self.root / 'main.crk'), self.root / 'release')
        with self.assertRaisesRegex(ValueError, 'line-table'):
            append_debug_line((self.root / 'release/module.wasm').read_bytes())

    def test_imports_and_helpers_have_no_subprograms(self):
        module = Module()
        imported = module.import_function('host', 'read', (), None)
        helper = module.declare_function((), None)
        module.define_function(helper, (), b'')
        body = module.declare_function((), None)
        module.define_function(body, (), b'\x01', [(0, 'main.crk', 2)])
        module.set_debug_data({imported: 'imported', helper: 'helper', body: 'entry'})
        info = sections(append_debug_line(module.encode()))[-1][1]
        self.assertIn(b'entry\0', info)
        self.assertNotIn(b'imported', info)
        self.assertNotIn(b'helper', info)
        module.set_debug_data({body: 'bad\0name'})
        with self.assertRaisesRegex(ValueError, 'invalid function name'):
            append_debug_line(module.encode())

    def test_parameter_type_needs_matching_carrier_and_preserves_live_prefix(self):
        module = Module()
        body = module.declare_function(('i32', 'i64', 'i32'), None)
        module.define_function(body, (), b'\x42\x00\x21\x01', [(0, 'main.crk', 2)])
        module.set_debug_data({body: 'entry'}, {body: {1: 'wide', 2: 'other'}})
        binary = module.encode()
        bindings = {b'entry': ({}, {b'wide': 'u64', b'other': 'f32'})}
        typed = sections(append_dwarf(binary, bindings))
        self.assertEqual(typed[-2], sections(append_debug_line(binary))[-2])
        info = typed[-1][1]
        self.assertIn(b'\x0bwide\0', info)
        self.assertIn(b'\x07u64\0\x07\x08', info)
        self.assertIn(b'\x04other\0', info)
        self.assertNotIn(b'f32', info)

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_llvm_reads_scalar_parameter_types_and_shared_borrows(self):
        source = self.root / 'main.crk'
        source.write_text("""fn read(borrowed: ref i32) -> i32 {
    mut n = borrowed
    while n < 0 { n = 0 }
    return n
}

export extern "C" fn pick(signed: i32, unsigned: u32, real: f64) -> i32 {
    if real > 0.0 and unsigned > 0 { return read(ref signed) }
    return 0
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        params = {}
        for entry in re.split(r'DW_TAG_', info):
            if entry.startswith('formal_parameter'):
                params[re.search(r'DW_AT_name\s+\("([^"]+)"\)', entry)[1]] = entry
        for name, ty in [('signed', 'i32'), ('unsigned', 'u32'), ('real', 'f64')]:
            self.assertRegex(params[name], rf'DW_AT_type\s+\(0x[0-9a-f]+ "{ty}"\)')
        self.assertRegex(params['borrowed'], r'DW_AT_type\s+\(0x[0-9a-f]+ "i32"\)')
        self.assertIn('DW_OP_plus_uconst 0x0', params['borrowed'])
        self.assertNotIn('DW_OP_stack_value', params['borrowed'])

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_debugger_reads_shared_parameter_from_callers_memory(self):
        source = self.root / 'main.crk'
        source.write_text("""fn read(borrowed: ref i32) -> i32 {
    mut n = borrowed
    while n < 0 { n = 0 }
    return n
}

export extern "C" fn score(x: i32) -> i32 {
    return read(ref x)
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        function, = [f for f in info.split('DW_TAG_subprogram') if '"borrowed"' in f]
        parameter = function.split('DW_TAG_formal_parameter')[1].split('DW_TAG_')[0]
        self.assertNotIn('DW_OP_stack_value', parameter)
        match = re.search(r'DW_OP_WASM_location 0x0 (0x[0-9a-f]+), DW_OP_plus_uconst (0x[0-9a-f]+)', parameter)
        slot, offset = (int(value, 16) for value in match.groups())
        low, high = [int(re.search(rf'DW_AT_{attr}_pc\s+\((0x[0-9a-f]+)\)', function)[1], 16)
                     for attr in ('low', 'high')]
        pc = int(re.search(r'\[(0x[0-9a-f]+),', function.split('DW_TAG_variable')[1])[1], 16)
        # Skip the structural block and loop to break at the guard.
        code = dict(sections(self.original.read_bytes()))[10]
        self.assertEqual(code[pc:pc + 4], bytes.fromhex('02 40 03 40'))
        pc += 4
        self.assertTrue(low <= pc < high)
        results, stops, visible = self.debugger_values({'borrowed': (low, high, slot)}, [pc], [37, -5],
                                                       {'borrowed': offset})
        self.assertEqual(results, [37, 0])
        self.assertEqual(stops, [pc, pc, pc])
        # n changes to zero on the second iteration. The borrow still reads -5.
        self.assertEqual(visible, [{'borrowed': 37}, {'borrowed': -5}, {'borrowed': -5}])

    def test_record_parameter_needs_wasm32_address_and_stops_before_outer_loop(self):
        record = BorrowedRecord(b'Flat', 4, ((b'value', (b'i32', 5, 4), 0),))
        # One nop before the outer loop, then a write in the inner loop.
        body = bytes.fromhex('00 01 03 40 03 40 41 00 21 00 0b 0b 0b')
        params = _slots(body, b'\x7f\x7e', {0: b'a', 1: b'b'}, False, {}, {b'a': record, b'b': record})[0]
        self.assertEqual(params[0], (b'a', (1, 2), record, b'\xed\x00\x00\x23\x00'))
        self.assertEqual(params[1], (b'b', None, None, b'\xed\x00\x01\x9f'))

    def test_alias_requires_one_in_scope_pointer_write_and_stops_before_stack_change(self):
        bindings = {0: (b'cell', AliasType((b'i32', 5, 4), 1), [()], False)}
        init = bytes.fromhex('41 10 21 00')
        tail = bytes.fromhex('41 20 24 01 0b')

        def variables(code, carrier=0x7f):
            return _slots(bytes([1, 1, carrier]) + code + tail, (), {}, False, bindings)[2]

        self.assertEqual(variables(init), {AliasSlot(0, 1, 12): (b'cell', (b'i32', 5, 4), (7, 9))})
        self.assertFalse(variables(init + init))
        self.assertFalse(variables(b''))
        self.assertFalse(variables(bytes.fromhex('41 01 04 40') + init + bytes.fromhex('0b')))
        self.assertFalse(variables(bytes.fromhex('42 10 21 00'), 0x7e))

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_fixed_array_field_preserves_record_stride_and_element_alias(self):
        source = self.root / 'main.crk'
        source.write_text("""type Row { value: i32, enabled: bool }
type Batch { id: i32, rows: [2]Row }

fn adjust(batch: mut Batch) -> i32 {
    while batch.id < 0 { batch.id = 1 }
    let tail = mut batch.rows[1]
    tail.value = int.wrapping_add(tail.value, 1)
    let changed = tail.value
    return changed
}

export extern "C" fn score(x: i32) -> i32 {
    mut source = Batch {
        id: 5,
        rows: [2]Row { Row { value: 7, enabled: true }, Row { value: x, enabled: false } },
    }
    return adjust(mut source)
}
""")
        offsets = {}
        locations = self.debugger_locations(source, 0, offsets)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        array, = info.split('DW_TAG_array_type')[1:]
        header, subrange = array.split('DW_TAG_subrange_type')
        self.assertRegex(header, r'DW_AT_type\s+\(0x[0-9a-f]+ "Row"\)')
        self.assertRegex(header, r'DW_AT_byte_size\s+\(16\)')
        self.assertRegex(subrange, r'DW_AT_lower_bound\s+\(0\)')
        self.assertRegex(subrange, r'DW_AT_count\s+\(2\)')
        field = subrange.split('DW_TAG_member')[-1].split('DW_TAG_subprogram')[0]
        self.assertIn('"rows"', field)
        self.assertRegex(field, r'DW_AT_data_member_location\s+\(4\)')
        adjust, = [f for f in info.split('DW_TAG_subprogram') if '"adjust"' in f]
        self.assertIn('DW_OP_WASM_location 0x0 0x0, DW_OP_plus_uconst 0x0', adjust)
        locations['second'] = locations['tail'][:2] + (0,)
        offsets['second'] = 4 + 8
        pcs = [locations['tail'][0], locations['changed'][0]]
        results, stops, visible = self.debugger_values(locations, pcs, [31], offsets)
        self.assertEqual(results, [32])
        self.assertEqual(stops, pcs)
        self.assertEqual(visible, [{'tail': 31, 'second': 31}, {'tail': 32, 'second': 32, 'changed': 32}])

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_mutable_slice_alias_tracks_each_captured_element(self):
        source = self.root / 'main.crk'
        source.write_text("""type Row { value: i32 }

fn adjust(items: mut []Row) -> i32 {
    mut i: usize = 0
    while i < items.len {
        let element = mut items[i]
        element.value = int.wrapping_add(element.value, 7)
        let changed = element.value
        i = int.wrapping_add(i, 1)
    }
    return items[1].value
}

export extern "C" fn score(x: i32) -> i32 {
    mut rows = [2]Row { Row { value: x }, Row { value: 4 } }
    return adjust(mut rows)
}
""")
        offsets = {}
        locations = self.debugger_locations(source, 1, offsets)
        self.assertEqual(offsets['element'], 0)
        start, end, _ = locations['element']
        self.assertEqual(dict(sections(self.original.read_bytes()))[10][end], 0x0b)
        pcs = [start, locations['changed'][0]]
        results, stops, visible = self.debugger_values(locations, pcs, [31], offsets)
        self.assertEqual(results, [11])
        self.assertEqual(stops, pcs * 2)
        self.assertEqual([row['element'] for row in visible], [31, 38, 4, 11])

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_frame_arrays_become_visible_after_stores_and_bulk_fill(self):
        source = self.root / 'main.crk'
        source.write_text("""export extern "C" fn score(x: i32) -> i32 {
    let source = [2]i32 { x, 4 }
    mut rows = [3]i32 { 0, 0, 0 }
    let element = mut rows[1]
    element = int.wrapping_add(source[0], source[1])
    let changed = element
    return changed
}
""")
        offsets = {}
        locations = self.debugger_locations(source, 0, offsets)
        code = dict(sections(self.original.read_bytes()))[10]
        start, end, _ = locations['rows']
        self.assertEqual(bytes(code[start - 3:start]), b'\xfc\x0b\x00')
        self.assertEqual(end, locations['source'][1])
        offsets['rows'] += 4  # Inspect the second i32 through the array and the alias.
        pcs = [locations[name][0] for name in ('source', 'rows', 'element', 'changed')]
        results, stops, visible = self.debugger_values(locations, pcs, [31], offsets)
        self.assertEqual(results, [35])
        self.assertEqual(stops, pcs)
        self.assertEqual(visible, [
            {'source': 31},
            {'source': 31, 'rows': 0},
            {'source': 31, 'rows': 0, 'element': 0},
            {'source': 31, 'rows': 35, 'element': 35, 'changed': 35},
        ])

    def test_arrays_with_sentinel_or_unsupported_element_have_no_typed_location(self):
        source = self.root / 'main.crk'
        source.write_text("""export extern "C" fn score(x: i32) -> i32 {
    let empty = [0]i32 {}
    let labels = [2]str { "first", "second" }
    return int.wrapping_add(x, (empty.len + labels.len) as i32)
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        info = sections(self.original.read_bytes())[-1][1]
        self.assertNotIn(b'\x08empty\0', info)
        self.assertNotIn(b'\x08labels\0', info)

    def test_rebound_mutable_slice_copy_and_element_alias_keep_no_typed_location(self):
        source = self.root / 'main.crk'
        source.write_text("""type Row { value: i32 }

fn adjust(items: mut []Row) -> i32 {
    mut local = [1]Row { Row { value: 1 } }
    items = local[0..1]
    let element = mut items[0]
    while element.value < 0 { element.value = 3 }
    return element.value
}

export extern "C" fn score(x: i32) -> i32 {
    mut rows = [1]Row { Row { value: x } }
    return adjust(mut rows)
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        info = sections(self.original.read_bytes())[-1][1]
        self.assertIn(b'\x04items\0', info)
        self.assertNotIn(b'\x08element\0', info)
        self.assertNotIn(b'[]Row\0', info)

    def test_incomplete_nested_layout_falls_back_to_raw_parameter(self):
        source = self.root / 'main.crk'
        source.write_text("""type Partial { data: str }
type Unsupported { value: i32, nested: Partial }

fn adjust(target: mut Unsupported) -> i32 {
    while target.value < 0 { target.value = target.nested.data.len as i32 }
    return target.value
}

export extern "C" fn score(x: i32) -> i32 {
    mut local = Unsupported { value: x, nested: Partial { data: "hello" } }
    return adjust(mut local)
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        info = sections(self.original.read_bytes())[-1][1]
        self.assertIn(b'\x04target\0', info)
        self.assertNotIn(b'Partial\0', info)
        self.assertNotIn(b'Unsupported\0', info)
        self.assertNotIn(b'\x08local\0', info)

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_payload_free_enum_needs_no_scalar_type(self):
        source = self.root / 'main.crk'
        source.write_text("""enum Flag { Off, On }

export extern "C" fn score() -> i32 {
    let flag = Flag.On
    match flag {
        Flag.On { return 1 }
        Flag.Off { return 0 }
    }
}
""")
        offsets = {}
        self.assertIn('flag', self.debugger_locations(source, 0, offsets))
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        self.assertNotIn('DW_TAG_base_type', info)
        self.assertNotIn('DW_TAG_variant_part', info)
        self.assertEqual(info.count('DW_TAG_enumerator'), 2)
        self.assertIn('"Flag.tag"', info)

    def test_incomplete_enum_payload_omits_whole_layout(self):
        source = self.root / 'main.crk'
        source.write_text("""enum Partial { Number(i32), Text(str) }

fn read(input: ref Partial) -> i32 {
    mut total: i32 = 0
    match input {
        Partial.Number(n) { total = n }
        Partial.Text(t) { total = t.len as i32 }
    }
    while total < 0 { total = 0 }
    return total
}

export extern "C" fn score(x: i32) -> i32 {
    let local = Partial.Number(x)
    return read(ref local)
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        info = sections(self.original.read_bytes())[-1][1]
        self.assertIn(b'\x04input\0', info)
        self.assertNotIn(b'Partial', info)
        self.assertNotIn(b'\x08local\0', info)

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_tag_selects_aligned_enum_payload_in_caller_storage(self):
        source = self.root / 'main.crk'
        source.write_text("""type Sample {
    valid: bool,
    align(16) value: i32,
}
enum Reading { Empty, Small(i16), Full(Sample) }

fn read(input: ref Reading) -> i32 {
    mut total: i32 = 0
    match input {
        Reading.Empty { return 0 }
        Reading.Small(n) { total = n as i32 }
        Reading.Full(sample) { total = sample.value }
    }
    while total < -42 { total = -42 }
    return total
}

export extern "C" fn score(x: i32) -> i32 {
    mut reading = Reading.Empty
    if x > 0 {
        reading = Reading.Full(Sample { valid: true, value: x })
    }
    if x < 0 { reading = Reading.Small(-42) }
    return read(ref reading)
}
""")
        offsets = {}
        locations = self.debugger_locations(source, 1, offsets)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        types, reader, caller = info.split('DW_TAG_subprogram')
        self.assertEqual(types.count('DW_TAG_enumeration_type'), 1)
        self.assertEqual(re.findall(r'DW_TAG_enumerator\s+DW_AT_name\s+\("(\w+)"\)\s+'
                                    r'DW_AT_const_value\s+\((\d+)\)', types),
                         [('Empty', '1'), ('Small', '2'), ('Full', '3')])
        self.assertRegex(types, r'DW_AT_name\s+\("Reading"\)\s+DW_AT_byte_size\s+\(48\)')
        self.assertRegex(types, r'DW_AT_discr\s+\((0x[0-9a-f]+)\)\s+\1:\s+DW_TAG_member\s+'
                                r'DW_AT_name\s+\("tag"\)\s+DW_AT_type\s+\(\w+ "Reading.tag"\)\s+'
                                r'DW_AT_data_member_location\s+\(0\)')
        variants = types.split('DW_TAG_variant_part')[1].split('DW_TAG_variant')[1:]
        self.assertEqual(len(variants), 2)
        for arm, number, name, ty in zip(variants, (2, 3), ('Small', 'Full'), ('i16', 'Sample')):
            self.assertRegex(arm, rf'DW_AT_discr_value\s+\({number}\)')
            self.assertIn(f'"{name}"', arm)
            self.assertRegex(arm, rf'DW_AT_type\s+\(\w+ "{ty}"\)')
            self.assertRegex(arm, r'DW_AT_data_member_location\s+\(16\)')
        self.assertRegex(types, r'DW_AT_name\s+\("value"\)\s+DW_AT_type\s+\(\w+ "i32"\)\s+'
                                r'DW_AT_data_member_location\s+\(16\)')
        self.assertRegex(caller, r'DW_AT_name\s+\("reading"\)\s+DW_AT_type\s+\(\w+ "Reading"\)')
        self.assertRegex(reader, r'DW_AT_name\s+\("input"\)\s+DW_AT_type\s+\(\w+ "Reading"\)\s+'
                                 r'DW_AT_location\s+\(DW_OP_WASM_location 0x0 0x0, DW_OP_plus_uconst 0x0\)')
        # Stop just after initialization, then inspect the caller's updated
        # storage from the callee. Read only the payload selected by the tag.
        pcs = [locations['reading'][0], locations['total'][0]]
        param = (*locations['total'][:2], 0)
        for x, tag, result in [(0, 1, 0), (-1, 2, -42), (98765, 3, 98765)]:
            slots = {'reading': locations['reading'], 'input': param}
            fields = {'reading': offsets['reading'], 'input': 0}
            expected = {'input': tag}
            if tag != 1:
                slots['payload'] = param
                fields['payload'] = 16 if tag == 2 else 32
                expected['payload'] = result
            getters = {'payload': 'getInt16'} if tag == 2 else {}
            results, stops, visible = self.debugger_values(slots, pcs, [x], fields, getters)
            self.assertEqual(results, [result])
            self.assertEqual(stops, pcs)
            self.assertEqual(visible, [{'reading': 1}, expected])

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_nested_record_mutations_through_scoped_aliases(self):
        source = self.root / 'main.crk'
        source.write_text(NESTED)
        offsets = {}
        locations = self.debugger_locations(source, 2, offsets)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        records = info.split('DW_TAG_subprogram')[0].split('DW_TAG_structure_type')[1:]
        self.assertEqual(len(records), 2)
        inner, outer = records
        self.assertIn('"Reading"', inner)
        self.assertIn('"Envelope"', outer)
        field = outer.split('DW_TAG_member')[-1]
        self.assertIn('"item"', field)
        self.assertRegex(field, r'DW_AT_type\s+\(0x[0-9a-f]+ "Reading"\)')
        item = int(re.search(r'DW_AT_data_member_location\s+\((\d+)\)', field)[1])
        value = int(re.search(r'DW_AT_data_member_location\s+\((\d+)\)', inner.split('DW_TAG_member')[-1])[1])
        self.assertEqual((item, value), (16, 4))
        function, = [f for f in info.split('DW_TAG_subprogram') if '"adjust"' in f]
        low, high = [int(re.search(rf'DW_AT_{attr}_pc\s+\((0x[0-9a-f]+)\)', function)[1], 16)
                     for attr in ('low', 'high')]
        for arg, name in zip(function.split('DW_TAG_formal_parameter')[1:], ('target', 'shared')):
            self.assertIn(f'"{name}"', arg)
            self.assertRegex(arg, r'DW_AT_type\s+\(0x[0-9a-f]+ "Envelope"\)')
            match = re.search(r'DW_OP_WASM_location 0x0 (0x[0-9a-f]+), DW_OP_plus_uconst (0x[0-9a-f]+)', arg)
            locations[name] = (low, high, int(match[1], 16))
            offsets[name] = int(match[2], 16) + item + value

        self.assertEqual((offsets['alias'], offsets['cell']), (0, 0))
        offsets['alias'] += value
        offsets['owner'] += item + value
        start, end, _ = locations['alias']
        cell, cell_end, _ = locations['cell']
        self.assertTrue(start < cell < cell_end < end)
        code = dict(sections(self.original.read_bytes()))[10]
        self.assertEqual([code[pc] for pc in (cell_end, end)], [0x0b, 0x0b])
        # Break after each pointer capture and after the nested writes.
        pcs = [locations['owner'][0], start, cell, cell_end + 1, end + 1, locations['updated'][0]]
        results, stops, visible = self.debugger_values(locations, pcs, [4], offsets)
        self.assertEqual(results, [24])
        self.assertEqual(stops, pcs)
        self.assertEqual(visible[0]['owner'], 4)
        self.assertEqual(visible[1:5], [
            {'target': 4, 'shared': 7, 'alias': 4},
            {'target': 11, 'shared': 7, 'alias': 11, 'cell': 11},
            {'target': 12, 'shared': 7, 'alias': 12},
            {'target': 12, 'shared': 7},
        ])
        self.assertEqual(visible[-1]['owner'], 12)

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_view_and_immutable_element_alias_follow_each_iteration(self):
        source = self.root / 'main.crk'
        source.write_text(VIEW)
        offsets = {}
        locations = self.debugger_locations(source, 1, offsets)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        pointer, = info.split('DW_TAG_pointer_type')[1:]
        self.assertRegex(pointer.split('DW_TAG_structure_type')[0], r'DW_AT_type\s+\(0x[0-9a-f]+ "Row"\)')
        view = pointer.split('DW_TAG_subprogram')[0]
        self.assertIn('"[]Row"', view)
        self.assertRegex(view, r'DW_AT_byte_size\s+\(16\)')
        data, length = view.split('DW_TAG_member')[1:]
        self.assertIn('"data"', data)
        self.assertIn('"len"', length)
        self.assertRegex(data, r'DW_AT_data_member_location\s+\(0\)')
        self.assertRegex(length, r'DW_AT_data_member_location\s+\(8\)')
        self.assertRegex(length, r'DW_AT_type\s+\(0x[0-9a-f]+ "usize"\)')
        function, = [f for f in info.split('DW_TAG_subprogram') if '"sum"' in f]
        param = function.split('DW_TAG_formal_parameter')[1].split('DW_TAG_')[0]
        self.assertIn('"items"', param)
        self.assertRegex(param, r'DW_AT_type\s+\(0x[0-9a-f]+ "\[\]Row"\)')
        self.assertIn('DW_OP_WASM_location 0x0 0x0, DW_OP_plus_uconst 0x0', param)
        self.assertIn('"entry"', function)
        self.assertEqual(offsets['entry'], 0)
        start, end, _ = locations['entry']
        self.assertEqual(dict(sections(self.original.read_bytes()))[10][end], 0x0b)
        results, stops, visible = self.debugger_values(locations, [start], [37], offsets)
        self.assertEqual(results, [42])
        self.assertEqual(stops, [start, start])
        self.assertEqual([row['entry'] for row in visible], [37, 5])

    def test_direct_borrows_and_frame_copied_record_parameter(self):
        source = self.root / 'main.crk'
        source.write_text("""type Flat { value: i32 }
type Nested { value: i32, item: Flat }

fn read(removed: ref Flat) -> i32 { return removed.value }

fn inspect(nested: ref Nested, mutable: mut Flat, copied: Flat) -> i32 {
    while mutable.value < 0 { mutable.value = nested.value }
    return read(ref copied)
}

export extern "C" fn score(x: i32) -> i32 {
    let a = Nested { value: 1, item: Flat { value: 2 } }
    mut b = Flat { value: x }
    return inspect(ref a, mut b, a.item)
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        info = sections(self.original.read_bytes())[-1][1]
        for name in (b'nested', b'mutable'):
            self.assertIn(b'\x0a' + name + b'\0', info)
        self.assertIn(b'\x04copied\0', info)
        # The expanded read uses the forwarded address of its shared record.
        self.assertIn(b'\x0bremoved\0', info)
        self.assertEqual(info.count(b'\x0cFlat\0'), 1)
        self.assertEqual(info.count(b'\x0cNested\0'), 1)

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_debugger_reads_shared_record_members_after_hidden_result_slot(self):
        source = self.root / 'main.crk'
        source.write_text(RECORD)
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        record, = info.split('DW_TAG_structure_type')[1:]
        header, *members = record.split('DW_TAG_subprogram')[0].split('DW_TAG_member')
        self.assertIn('"Reading"', header)
        self.assertRegex(header, r'DW_AT_byte_size\s+\(512\)')
        offsets, types = {}, {}
        for member in members:
            name = re.search(r'DW_AT_name\s+\("([^"]+)"\)', member)[1]
            types[name] = re.search(r'DW_AT_type\s+\(0x[0-9a-f]+ "([^"]+)"\)', member)[1]
            offsets[name] = int(re.search(r'DW_AT_data_member_location\s+\((\d+)\)', member)[1])
        self.assertEqual(types, {'active': 'bool', 'value': 'i32', 'delta': 'i16', 'bias': 'i32'})
        self.assertEqual(offsets, {'active': 0, 'value': 256, 'delta': 260, 'bias': 264})

        function, = [f for f in info.split('DW_TAG_subprogram') if '"adjust"' in f]
        parameter = function.split('DW_TAG_formal_parameter')[1].split('DW_TAG_')[0]
        self.assertIn('"reading"', parameter)
        self.assertRegex(parameter, r'DW_AT_type\s+\(0x[0-9a-f]+ "Reading"\)')
        self.assertNotIn('DW_OP_stack_value', parameter)
        match = re.search(r'DW_OP_WASM_location 0x0 (0x[0-9a-f]+), DW_OP_plus_uconst (0x[0-9a-f]+)', parameter)
        slot, offset = (int(value, 16) for value in match.groups())
        self.assertEqual((slot, offset), (1, 0))
        low, high = [int(re.search(rf'DW_AT_{attr}_pc\s+\((0x[0-9a-f]+)\)', function)[1], 16)
                     for attr in ('low', 'high')]
        pc = int(re.search(r'\[(0x[0-9a-f]+),', function.split('DW_TAG_variable')[1])[1], 16)
        # Break at the loop guard. The local changes on a backedge, but
        # reading.value still holds the original negative input.
        code = dict(sections(self.original.read_bytes()))[10]
        self.assertEqual(code[pc:pc + 4], bytes.fromhex('02 40 03 40'))
        pc += 4
        locations = {name: (low, high, slot) for name in offsets}
        getters = {'bool': 'getUint8', 'i32': 'getInt32', 'i16': 'getInt16'}
        results, stops, visible = self.debugger_values(locations, [pc], [37, -5], offsets,
                                                       {name: getters[ty] for name, ty in types.items()})
        self.assertEqual(results, [37, 9])
        self.assertEqual(stops, [pc] * 3)
        self.assertEqual(visible, [{'active': 1, 'value': x, 'delta': -2, 'bias': 9} for x in (37, -5, -5)])

    def test_shared_parameter_requires_wasm32_address_and_ends_on_overwrite(self):
        module = Module()
        fn = module.declare_function(('i32', 'i64'), None)
        module.define_function(fn, (), bytes.fromhex('41 00 21 00'), [(0, 'main.crk', 2)])
        module.set_debug_data({fn: 'entry'}, {fn: {0: 'wide', 1: 'bad'}})
        bindings = {b'entry': ({}, {b'wide': BorrowedScalar('u64'), b'bad': BorrowedScalar('u64')})}
        dwarf = sections(append_dwarf(module.encode(), bindings))
        info = dwarf[-1][1]
        self.assertIn(b'\x0bwide\0', info)
        self.assertIn(b'\x07u64\0\x07\x08', info)
        self.assertIn(b'\x04bad\0', info)
        self.assertEqual(dwarf[-2][1], b'\x0a.debug_loc' + struct.pack('<IIH', 1, 3, 5)
                         + bytes.fromhex('ed 00 00 23 00') + bytes(8))

    def test_cached_parameter_range_requires_setup_and_excludes_loops_that_lend(self):
        read = bytes.fromhex('28 02 00')
        flush = bytes.fromhex('20 01 36 02 00')
        parameters = {b'count': CachedScalar('i32', 1, read, flush)}
        locals_ = bytes.fromhex('01 01 7f')
        setup = b'\x20\x00' + read + b'\x21\x01'
        # The flush after this write consumes the pointer without lending it.
        update = bytes.fromhex('41 01 21 01 20 00') + flush
        loop = bytes.fromhex('03 40 20 00 10 00 0b')
        code = locals_ + setup + update

        def parameter(body):
            return _slots(body + b'\x0b', b'\x7f', {0: b'count'}, False, {}, parameters)[0][0]

        typed = b'count', (len(locals_ + setup), len(code)), (b'i32', 0x05, 4), b'\xed\x00\x01\x9f'
        self.assertEqual(parameter(code + loop), typed)
        self.assertEqual(parameter(code + b'\x01'), (typed[0], (typed[1][0], len(code) + 2), typed[2], typed[3]))
        # A load in a branch cannot supply the initial value on both paths.
        conditional = locals_ + b'\x41\x00\x04\x40' + setup + b'\x0b' + update
        self.assertEqual(parameter(conditional), (b'count', None, None, b'\xed\x00\x00\x9f'))
        overwritten = locals_ + b'\x01\x41\x00\x21\x00' + setup + update
        self.assertEqual(parameter(overwritten), (b'count', (3, 6), None, b'\xed\x00\x00\x9f'))

    def test_cached_parameter_lend_requires_matching_flush_and_reload(self):
        read = bytes.fromhex('28 02 00')
        flush = bytes.fromhex('20 01 36 02 00')
        parameters = {b'count': CachedScalar('i32', 1, read, flush)}
        local = bytes.fromhex('ed 00 01 9f')
        address = bytes.fromhex('ed 00 00 23 00')
        setup = b'\x20\x00' + read + b'\x21\x01'
        save = b'\x20\x00' + flush
        lend = bytes.fromhex('20 00 10 80 01')  # multi-byte callee index
        prefix = bytes.fromhex('01 01 7f') + setup
        low = len(prefix)

        def parameter(code):
            return _slots(prefix + code + b'\x0b', b'\x7f', {0: b'count'}, False, {}, parameters)[0][0]

        middle = low + len(save)
        end = middle + len(lend + setup)
        for reload in (setup, setup[:-2] + b'\x22\x01'):
            self.assertEqual(parameter(save + lend + reload)[3],
                             [(low, middle, local), (middle, end, address), (end, end + 1, local)])
        for reload in (b'', b'\x01' + setup, setup[:-1] + b'\x02', setup.replace(read, b'\x28\x02\x04')):
            with self.subTest(reload=reload):
                self.assertEqual(parameter(save + lend + reload)[1:], ((low, middle), (b'i32', 5, 4), local))
        self.assertEqual(parameter(b'\x01' + lend + setup)[1], (low, low + 1))
        # One later unmatched lend cuts off even the verified ranges inside the loop.
        loop = bytes.fromhex('03 40') + save + lend + setup + lend + b'\x0b'
        self.assertEqual(parameter(b'\x01' + loop)[1:], ((low, low + 1), (b'i32', 5, 4), local))

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_debugger_follows_cached_parameter_through_loop_and_final_lend(self):
        source = self.root / 'main.crk'
        source.write_text("""fn increment(value: mut i32) {
    value = int.wrapping_add(value, 3)
    if value < 0 { increment(mut value) }
}

fn advance(count: mut i32) -> i32 {
    while count < 10 {
        increment(mut count)
        count = int.wrapping_add(count, 1)
    }
    increment(mut count)
    return count
}

export extern "C" fn score(x: i32) -> i32 {
    mut n = x
    return advance(mut n)
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        advance, = [f for f in info.split('DW_TAG_subprogram') if '"advance"' in f]
        parameter, = advance.split('DW_TAG_formal_parameter')[1:]
        self.assertIn('"count"', parameter)
        rows = re.findall(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): DW_OP_WASM_location 0x0 '
                          r'(0x[0-9a-f]+), DW_OP_(stack_value|plus_uconst 0x0)', parameter)
        self.assertEqual([op for *_, op in rows], ['stack_value', 'plus_uconst 0x0'] * 2 + ['stack_value'])
        locations = {str(i): tuple(int(v, 16) for v in row[:3]) for i, row in enumerate(rows)}
        spans = list(locations.values())
        self.assertEqual([item[1] for item in spans[:-1]], [item[0] for item in spans[1:]])
        self.assertEqual(spans[-1][1], int(re.search(r'DW_AT_high_pc\s+\((0x[0-9a-f]+)\)', advance)[1], 16))
        code = dict(sections(self.original.read_bytes()))[10]
        # Pause after each callee returns, before the cache has been updated.
        pcs = []
        for i in (1, 3):
            start, end, pointer = spans[i]
            self.assertEqual(pointer, 0)
            self.assertEqual(code[start:start + 3], b'\x20\x00\x10')
            reload = code.index(b'\x20\x00', start + 3, end)
            pcs.extend([reload, end])
        results, stops, visible = self.debugger_values(locations, pcs, [3, 12], {'1': 0, '3': 0})
        self.assertEqual(results, [14, 15])
        self.assertEqual(stops, pcs[:2] * 2 + pcs[2:] * 2)
        self.assertEqual(visible, [{'1': 6}, {'2': 6}, {'1': 10}, {'2': 10},
                                   {'3': 14}, {'4': 14}, {'3': 15}, {'4': 15}])

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_debugger_reads_mutable_bindings_after_inlined_and_indirect_calls(self):
        source = self.root / 'main.crk'
        fixture = """fn bump(value: mut i32, local: mut i32) -> i32 {
    let offsets = [2]i32 { 3, 5 }
    value = int.wrapping_add(value, offsets[0])
    local = int.wrapping_add(local, offsets[1])
    return value
}

fn identity(value: i32) -> i32 { return value }
fn initialize(value: i32) -> i32 { return value }

fn advance(count: mut i32) -> i32 {
    while count < 0 { count = 0 }
    mut local = initialize(count)
    let invoke = identity
    let reported = invoke(bump(mut count, mut local))
    return int.wrapping_add(reported, int.wrapping_add(count, local))
}

export extern "C" fn score(x: i32) -> i32 {
    mut n = x
    return advance(mut n)
}
"""
        for indirect in (False, True):
            with self.subTest(indirect=indirect):
                source.write_text(fixture if indirect else fixture.replace('    let invoke = identity\n', '').replace(
                    'invoke(bump(mut count, mut local))', 'bump(mut count, mut local)'))
                build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
                subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)
                info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                                      text=True, check=True, timeout=20).stdout
                advance, = [f for f in info.split('DW_TAG_subprogram') if '"advance"' in f]
                for callee in ("bump", "initialize"):
                    entry, = [f for f in info.split('DW_TAG_subprogram')[1:] if f'DW_AT_name\t("{callee}")' in f]
                    self.assertEqual("DW_AT_inline" in entry, not indirect)
                slots = {}
                offsets = {}
                concrete = advance.split('DW_TAG_inlined_subroutine')[0]
                for entry in re.split(r'DW_TAG_(?:formal_parameter|variable)', concrete)[1:]:
                    label = re.search(r'DW_AT_name\s+\("([^"]+)"\)', entry)[1]
                    rows = re.findall(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): DW_OP_WASM_location 0x0 '
                                      r'(0x[0-9a-f]+), DW_OP_(stack_value|plus_uconst 0x0)', entry)
                    if label == 'count':
                        self.assertEqual([row[-1] for row in rows], ['stack_value', 'plus_uconst 0x0', 'stack_value'])
                        labels = ['before', 'lent', 'after']
                    else:
                        labels = [label]
                    self.assertEqual(len(labels), len(rows))
                    for key, (low, high, slot, kind) in zip(labels, rows):
                        slots[key] = tuple(int(value, 16) for value in (low, high, slot))
                        if kind == 'plus_uconst 0x0':
                            offsets[key] = 0

                pcs = [slots['lent'][0], slots['after'][0], slots['reported'][0]]
                result, stops, visible = self.debugger_values(slots, pcs, [4], offsets)
                self.assertEqual(result, [23])
                self.assertEqual(stops, pcs)
                self.assertEqual(visible, [
                    {'lent': 4, 'local': 4}, {'after': 7, 'local': 9},
                    {'after': 7, 'local': 9, 'reported': 7},
                ])

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_debugger_reads_cached_and_memory_backed_mutable_parameters(self):
        source = self.root / 'main.crk'
        source.write_text("""import "base:ptr"

fn advance(cached: mut i32, direct: mut i32) -> i32 {
    while cached < 3 {
        cached += 1
        unsafe {
            let at = ptr.of_mut(mut direct)
            ptr.write(at, ptr.read(at) + 2)
        }
    }
    return cached + direct
}

export extern "C" fn score(x: i32) -> i32 {
    mut n = x
    mut base: i32 = 10
    return advance(mut n, mut base)
}
""")
        options = dict(trap_reports=True, line_table=True)
        checker = checked(source)
        build(checker, self.root / 'out', **options)
        plain = self.original.read_bytes()
        build(checker, self.root / 'out', dwarf=True, **options)
        dwarf = self.original.read_bytes()
        self.assertTrue(dwarf.startswith(plain))
        self.assertEqual(dwarf, append_debug_line(plain, source=source))
        subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        advance, = [f for f in info.split('DW_TAG_subprogram') if '"advance"' in f]
        cached, direct = advance.split('DW_TAG_formal_parameter')[1:]
        for name, parameter in [('cached', cached), ('direct', direct)]:
            self.assertIn(f'"{name}"', parameter)
            self.assertRegex(parameter, r'DW_AT_type\s+\(0x[0-9a-f]+ "i32"\)')
        cached_loc = re.search(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): '
                               r'DW_OP_WASM_location 0x0 (0x[0-9a-f]+), DW_OP_stack_value', cached)
        start, end, cache = (int(value, 16) for value in cached_loc.groups())
        memory_loc = re.search(r'DW_OP_WASM_location 0x0 (0x[0-9a-f]+), DW_OP_plus_uconst (0x[0-9a-f]+)', direct)
        pointer, offset = (int(value, 16) for value in memory_loc.groups())
        self.assertNotIn('DW_OP_stack_value', direct)
        # Immediately after setup, skip the structural block and loop to
        # place a breakpoint at the guard on every iteration.
        code = dict(sections(dwarf))[10]
        self.assertEqual(code[start:start + 4], bytes.fromhex('02 40 03 40'))
        pc = start + 4
        low, high = [int(re.search(rf'DW_AT_{attr}_pc\s+\((0x[0-9a-f]+)\)', advance)[1], 16)
                     for attr in ('low', 'high')]
        self.assertEqual(end, high)
        results, stops, visible = self.debugger_values({'cached': (start, end, cache),
                                                       'direct': (low, high, pointer)},
                                                      [pc], [1, 4], {'direct': offset})
        self.assertEqual(results, [17, 14])
        self.assertEqual(stops, [pc] * 4)
        self.assertEqual(visible, [{'cached': 1, 'direct': 10}, {'cached': 2, 'direct': 12},
                                   {'cached': 3, 'direct': 14}, {'cached': 4, 'direct': 10}])

    def test_only_unchanged_named_parameter_slots_have_whole_body_locations(self):
        module = Module()
        module.import_function('host', 'read', (), None)
        body = module.declare_function(('i32',) * 129, None)
        # Reassign parameters 1 and 2. The unnamed first parameter models a
        # hidden return pointer. Slot 129 is a local with no lexical lifetime.
        code = b'\x41\x00\x21\x01\x41\x01\x22\x02\x1a'
        module.define_function(body, ('i32',), code, [(0, 'main.crk', 2)])
        module.set_debug_data({body: 'entry'}, {body: {
            1: 'overwritten', 2: 'reused', 128: 'stable', 129: 'temporary'}})
        binary = append_debug_line(module.encode())
        info = sections(binary)[-1][1]
        self.assertIn(b'stable\0\x05\xed\x00\x80\x01\x9f', info)
        self.assertNotIn(b'temporary', info)
        # Each prefix starts after the three-byte local declarations. Stop
        # before local.set and local.tee, at offsets 2 and 6 into the code.
        self.assertIn(b'\x05overwritten\0' + struct.pack('<I', 0), info)
        self.assertIn(b'\x05reused\0' + struct.pack('<I', 22), info)
        loc = sections(binary)[-2][1]
        self.assertEqual(loc, b'\x0a.debug_loc'
                         + struct.pack('<IIH', 3, 5, 4) + b'\xed\0\x01\x9f' + bytes(8)
                         + struct.pack('<IIH', 3, 9, 4) + b'\xed\0\x02\x9f' + bytes(8))
        module.set_debug_data({body: 'entry'}, {body: {1: 'bad\0name'}})
        with self.assertRaisesRegex(ValueError, 'invalid local name'):
            append_debug_line(module.encode())

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_location_stops_before_outer_loop_and_respects_cu_base(self):
        module = Module()
        first = module.declare_function(('i32',), None)
        second = module.declare_function(('i32', 'i32'), None)
        # A first-instruction loop leaves no safe prefix for this parameter.
        loop = bytes.fromhex('03 40 41 00 21 00 0b')
        module.define_function(first, (), loop, [(0, 'main.crk', 2)])
        # nop, loop, block, nested loop writing slot 0, end block,
        # br_if back to the outer loop, end loop, write slot 1.
        code = b'\x01\x03\x40\x02\x40' + loop + bytes.fromhex('0b 20 01 0d 00 0b 41 00 21 01')
        module.define_function(second, (), code, [(0, 'main.crk', 6)])
        module.set_debug_data({first: 'first', second: 'second'},
                              {first: {0: 'no_prefix'}, second: {0: 'inside', 1: 'after'}})
        self.probe.write_bytes(append_debug_line(module.encode()))
        subprocess.run([DUMP, '--verify', self.probe], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.probe], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        self.assertNotIn('no_prefix', info)
        # Code payload starts with one count byte. The first body has a
        # length byte, zero locals byte, loop and final end. The second body
        # contributes a length byte and a zero locals byte before its code.
        start = 1 + (1 + 1 + len(loop) + 1) + 2
        locations = re.findall(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): '
                               r'DW_OP_WASM_location 0x0 (0x[0-9a-f]+), DW_OP_stack_value', info)
        self.assertEqual([tuple(int(v, 16) for v in loc) for loc in locations],
                         [(start, start + 1, 0), (start, start + len(code) - 2, 1)])

    def test_undecodable_body_keeps_lines_without_guessing_locations(self):
        # The structural decoder knows v128.const. Adding i8x16.popcnt
        # keeps the body valid Wasm but takes it outside the emitted subset.
        for instruction, supported in ((b'', True), (b'\xfd\x62', False)):
            with self.subTest(supported=supported):
                module = Module()
                body = module.declare_function(('i32',), None)
                code = b'\xfd\x0c' + bytes(16) + instruction + b'\x1a'
                module.define_function(body, (), code, [(0, 'main.crk', 2)])
                module.set_debug_data({body: 'entry'}, {body: {0: 'argument'}})
                info = sections(append_debug_line(module.encode()))[-1][1]
                self.assertIn(b'entry\0', info)
                self.assertEqual(b'argument\0' in info, supported)

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_llvm_reads_named_parameter_locations_in_compiled_crank(self):
        info = subprocess.run([DUMP, '--debug-info', self.probe], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        functions = [f for f in info.split('DW_TAG_subprogram')[1:] if 'DW_AT_low_pc' in f]
        self.assertEqual(len(functions), 2)
        for function in functions:
            self.assertEqual(function.count('DW_TAG_formal_parameter'), 1)
            parameter = function.split('DW_TAG_formal_parameter')[1]
            self.assertRegex(parameter, r'DW_AT_name\s+\("x"\)')
            self.assertRegex(parameter, r'DW_AT_location\s+\(DW_OP_WASM_location 0x0 0x0, DW_OP_stack_value\)')

    def test_source_locals_require_a_matching_module(self):
        source = self.root / 'main.crk'
        extended = append_debug_line(self.binary, source=source)
        self.assertTrue(extended.startswith(self.binary))
        info = sections(extended)[-1][1]
        for name in (b'n', b'a', b'b'):
            self.assertIn(b'\x08' + name + b'\0', info)
        self.assertNotIn(b'wasm.local[', extended)
        source.write_text(SOURCE.replace('x, 1', 'x, 2'))
        with self.assertRaisesRegex(ValueError, 'does not reproduce'):
            append_debug_line(self.binary, source=source)

    def test_source_locations_need_expected_unconditional_writes_and_matching_carrier(self):
        # Slot 0 has one initializer, plus one store per source assignment.
        def variables(code, ty='i32', writes=1):
            body = bytes.fromhex('01 01 7f ' + code + ' 0b')
            return _slots(body, (), {}, False, {0: (b'value', ty, [()] * writes, False)})[2]

        write = '41 07 21 00'
        self.assertEqual(variables(write), {0: (b'value', (b'i32', 5, 4), (7, 8))})
        self.assertEqual(variables(write, 'i64'), {})
        self.assertEqual(variables('20 00 1a'), {})
        self.assertEqual(variables(write + ' ' + write), {})
        self.assertEqual(variables('41 01 04 40 ' + write + ' 0b'), {})
        self.assertEqual(variables('03 40 ' + write + ' 0b'), {})
        pair = write + ' ' + write
        self.assertEqual(variables(pair, writes=2), {0: (b'value', (b'i32', 5, 4), (7, 12))})
        self.assertEqual(variables(pair, writes=3), {})
        self.assertEqual(variables(pair + ' ' + write, writes=2), {})
        self.assertEqual(variables(write + ' 41 01 04 40 ' + write + ' 0b', writes=2), {})
        self.assertEqual(variables('03 40 ' + write + ' 0b ' + write, writes=2), {})

    def test_branch_local_and_cross_scope_mutation_are_visible(self):
        source = self.root / 'main.crk'
        source.write_text("""export extern "C" fn pick(x: u64) -> u64 {
    mut changed = x
    let saved = int.wrapping_add(changed, 1)
    return saved
}

export extern "C" fn branch(x: u64) -> u64 {
    mut conditional = x
    if x > 0 {
        let nested = int.wrapping_add(x, 2)
        conditional = nested
    }
    return conditional
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True)
        info = sections(append_debug_line(self.original.read_bytes(), source=source))[-1][1]
        self.assertIn(b'\x08saved\0', info)
        self.assertIn(b'\x07u64\0\x07\x08', info)
        self.assertIn(b'\x08changed\0', info)
        self.assertIn(b'\x08nested\0', info)
        self.assertIn(b'\x08conditional\0', info)

    def test_assignment_paths_must_match_and_stay_inside_the_declaration(self):
        def variables(code, paths):
            body = bytes.fromhex('01 01 7f ' + code + ' 0b')
            return _slots(body, (), {}, False, {0: (b'value', 'i32', paths, False)})[2]

        write = '41 07 21 00'
        first = '41 01 04 40 ' + write + ' 0b'
        # A same-count rewrite changing which arm contains the update is unsafe.
        self.assertTrue(variables(write + ' ' + first, [(), (4,)]))
        self.assertFalse(variables(write + ' ' + first, [(), (5,)]))
        self.assertFalse(variables(first, [(), (4,)]))
        # Equal opcode paths in separate branches still have distinct PCs.
        self.assertFalse(variables(first + ' 41 01 04 40 ' + first + ' 0b', [(4,), (4, 4)]))

    def debugger_locations(self, source, block_count, frame_offsets=None):
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        self.assertEqual(info.count('DW_TAG_lexical_block'), block_count)
        locations = {}
        for variable in info.split('DW_TAG_variable')[1:]:
            variable = variable.split('DW_TAG_')[0]
            name = re.search(r'DW_AT_name\s+\("([^"]+)"\)', variable)[1]
            match = re.search(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): DW_OP_WASM_location 0x0 (0x[0-9a-f]+)', variable)
            locations[name] = tuple(int(v, 16) for v in match.groups())
            offset = re.search(r'DW_OP_plus_uconst (0x[0-9a-f]+)', variable)
            if offset:
                self.assertNotIn('DW_OP_stack_value', variable)
                frame_offsets[name] = int(offset[1], 16)
        return locations

    def debugger_values(self, locations, pcs, inputs, frame_offsets=None, getters=None):
        script = """
import {Session} from 'node:inspector';
import {readFileSync} from 'node:fs';
const [path, pcs, inputs, frameData] = process.argv.slice(1);
const addresses = JSON.parse(frameData);
const session = new Session();
session.connect();
session.post('Debugger.enable');
const snapshots = [];
let base;
session.on('Debugger.scriptParsed', ({params: script}) => {
    if (script.scriptLanguage !== 'WebAssembly') return;
    base = script.codeOffset;
    for (const pc of JSON.parse(pcs)) {
        const location = {scriptId: script.scriptId, lineNumber: 0, columnNumber: base + pc};
        session.post('Debugger.setBreakpoint', {location});
    }
});
session.on('Debugger.paused', ({params: {callFrames: [frame]}}) => {
    const {objectId} = frame.scopeChain.find(s => s.type === 'local').object;
    // Inspector returns locals as JSON. Preserve i64 locals losslessly.
    const functionDeclaration = `function () {
        return Object.values(this).map(({value}) => typeof value === 'bigint' ? String(value) : value);
    }`;
    session.post('Runtime.callFunctionOn', {objectId, functionDeclaration, returnByValue: true},
                 (_, {result}) => {
                     const pc = frame.location.columnNumber - base;
                     const vars = {};
                     for (const [name, [lo, hi, slot, offset, getter]] of Object.entries(addresses)) {
                         if (lo <= pc && pc < hi)
                             vars[name] = new DataView(memory.buffer)[getter](result.value[slot] + offset, true);
                     }
                     snapshots.push([pc, result.value, vars]);
                 });
    session.post('Debugger.resume');
});
const {score, memory} = new WebAssembly.Instance(new WebAssembly.Module(readFileSync(path))).exports;
console.log(JSON.stringify([JSON.parse(inputs).map(x => score(x)), snapshots]));
session.disconnect();
"""
        addresses = {name: (*locations[name], offset, (getters or {}).get(name, 'getInt32'))
                     for name, offset in (frame_offsets or {}).items()}
        result = subprocess.run(['node', '--input-type=module', '-e', script, self.original,
                                 json.dumps(pcs), json.dumps(inputs), json.dumps(addresses)],
                                capture_output=True, text=True, check=True, timeout=20)
        results, snapshots = json.loads(result.stdout)
        visible = [{name: slots[index] for name, (low, high, index) in locations.items() if low <= pc < high}
                   | frame_values for pc, slots, frame_values in snapshots]
        return results, [pc for pc, _, _ in snapshots], visible

    def test_range_index_requires_a_guard_read_and_exactly_two_stores(self):
        def indices(guard, extra=''):
            body = bytes.fromhex('01 01 7f 41 00 21 00 02 40 03 40 ' + guard
                                 + ' 20 00 41 01 6a 21 00 ' + extra + ' 0c 00 0b 0b 0b')
            return _slots(body, (), {}, False, {0: (b'i', 'i32', [(), (2, 3)], True)})[2]

        guard = '20 00 41 03 4e 0d 01'  # i >= 3, br_if 1
        self.assertEqual(indices(guard), {0: (b'i', (b'i32', 5, 4), (18, 23))})
        self.assertFalse(indices(''))
        self.assertFalse(indices('41 00 0d 01'))
        self.assertFalse(indices(guard, '41 00 21 00'))

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_debugger_reads_range_index_and_latched_body_across_continue(self):
        source = self.root / 'main.crk'
        source.write_text("""export extern "C" fn score(limit: i32) -> i32 {
    mut sum: i32 = 0
    for i in 0..limit {
        if i == 1 { continue }
        let piece = int.wrapping_add(i, 2)
        sum = int.wrapping_add(sum, piece)
    }
    return sum
}
""")
        locations = self.debugger_locations(source, 2)
        self.assertEqual(set(locations), {'sum', 'i', 'piece'})
        entry, step, index = locations['i']
        init, leave, _ = locations['piece']
        self.assertTrue(entry < init < leave < step)
        code = dict(sections(self.original.read_bytes()))[10]
        self.assertEqual(code[entry - 2:entry], bytes([0x0d, 1]))  # br_if 1
        self.assertEqual(code[step:step + 2], bytes([0x21, index]))
        # A block is structural. V8 stops at the first instruction inside.
        self.assertEqual(code[entry:entry + 2], bytes([0x02, 0x40]))
        entry += 2
        results, stops, visible = self.debugger_values(locations, [entry, init, step], [0, 3])
        self.assertEqual(results, [0, 6])
        self.assertEqual(stops, [entry, init, step, entry, step, entry, init, step])
        self.assertEqual(visible, [
            {'sum': 0, 'i': 0}, {'sum': 0, 'i': 0, 'piece': 2}, {'sum': 2},
            {'sum': 2, 'i': 1}, {'sum': 2},
            {'sum': 2, 'i': 2}, {'sum': 2, 'i': 2, 'piece': 4}, {'sum': 6},
        ])

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_debugger_reads_match_payload_only_inside_its_arm(self):
        source = self.root / 'main.crk'
        source.write_text("""enum Maybe { None, Some(i32) }

export extern "C" fn score(x: i32) -> i32 {
    let value = Maybe.Some(x)
    mut sum: i32 = 0
    match value {
        Maybe.Some(v) {
            let piece = int.wrapping_add(v, 2)
            sum = piece
        }
        Maybe.None { sum = 1 }
    }
    return sum
}
""")
        offsets = {}
        locations = self.debugger_locations(source, 1, offsets)
        locations['tag'] = locations.pop('value')
        offsets['tag'] = offsets.pop('value')
        self.assertEqual(set(locations), {'tag', 'sum', 'v', 'piece'})
        payload, end, _ = locations['v']
        piece, stop, _ = locations['piece']
        self.assertEqual(stop, end)
        self.assertLess(payload, piece)
        code = dict(sections(self.original.read_bytes()))[10]
        self.assertEqual(code[end], 0x05)  # else
        results, stops, visible = self.debugger_values(locations, [payload, piece], [7, -3], offsets)
        self.assertEqual(results, [9, -1])
        self.assertEqual(stops, [payload, piece] * 2)
        self.assertEqual(visible, [
            {'tag': 2, 'sum': 0, 'v': 7}, {'tag': 2, 'sum': 0, 'v': 7, 'piece': 9},
            {'tag': 2, 'sum': 0, 'v': -3}, {'tag': 2, 'sum': 0, 'v': -3, 'piece': -1},
        ])

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_debugger_reads_updated_values_in_nested_arms(self):
        source = self.root / 'main.crk'
        source.write_text("""export extern "C" fn score(x: i32) -> i32 {
    mut total = x
    if x > 0 {
        mut bonus = int.wrapping_add(x, 2)
        if x > 5 {
            let doubled = int.wrapping_add(x, x)
            bonus = int.wrapping_add(bonus, doubled)
        } else {
            let offset = int.wrapping_sub(x, 1)
            bonus = int.wrapping_add(bonus, offset)
        }
        total = int.wrapping_add(total, bonus)
    }
    return total
}
""")
        locations = self.debugger_locations(source, 3)
        # Stop just after initialization, after the inner join, and after the
        # outer join. Use the actual Wasm stack frame, with no instrumentation.
        pcs = [locations[name][0] for name in ('doubled', 'offset')]
        pcs.extend(locations[name][1] + 1 for name in ('offset', 'bonus'))
        results, stops, visible = self.debugger_values(locations, pcs, [7, 3, -1])
        self.assertEqual(results, [30, 10, -1])
        self.assertEqual(stops, [pcs[i] for i in (0, 2, 3, 1, 2, 3, 3)])
        self.assertEqual(visible, [
            {'total': 7, 'bonus': 9, 'doubled': 14}, {'total': 7, 'bonus': 23}, {'total': 30},
            {'total': 3, 'bonus': 5, 'offset': 2}, {'total': 3, 'bonus': 7}, {'total': 10},
            {'total': -1},
        ])

    def test_loop_mutations_and_nested_locals_survive_break_and_continue(self):
        source = self.root / 'main.crk'
        source.write_text("""export extern "C" fn counted(limit: i32) -> i32 {
    mut sum: i32 = 0
    mut i: i32 = 0
    while i < limit {
        i = int.wrapping_add(i, 1)
        if i < 2 { continue }
        let increment = int.wrapping_add(i, 1)
        if increment > 4 {
            let last = int.wrapping_sub(increment, 1)
            sum = int.wrapping_add(sum, last)
            break
        }
        sum = int.wrapping_add(sum, increment)
    }
    return sum
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True)
        plain = self.original.read_bytes()
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        binary = self.original.read_bytes()
        self.assertTrue(binary.startswith(plain))
        info = sections(binary)[-1][1]
        for name in (b'sum', b'i', b'increment', b'last'):
            self.assertEqual(info.count(b'\x08' + name + b'\0'), 1)
        if DUMP:
            subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)

    def test_loop_local_requires_dedicated_slot_and_same_loop(self):
        def variables(code, writes=1):
            body = bytes.fromhex('01 01 7f ' + code + ' 0b')
            return _slots(body, (), {}, False, {0: (b'value', 'u8', [(2, 3)] * writes, False)})[2]

        init = '41 07 21 00'
        loop = '02 40 03 40 ' + init + ' 0c 00 0b 0b'
        self.assertEqual(variables(loop), {0: (b'value', (b'u8', 7, 1), (11, 13))})
        self.assertEqual(variables(init), {})
        self.assertEqual(variables('03 40 ' + init + ' 0b'), {})
        self.assertEqual(variables(loop + ' ' + init, writes=2), {})
        self.assertEqual(variables(loop + ' ' + loop, writes=2), {})

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_llvm_reads_narrow_locals_at_their_source_width(self):
        source = self.root / 'main.crk'
        source.write_text("""export extern "C" fn inspect(x: i32) -> i32 {
    let small = int.truncate(i8, x)
    let wide = int.truncate(u16, x)
    let negative = small < 0
    if negative { return small as i32 }
    return wide as i32
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        for name, ty, encoding, size in [('small', 'i8', 'signed', 1), ('wide', 'u16', 'unsigned', 2),
                                         ('negative', 'bool', 'boolean', 1)]:
            with self.subTest(name=name):
                self.assertRegex(info, rf'DW_AT_name\s+\("{ty}"\)\s+DW_AT_encoding\s+\(DW_ATE_{encoding}\)'
                                       rf'\s+DW_AT_byte_size\s+\(0x0{size}\)')
                self.assertRegex(info, rf'DW_AT_name\s+\("{name}"\)\s+DW_AT_type\s+\(0x[0-9a-f]+ "{ty}"\)')

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_llvm_loop_local_begins_after_store_and_excludes_next_iteration(self):
        source = self.root / 'main.crk'
        source.write_text("""export extern "C" fn count(x: i32) -> i32 {
    let bound = int.wrapping_add(x, 1)
    mut i: i32 = 0
    while i < bound {
        let next = int.wrapping_add(i, 1)
        i = next
    }
    return i
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        outer, loop = info.split('DW_TAG_lexical_block')
        self.assertIn('"bound"', outer)
        self.assertIn('"i"', outer)  # assigned across scopes
        self.assertIn('"next"', loop)
        code = dict(sections(self.original.read_bytes()))[10]
        location = re.search(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): DW_OP_WASM_location 0x0 (0x[0-9a-f]+)', loop)
        start, stop, index = (int(value, 16) for value in location.groups())
        self.assertIn(code[start - 2], (0x21, 0x22))
        self.assertEqual(code[start - 1], index)
        self.assertEqual(code[stop - 2:stop + 1], b'\x0c\x00\x0b')  # br 0, end
        self.assertLess(code.index(b'\x03\x40'), start)

    def test_branch_location_requires_all_writes_in_the_same_arm(self):
        def variables(code, arm=4, writes=1):
            body = bytes.fromhex('01 01 7f ' + code + ' 0b')
            return _slots(body, (), {}, False, {0: (b'value', 'i32', [(arm,)] * writes, False)})[2]

        init = '41 07 21 00 01'
        then = '41 01 04 40 ' + init
        self.assertEqual(variables(then + ' 0b'), {0: (b'value', (b'i32', 5, 4), (11, 12))})
        self.assertEqual(variables(then + ' 0b', arm=5), {})
        self.assertEqual(variables(init), {})
        self.assertEqual(variables('03 40 ' + init + ' 0b'), {})
        self.assertEqual(variables(then + ' 05 ' + init + ' 0b', writes=2), {})
        self.assertEqual(variables(then + ' 0b ' + then + ' 0b', writes=2), {})

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_compiled_lexical_blocks_stop_at_else_and_end(self):
        source = self.root / 'main.crk'
        source.write_text("""export extern "C" fn choose(x: i32) -> i32 {
    if x > 0 {
        let positive = int.wrapping_add(x, 2)
        mut raised = int.wrapping_add(positive, x)
        raised = int.wrapping_add(raised, x)
        return raised
    } else {
        let negative = int.wrapping_sub(x, 1)
        return negative
    }
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True)
        plain = self.original.read_bytes()
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        binary = self.original.read_bytes()
        self.assertTrue(binary.startswith(plain))
        self.assertEqual(binary, append_debug_line(plain, source=source))
        subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        code = dict(sections(binary))[10]
        arms = info.split('DW_TAG_lexical_block')[1:]
        self.assertEqual(len(arms), 2)
        previous = 0
        for arm, names, boundary in zip(arms, [('positive', 'raised'), ('negative',)], [0x05, 0x0b]):
            low = int(re.search(r'DW_AT_low_pc\s+\((0x[0-9a-f]+)\)', arm)[1], 16)
            high = int(re.search(r'DW_AT_high_pc\s+\((0x[0-9a-f]+)\)', arm)[1], 16)
            self.assertTrue(previous < low < high)
            self.assertEqual(code[high], boundary)
            variables = arm.split('DW_TAG_variable')[1:]
            self.assertEqual(len(variables), len(names))
            for variable, name in zip(variables, names):
                self.assertIn(f'"{name}"', variable)
                match = re.search(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): DW_OP_WASM_location 0x0 (0x[0-9a-f]+)', variable)
                start, stop, index = (int(value, 16) for value in match.groups())
                self.assertTrue(low <= start < high)
                self.assertEqual(stop, high)
                self.assertEqual(code[start - 2:start], bytes([0x22, index]))
            previous = high

    def test_frame_initializer_must_remain_in_its_own_scope(self):
        init = bytes.fromhex('20 00 41 07 36 00 00')
        slot = FrameSlot(0, 1, 0, (init,))
        bindings = {slot: (b'value', 'i32', [(4,)], False)}
        setup = bytes.fromhex('01 01 7f 41 10 22 00 24 01')
        restore = bytes.fromhex('41 20 24 01 0b')
        arm = bytes.fromhex('41 01 04 40') + init + bytes.fromhex('01 0b')

        def variables(code):
            return _slots(setup + code + restore, (), {}, False, bindings)[2]

        self.assertEqual(variables(arm), {slot._replace(boundary=21): (b'value', (b'i32', 5, 4), (20, 21))})
        self.assertFalse(variables(init))
        self.assertFalse(variables(arm + arm))
        self.assertFalse(variables(bytes.fromhex('41 01 04 40 05') + init + bytes.fromhex('01 0b')))
        # A stack change without a return can invalidate every following arm.
        self.assertFalse(variables(bytes.fromhex('41 00 24 01') + arm))

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_debugger_reads_nested_frame_slots_across_return_and_loop_backedge(self):
        source = self.root / 'main.crk'
        source.write_text("""fn read(x: ref i32) -> i32 { return x }

export extern "C" fn score(x: i32) -> i32 {
    mut total: i32 = 0
    if x < 0 {
        let negative = x
        return read(ref negative)
    } else {
        mut i: i32 = 0
        while i < x {
            let item = int.wrapping_add(i, 2)
            total = int.wrapping_add(total, read(ref item))
            if i > 0 {
                mut bonus = i
                bonus = int.wrapping_add(bonus, 5)
                total = int.wrapping_add(total, read(ref bonus))
            }
            i = int.wrapping_add(i, 1)
        }
    }
    return total
}
""")
        offsets = {}
        locations = self.debugger_locations(source, 4, offsets)
        self.assertEqual(offsets, {'negative': 0, 'item': 4, 'bonus': 8})
        early, restore, _ = locations['negative']
        index, join, _ = locations['i']
        item, loop_end, _ = locations['item']
        bonus, arm_end, _ = locations['bonus']
        code = dict(sections(self.original.read_bytes()))[10]
        self.assertEqual(code[restore:restore + 3], bytes([0x24, 1, 0x0f]))
        self.assertTrue(restore < index < item < bonus < arm_end < loop_end < join)
        self.assertEqual([code[pc] for pc in (arm_end, loop_end, join)], [0x0b] * 3)
        guard = code.index(b'\x03\x40', index, item) + 2
        updated = code.index(bytes([0x36, 0, offsets['bonus']]), bonus, arm_end) + 3
        pcs = [early, restore, guard, item, bonus, updated, arm_end + 1, join + 1]
        results, stops, visible = self.debugger_values(locations, pcs, [-3, 2], offsets)
        self.assertEqual(results, [-3, 11])
        self.assertEqual(stops, [early, restore, guard, item, arm_end + 1, guard, item,
                                 bonus, updated, arm_end + 1, guard, join + 1])
        self.assertEqual(visible, [
            {'total': 0, 'negative': -3}, {'total': 0},
            {'total': 0, 'i': 0}, {'total': 0, 'i': 0, 'item': 2}, {'total': 2, 'i': 0, 'item': 2},
            {'total': 2, 'i': 1}, {'total': 2, 'i': 1, 'item': 3},
            {'total': 5, 'i': 1, 'item': 3, 'bonus': 1}, {'total': 5, 'i': 1, 'item': 3, 'bonus': 6},
            {'total': 11, 'i': 1, 'item': 3}, {'total': 11, 'i': 2}, {'total': 11},
        ])

    def test_frame_locations_require_unique_initializer_base_and_restore(self):
        init = bytes.fromhex('20 00 41 07 36 00 00')
        slot = FrameSlot(0, 1, 0, (init,))
        bindings = {slot: (b'value', 'i32', [()], False)}
        setup = bytes.fromhex('01 01 7f 41 10 22 00 24 01')
        restore = bytes.fromhex('41 20 24 01 0b')

        def variables(code, tail=restore):
            return _slots(setup + code + tail, (), {}, False, bindings)[2]

        self.assertEqual(variables(init), {slot: (b'value', (b'i32', 5, 4), (16, 18))})
        self.assertFalse(variables(init + init))
        self.assertFalse(variables(init + bytes.fromhex('41 01 21 00')))
        self.assertFalse(variables(init, bytes.fromhex('0b')))
        self.assertFalse(variables(bytes.fromhex('41 01 04 40') + init + bytes.fromhex('0b')))

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_debugger_reads_address_taken_scalars_from_live_frame(self):
        source = self.root / 'main.crk'
        source.write_text("""fn read(x: ref i32) -> i32 { return x }

export extern "C" fn score(x: i32) -> i32 {
    let a = x
    mut b = int.wrapping_add(x, 2)
    let start = int.wrapping_add(read(ref a), read(ref b))
    b = int.wrapping_add(b, 5)
    let after = read(ref b)
    return int.wrapping_add(start, after)
}
""")
        offsets = {}
        locations = self.debugger_locations(source, 0, offsets)
        self.assertEqual(offsets, {'a': 0, 'b': 4})
        first, end, frame = locations['a']
        second, stop, base = locations['b']
        self.assertEqual((end, frame), (stop, base))
        self.assertLess(first, second)
        code = dict(sections(self.original.read_bytes()))[10]
        self.assertEqual(code[end], 0x24)  # stack pointer restore
        self.assertEqual(code[first - 3:first], bytes([0x36, 0, 0]))
        self.assertEqual(code[second - 3:second], bytes([0x36, 0, 4]))
        pcs = [first, second, locations['after'][0], end]
        results, stops, visible = self.debugger_values(locations, pcs, [7, -3], offsets)
        self.assertEqual(results, [30, 0])
        self.assertEqual(stops, pcs * 2)
        self.assertEqual(visible, [
            {'a': 7}, {'a': 7, 'b': 9}, {'a': 7, 'b': 14, 'start': 16, 'after': 14}, {'start': 16, 'after': 14},
            {'a': -3}, {'a': -3, 'b': -1}, {'a': -3, 'b': 4, 'start': -4, 'after': 4}, {'start': -4, 'after': 4},
        ])

    def memory_probe(self):
        source = self.root / 'main.crk'
        source.write_text(MEMORY)
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True)
        binary = self.original.read_bytes()
        build(checked(source), self.root / 'dwarf', trap_reports=True, line_table=True, dwarf=True)
        extended = (self.root / 'dwarf/module.wasm').read_bytes()
        self.assertEqual(extended, append_debug_line(binary, source=source))
        self.assertTrue(extended.startswith(binary))
        self.probe.write_bytes(extended)
        return binary, extended

    def test_memory_module_shows_address_taken_scalars_but_omits_unmatched_initializer(self):
        _, extended = self.memory_probe()
        info = sections(extended)[-1][1]
        for name in (b'total', b'twice', b'pinned'):
            self.assertIn(b'\x08' + name + b'\0', info)
        for name in (b'data', b'wasm.local['):
            self.assertNotIn(name, info)

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_llvm_reads_promoted_slots_with_and_without_a_frame(self):
        binary, _ = self.memory_probe()
        subprocess.run([DUMP, '--verify', self.probe], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.probe], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        code, = [bytes(payload) for kind, payload in sections(binary) if kind == 10]
        functions = [f for f in info.split('DW_TAG_subprogram')[1:] if 'DW_AT_low_pc' in f]
        self.assertEqual(len(functions), 2)
        for function, (name, ty, count) in zip(functions, [('total', 'i32', 2), ('twice', 'i64', 1)]):
            low = int(re.search(r'DW_AT_low_pc\s+\((0x[0-9a-f]+)\)', function)[1], 16)
            high = int(re.search(r'DW_AT_high_pc\s+\((0x[0-9a-f]+)\)', function)[1], 16)
            variables = function.split('DW_TAG_variable')[1:]
            self.assertEqual(len(variables), 2 if name == 'total' else 1)
            variable, = [v for v in variables if f'"{name}"' in v]
            self.assertIn(f'"{ty}"', variable)
            # Slot 0 is x. Frame base and saved SP reserve 1 and 2 even
            # when the frame prologue and epilogue have been optimized out.
            self.assertEqual(code.count(b'\x22\x03', low, high), count)
            start = code.index(b'\x22\x03', low, high) + 2
            locations = re.findall(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): DW_OP_WASM_location 0x0 (0x[0-9a-f]+)', variable)
            self.assertEqual([tuple(int(v, 16) for v in loc) for loc in locations], [(start, high, 3)])

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_memory_module_runs_with_source_locations(self):
        self.memory_probe()
        script = """
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
for (const path of process.argv.slice(1)) {
    const {instance} = await WebAssembly.instantiate(readFileSync(path));
    for (const x of [0, -7, 42, -2147483648, 2147483647]) {
        assert.equal(instance.exports.step(x), (x + 4) | 0);
    }
    for (const x of [0n, -7n, 42n, -(1n << 63n), (1n << 63n) - 1n]) {
        assert.equal(instance.exports.doubled(x), BigInt.asIntN(64, x * 2n));
    }
}
"""
        subprocess.run(['node', '--input-type=module', '-e', script, self.original, self.probe],
                       check=True, timeout=20)

    def test_mutable_slots_and_usize_use_source_types(self):
        source = self.root / 'main.crk'
        source.write_text(MUTABLE)
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True)
        extended = append_debug_line(self.original.read_bytes(), source=source)
        info = sections(extended)[-1][1]
        self.assertIn(b'\x07usize\0\x07\x08', info)
        for name in (b'total', b'saved', b'current'):
            self.assertEqual(info.count(b'\x08' + name + b'\0'), 1)
        self.assertNotIn(b'wasm.local[', info)

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_mutable_location_spans_updates_starting_after_first_tee(self):
        source = self.root / 'main.crk'
        source.write_text(MUTABLE)
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True)
        binary = self.original.read_bytes()
        self.probe.write_bytes(append_debug_line(binary, source=source))
        subprocess.run([DUMP, '--verify', self.probe], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.probe], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        code, = [bytes(payload) for kind, payload in sections(binary) if kind == 10]
        step = info.split('DW_TAG_subprogram')[1]
        low = int(re.search(r'DW_AT_low_pc\s+\((0x[0-9a-f]+)\)', step)[1], 16)
        high = int(re.search(r'DW_AT_high_pc\s+\((0x[0-9a-f]+)\)', step)[1], 16)
        total = step.split('DW_TAG_variable')[1]
        self.assertIn('"total"', total)
        self.assertIn('"i32"', total)
        # Each read of total directly follows a write. Optimization folds
        # those pairs into three tees. All three target the same source slot.
        self.assertEqual(code.count(b'\x22\x01', low, high), 3)
        start = code.index(b'\x22\x01', low, high) + 2
        locations = re.findall(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): DW_OP_WASM_location 0x0 (0x[0-9a-f]+)', total)
        self.assertEqual([tuple(int(v, 16) for v in loc) for loc in locations], [(start, high, 1)])

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_a_wide_constant_of_an_inlined_call_has_a_location(self):
        source = self.root / 'main.crk'
        source.write_text("""fn next(value: i64) -> i64 {
    let result = int.wrapping_add(value, 1)
    return result
}
export extern "C" fn wide() -> i64 { return next(-5000000000) }
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        self.assertIn('DW_OP_consts -5000000000, DW_OP_stack_value', info)

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_inline_scopes_expose_nested_calls_and_reused_live_locals(self):
        source = self.root / 'main.crk'
        source.write_text("""import mathlib.{middle}

export extern "C" fn score(input: i32) -> i32 {
    let first = middle(input)
    let second = middle(12)
    return int.wrapping_add(first, second)
}
""")
        (self.root / 'mathlib.crk').write_text("""fn leaf(value: i32) -> i32 {
    mut incremented = value
    incremented = int.wrapping_add(incremented, 3)
    return int.wrapping_add(incremented, 1)
}

pub fn middle(input: i32) -> i32 {
    let computed = leaf(input)
    return int.wrapping_add(computed, 1)
}
""")
        build(checked(source), self.root / 'out', trap_reports=True, line_table=True, dwarf=True)
        subprocess.run([DUMP, '--verify', self.original], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        calls = info.split('DW_TAG_inlined_subroutine')[1:]
        self.assertEqual(len(calls), 4)
        self.assertEqual([int(line) for line in re.findall(r'DW_AT_call_line\s+\((\d+)\)', info)], [4, 8, 5, 8])
        self.assertEqual([int(col) for col in re.findall(r'DW_AT_call_column\s+\((\d+)\)', info)], [23, 24, 24, 24])
        self.assertEqual([Path(path).name for path in re.findall(r'DW_AT_call_file\s+\("([^"]+)"\)', info)],
                         ['main.crk', 'mathlib.crk', 'main.crk', 'mathlib.crk'])
        self.assertEqual(info.count('DW_INL_inlined'), 2)
        self.assertIn('DW_OP_consts +12, DW_OP_stack_value', calls[3])
        locations, pcs = {}, []
        for number, (outer, inner) in enumerate(zip(calls[::2], calls[1::2])):
            bounds = [int(value, 16) for value in re.findall(r'DW_AT_(?:low|high)_pc\s+\((0x[0-9a-f]+)\)', outer + inner)]
            self.assertLessEqual(bounds[0], bounds[2])
            self.assertLessEqual(bounds[3], bounds[1])
            variable = inner.split('DW_TAG_variable')[1]
            self.assertIn('"incremented"', variable)
            span = re.search(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): DW_OP_WASM_location 0x0 (0x[0-9a-f]+)', variable)
            locations[str(number)] = tuple(int(value, 16) for value in span.groups())
            pcs.extend((locations[str(number)][0], locations[str(number)][1] - 3))
        self.assertEqual(locations['0'][2], locations['1'][2])
        result, stops, visible = self.debugger_values(locations, pcs, [4])
        self.assertEqual(result, [26])
        self.assertEqual(stops, pcs)
        self.assertEqual(visible, [{'0': 4}, {'0': 7}, {'1': 12}, {'1': 15}])

    @unittest.skipUnless(DUMP and shutil.which('node'), 'requires llvm-dwarfdump and Node')
    def test_inline_frame_reads_a_mutable_parameter_before_caller_memory_is_flushed(self):
        source = self.root / 'main.crk'
        source.write_text("""fn read(x: ref i32) -> i32 { return x }

fn bump(value: mut i32) -> i32 {
    mut interim = value
    interim = int.wrapping_add(interim, 3)
    value = read(ref interim)
    return int.wrapping_add(value, 4)
}
export extern "C" fn score(input: i32) -> i32 {
    mut n = input
    return bump(mut n)
}
""")
        offsets = {}
        locations = self.debugger_locations(source, 0, offsets)
        info = subprocess.run([DUMP, '--debug-info', self.original], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        inline, nested = info.split('DW_TAG_inlined_subroutine')[1:]
        self.assertIn('"read"', nested)
        self.assertIn('"bump"', inline)
        self.assertIn('"value"', inline)
        match = re.search(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): DW_OP_WASM_location 0x0 (0x[0-9a-f]+)', inline)
        locations['value'] = tuple(int(value, 16) for value in match.groups())
        low, high, slot = locations['value']
        code = dict(sections(self.original.read_bytes()))[10]
        # Pause after the inlined callee updates its cache and again
        # at the first caller instruction, after the callee flushes it.
        update = code.index(bytes([0x22, slot]), low, high) + 2
        result, stops, visible = self.debugger_values(locations, [low, update, high], [4], offsets)
        self.assertEqual(result, [11])
        self.assertEqual(stops, [low, update, high])
        self.assertEqual(visible, [{'n': 4, 'value': 4}, {'n': 4, 'value': 7, 'interim': 7}, {'n': 7}])

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_llvm_reads_immutable_let_locations_after_inlining_and_tee(self):
        subprocess.run([sys.executable, '-m', 'tools.checks.direct_wasm_dwarf', self.original, self.probe,
                        '--source', self.root / 'main.crk'], check=True, timeout=20)
        subprocess.run([DUMP, '--verify', self.probe], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.probe], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        self.assertIn('DW_ATE_signed', info)
        self.assertNotIn('DW_AT_artificial', info)
        self.assertEqual(info.count('DW_TAG_variable'), 3)
        # Each location starts immediately after its final local.tee. The
        # optimizer can move the next statement's line row before that tee.
        code, = [bytes(payload) for kind, payload in sections(self.binary) if kind == 10]
        for function, values in zip([f for f in info.split('DW_TAG_subprogram')[1:] if 'DW_AT_low_pc' in f], [[('n', 1), ('a', 2)], [('b', 1)]]):
            low = int(re.search(r'DW_AT_low_pc\s+\((0x[0-9a-f]+)\)', function)[1], 16)
            high = int(re.search(r'DW_AT_high_pc\s+\((0x[0-9a-f]+)\)', function)[1], 16)
            variables = function.split('DW_TAG_variable')[1:]
            self.assertEqual(len(variables), len(values))
            for variable, (name, index) in zip(variables, values):
                self.assertIn(f'"{name}"', variable)
                self.assertIn('"i32"', variable)
                match = re.search(r'\[(0x[0-9a-f]+), (0x[0-9a-f]+)\): DW_OP_WASM_location 0x0 (0x[0-9a-f]+)', variable)
                start = code.index(bytes([0x22, index]), low, high) + 2
                self.assertEqual(tuple(int(v, 16) for v in match.groups()), (start, high, index))

    def test_artificial_slots_opt_in_and_keep_machine_indices(self):
        module = Module()
        fn = module.declare_function(('i32',), None)
        # Reuse slot 1 and read zero-initialized slot 128. Other locals
        # are unused, including a named temporary. Parameter 0 stays hidden.
        code = bytes.fromhex('20 00 21 01 41 00 22 01 1a 20 80 01 1a')
        module.define_function(fn, ('i32',) * 128, code, [(0, 'main.crk', 2)])
        module.set_debug_data({fn: 'entry'}, {fn: {1: 'alias', 2: 'temporary'}})
        binary = module.encode()
        self.assertNotIn(b'wasm.local[', append_debug_line(binary))
        info = sections(append_debug_line(binary, wasm_locals=True))[-1][1]
        self.assertEqual(info.count(b'wasm.local['), 2)
        self.assertIn(b'wasm.local[1]\0', info)
        self.assertIn(b'wasm.local[128]\0', info)
        self.assertIn(b'\x05\xed\0\x80\x01\x9f', info)
        self.assertNotIn(b'alias', info)
        self.assertNotIn(b'temporary', info)

    def test_invalid_machine_slot_cannot_supply_a_location(self):
        module = Module()
        fn = module.declare_function((), None)
        module.define_function(fn, ('i64',), b'\x20\x01\x1a', [(0, 'main.crk', 2)])
        module.set_debug_data({fn: 'entry'})
        with self.assertRaisesRegex(ValueError, 'invalid Wasm local index'):
            append_debug_line(module.encode(), wasm_locals=True)

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_llvm_reads_artificial_local_types_and_locations(self):
        module = Module()
        fn = module.declare_function((), None)
        types = ('i32', 'i32', 'i64', 'f32', 'f64')
        code = b''.join(bytes([0x20, i, 0x1a]) for i in range(len(types)))
        module.define_function(fn, types, code, [(0, 'main.crk', 2)])
        module.set_debug_data({fn: 'entry'})
        self.probe.write_bytes(append_debug_line(module.encode(), wasm_locals=True))
        subprocess.run([DUMP, '--verify', self.probe], capture_output=True, check=True, timeout=20)
        info = subprocess.run([DUMP, '--debug-info', self.probe], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        self.assertEqual(info.count('DW_TAG_base_type'), 4)
        self.assertEqual(info.count('DW_ATE_unsigned'), 2)
        self.assertEqual(info.count('DW_ATE_float'), 2)
        variables = info.split('DW_TAG_variable')[1:]
        self.assertEqual(len(variables), len(types))
        for index, (ty, variable) in enumerate(zip(types, variables)):
            self.assertIn(f'"wasm.local[{index}]"', variable)
            self.assertRegex(variable, r'DW_AT_artificial\s+\(true\)')
            self.assertIn(f'"wasm.{ty}"', variable)
            self.assertIn(f'DW_OP_WASM_location 0x0 {hex(index)}, DW_OP_stack_value', variable)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_engine_results_are_unchanged(self):
        script = """
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
for (const path of process.argv.slice(1)) {
    const {instance} = await WebAssembly.instantiate(readFileSync(path));
    for (const x of [0, -4, 17, -2147483648, 2147483647]) {
        assert.equal(instance.exports.add(x), (2*x+3)|0);
        assert.equal(instance.exports.sub(x), (2*x-1)|0);
    }
}
"""
        slots = self.root / 'slots.wasm'
        slots.write_bytes(append_debug_line(self.binary, wasm_locals=True))
        self.assertIn(b'wasm.local[', slots.read_bytes())
        combined = self.root / 'combined.wasm'
        combined.write_bytes(append_debug_line(self.binary, wasm_locals=True, source=self.root / 'main.crk'))
        subprocess.run(['node', '--input-type=module', '-e', script, self.original, self.probe, slots, combined],
                       check=True, timeout=20)

    @unittest.skipUnless(DUMP, 'requires llvm-dwarfdump')
    def test_llvm_reads_the_original_statement_rows_and_function_ends(self):
        subprocess.run([DUMP, '--verify', self.probe], capture_output=True, check=True, timeout=20)
        dump = subprocess.run([DUMP, '--debug-line', self.probe], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        rows, ends = [], []
        for address, line, file, flags in re.findall(
                r'^0x([0-9a-f]+)\s+(\d+)\s+0\s+(\d+)(.*)$', dump, re.M):
            if 'end_sequence' in flags:
                ends.append(int(address, 16))
            else:
                rows.append((int(address, 16), int(file), int(line)))

        # Independently decode the module offsets and the lengths of its
        # bodies. A compiler helper without lines must have no sequence.
        module = Reader(self.binary, 8)
        while module.position < module.end:
            kind, length = module.byte(), module.leb()
            start = module.position
            payload = Reader(module.take(length))
            if kind == 10:
                base, reader = start, payload
            elif kind == 0 and payload.name() == 'crank.lines':
                lines = payload
        boundaries = {}
        for _ in range(reader.leb()):
            size = reader.leb()
            start = reader.position
            reader.take(size)
            boundaries[start] = reader.position
        files = [lines.name() for _ in range(lines.leb())]
        names = re.findall(r'^\s*name: "([^"]+)"', dump, re.M)
        self.assertEqual([Path(name).name for name in names], [Path(name).name for name in files])
        expected, expected_ends = [], set()
        offset = 0
        for _ in range(lines.leb()):
            offset += lines.leb()
            file, line = lines.leb(), lines.leb()
            if file:
                expected.append((offset - base, file, line))
                expected_ends.add(end)
            else:
                end = boundaries[offset - base]
        self.assertEqual(rows, expected)
        self.assertEqual(ends, sorted(expected_ends))
        self.assertEqual({Path(files[f - 1]).name for _, f, _ in rows}, {'main.crk', 'mathlib.crk'})
        self.assertGreaterEqual(len(ends), 2)

        info = subprocess.run([DUMP, '--debug-info', self.probe], capture_output=True,
                              text=True, check=True, timeout=20).stdout
        self.assertEqual(info.count('DW_TAG_compile_unit'), 1)
        self.assertIn('DW_AT_stmt_list', info)
        functions = [f for f in info.split('DW_TAG_subprogram')[1:] if 'DW_AT_low_pc' in f]
        self.assertEqual(len(functions), 2)
        ranges = {}
        for function in functions:
            name = re.search(r'DW_AT_name\s+\("([^"]+)"\)', function)[1]
            low = int(re.search(r'DW_AT_low_pc\s+\((0x[0-9a-f]+)\)', function)[1], 16)
            high = int(re.search(r'DW_AT_high_pc\s+\((0x[0-9a-f]+)\)', function)[1], 16)
            self.assertEqual(boundaries[low], high)
            ranges[name] = (low, high)
        self.assertEqual(set(ranges), {'add', 'sub'})
        for address, file, line in rows:
            if Path(files[file - 1]).name == 'main.crk':
                low, high = ranges['add' if line < 9 else 'sub']
                self.assertTrue(low <= address < high)

        symbolizer = shutil.which('llvm-symbolizer-22') or shutil.which('llvm-symbolizer')
        if symbolizer:
            # DWARF PCs are relative to the code payload. LLVM 23 started
            # using Wasm file offsets for llvm-symbolizer input addresses.
            version = subprocess.run([symbolizer, '--version'], capture_output=True,
                                     text=True, check=True, timeout=20).stdout
            major = re.search(r'LLVM version (\d+)', version)
            self.assertIsNotNone(major, version)
            origin = base if int(major[1]) >= 23 else 0
            for address, file, line in rows:
                output = subprocess.run([symbolizer, '--obj=' + str(self.probe), hex(origin + address)],
                                        capture_output=True, text=True, check=True, timeout=20).stdout
                function = next(name for name, (low, high) in ranges.items() if low <= address < high)
                self.assertEqual(output.splitlines()[0], function)
                self.assertIn(f'{Path(files[file - 1]).name}:{line}:', output)
