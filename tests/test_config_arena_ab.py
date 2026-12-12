"""Paired config-arena A/B harness: schedule, shared hosts and guest trace checks."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tools.bench import benchmark_config_arena_ab as ab


class ScheduleTests(unittest.TestCase):
    def test_every_cell_pairs_both_variants_back_to_back_and_alternates(self):
        jobs = list(ab.jobs(4, ['large', 'medium']))
        self.assertEqual(jobs, list(ab.jobs(4, ['large', 'medium'])))
        self.assertEqual(len(jobs), 4 * 3 * 2 * 2)
        first = {}
        for index in range(0, len(jobs), 2):
            a, b = jobs[index], jobs[index + 1]
            self.assertEqual(a[:4], b[:4])
            self.assertEqual({a[4], b[4]}, set(ab.VARIANTS))
            round_id, *cell = a[:4]
            first.setdefault(tuple(cell), {})[round_id] = a[4]
        for cell, starters in first.items():
            with self.subTest(cell=cell):
                self.assertEqual(starters[0], starters[2])
                self.assertNotEqual(starters[0], starters[1])
                self.assertEqual(starters[1], starters[3])

    def test_trees_must_share_workload_and_host_adapters(self):
        same = {name: 'x' for name in ab.SHARED}
        snapshots = {'baseline': {'sources': {**same, 'core/map.crk': 'a'}},
                     'candidate': {'sources': {**same, 'core/map.crk': 'b', 'new.py': 'c'}}}
        self.assertEqual(ab.changed_sources(snapshots), ['core/map.crk', 'new.py'])
        snapshots['candidate']['sources']['runtime/js/wasm-runtime.mjs'] = 'y'
        with self.assertRaises(AssertionError):
            ab.changed_sources(snapshots)

    def test_host_adapter_may_only_change_env_imports(self):
        base = 'head\n  const imports = {env: {\n    read() {},\n  }};\ntail\n'
        added = base.replace('    read() {},\n', '    read() {},\n    file_open() {},\n')
        self.assertTrue(ab.imports_only_changed(base, added))
        self.assertTrue(ab.imports_only_changed(base, base.replace('    read() {},\n', '')))
        self.assertTrue(ab.imports_only_changed(base, base.replace('read() {}', 'read(a) { return a; }')))
        self.assertFalse(ab.imports_only_changed(base, base.replace('tail', 'tail2')))
        self.assertFalse(ab.imports_only_changed(base, base.replace('  }};', '  }, x};')))
        self.assertFalse(ab.imports_only_changed(base, base + 'extra\n'))
        with tempfile.TemporaryDirectory() as folder:
            trees = {v: Path(folder) / v for v in ab.VARIANTS}
            for variant, text in zip(ab.VARIANTS, (base, added)):
                (trees[variant] / 'runtime/js').mkdir(parents=True)
                (trees[variant] / 'runtime/js/wasm-runtime.mjs').write_text(text)
            same = {name: 'x' for name in ab.SHARED}
            snapshots = {'baseline': {'sources': dict(same)},
                         'candidate': {'sources': {**same, 'runtime/js/wasm-runtime.mjs': 'y'}}}
            self.assertEqual(ab.changed_sources(snapshots, trees), ['runtime/js/wasm-runtime.mjs'])
            (trees['candidate'] / 'runtime/js/wasm-runtime.mjs').write_text(base + 'extra\n')
            with self.assertRaises(AssertionError):
                ab.changed_sources(snapshots, trees)

    def test_host_adapter_may_change_a_helper_only_unimported_entries_reach(self):
        base = ('function format(v) {\n  return String(v);\n}\n'
                'function synchronous(r) {\n  return r;\n}\n\n'
                'export async function instantiate(write) {\n  let memory;\n  const imports = {env: {\n'
                '    write(p) { synchronous(write(p)); },\n    number(v) { synchronous(write(format(v))); },\n'
                '  }};\n  return imports;\n}\n')
        helper = ('// Shortest round trip.\nconst MASK = (1n << 64n) - 1n;\nconst low = v => v & MASK;\n'
                  'let tables = null;\nfunction digits(v) {\n  return String(low(v));\n}\n')
        candidate = helper + base.replace('return String(v);', 'return digits(v);')
        self.assertEqual(ab.helper_reach(base, candidate), {'env.number'})
        shorthand = candidate.replace('    number(v) { synchronous(write(format(v))); },\n', '    format,\n')
        self.assertEqual(ab.helper_reach(base, shorthand), {'env.number', 'env.format'})
        for changed in (candidate.replace('let memory;', 'let memory = format;'),
                        candidate.replace('let tables = null;', 'let tables = build();'),
                        candidate.replace('let tables = null;', 'let tables = new Map();'),
                        candidate.replace('  return imports;', '  return imports.env;'),
                        candidate + 'extra\n', base):
            with self.subTest(changed=changed):
                self.assertIsNone(ab.helper_reach(base, changed))
        self.assertIsNone(ab.helper_reach(base, candidate, ["import {format} from './wasm-runtime.mjs';"]))
        self.assertEqual(ab.helper_reach(base, candidate.replace('return r;', 'return digits(r);')),
                         {'env.number', 'env.write'})
        with tempfile.TemporaryDirectory() as folder:
            trees = {v: Path(folder) / v for v in ab.VARIANTS}
            for variant, text in zip(ab.VARIANTS, (base, candidate)):
                (trees[variant] / 'runtime/js').mkdir(parents=True)
                (trees[variant] / 'runtime/js/wasm-runtime.mjs').write_text(text)
            same = {name: 'x' for name in ab.SHARED}
            snapshots = {'baseline': {'sources': dict(same)},
                         'candidate': {'sources': {**same, 'runtime/js/wasm-runtime.mjs': 'y'}}}
            with self.assertRaises(AssertionError):
                ab.changed_sources(snapshots, trees)
            unreached = set()
            self.assertEqual(ab.changed_sources(snapshots, trees, unreached), ['runtime/js/wasm-runtime.mjs'])
            self.assertEqual(unreached, {'env.number'})

    @unittest.skipUnless(shutil.which('node'), 'needs node')
    def test_wasm_imports_lists_the_module_import_section(self):
        module = (b'\0asm\1\0\0\0' + bytes([1, 4, 1, 0x60, 0, 0, 2, 14, 1, 3]) + b'env'
                  + bytes([6]) + b'number' + bytes([0, 0]))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'module.wasm'
            path.write_bytes(module)
            self.assertEqual(ab.wasm_imports({'node': shutil.which('node')}, path), {'env.number'})

    def test_workload_may_only_change_its_io_binding(self):
        base = ('import "core:owned_list"\n'
                '\n'
                'fn work() -> i32 {\n'
                '    return 1\n'
                '}\n'
                '\n'
                'fn main() -> !i32 {\n'
                '    with IO = IO {} {\n'
                '        return work()\n'
                '    }\n'
                '}\n')
        host = (base.replace('{owned_list.List}\n', '{List}\nimport core.host.{Host, stdio}\n')
                .replace('fn main()', 'fn main(host: Host)').replace('IO {} {', 'stdio(host) {'))
        self.assertTrue(ab.entry_only_changed(base, host))
        self.assertTrue(ab.entry_only_changed(base, host.replace('stdio(host)', 'core.host.stdio(host)')))
        for changed in (host.replace('return 1', 'return 2'), host.replace('return work()', 'return 1'),
                        host.replace('stdio(host) {', 'stdio(warm(host)) {'),
                        host.replace('fn work()', 'fn main()'), host + 'fn extra() {}\n'):
            with self.subTest(changed=changed):
                self.assertFalse(ab.entry_only_changed(base, changed))
        with tempfile.TemporaryDirectory() as folder:
            trees = {v: Path(folder) / v for v in ab.VARIANTS}
            for variant, text in zip(ab.VARIANTS, (base, host)):
                (trees[variant] / 'examples').mkdir(parents=True)
                (trees[variant] / ab.WORKLOAD).write_text(text)
            same = {name: 'x' for name in ab.SHARED}
            snapshots = {'baseline': {'sources': dict(same)},
                         'candidate': {'sources': {**same, ab.WORKLOAD: 'y'}}}
            self.assertEqual(ab.changed_sources(snapshots, trees), [ab.WORKLOAD])
            (trees['candidate'] / ab.WORKLOAD).write_text(host.replace('return 1', 'return 2'))
            with self.assertRaises(AssertionError):
                ab.changed_sources(snapshots, trees)

    def test_workload_may_qualify_selectively_imported_names(self):
        base = ('import "core:config_arena"\n'
                'import "core:owned_list"\n'
                '\n'
                'fn run(xs: owned_list.List(u8)) -> u8 {\n'
                '    match config_arena.parse(xs) {\n'
                '        config_arena.ParseResult.Parsed(v) { return v }\n'
                '    }\n'
                '}\n')
        qualified = (base.replace('import "core:config_arena"', 'import "core:config_arena"')
                     .replace('import "core:owned_list"', 'import "core:owned_list"')
                     .replace('owned_list.List(u8)', 'owned_list.List(u8)').replace('match parse', 'match config_arena.parse')
                     .replace('config_arena.ParseResult.Parsed', 'config_arena.ParseResult.Parsed'))
        self.assertTrue(ab.entry_only_changed(base, qualified))
        for changed in (qualified.replace('config_arena.parse(xs)', 'config_arena.parse(ys)'),
                        qualified.replace('config_arena.parse', 'owned_list.parse'),
                        qualified.replace('config_arena.parse(xs)', 'config_arena.other(xs)'),
                        qualified.replace('return v', 'return 0')):
            with self.subTest(changed=changed):
                self.assertFalse(ab.entry_only_changed(base, changed))

    def test_workload_calls_keep_only_the_workload_module(self):
        counts = {'raw': {'calls': {'examples.config-arena-report.main': 1,
                                    'examples.config-arena-report.emit': 1, 'core.host.stdio': 1}}}
        self.assertEqual(ab.workload_calls(counts), {'examples.config-arena-report.main': 1,
                                                     'examples.config-arena-report.emit': 1})


class GuestTraceTests(unittest.TestCase):
    record = {'status': 0, 'stdout_base64': 'b2sK', 'consumed_bytes': 1, 'compile_ms': 1.5,
              'instantiate_ms': 0.25, 'guest_ms': 2.5e-1}

    def test_record_is_found_inside_trace_output_and_checked(self):
        trace = ('[function 3: in function 3, considering call #0, case #0, to function 7 (count=9, size=4, '
                 'score=1)... budget=min(4, 9), size 9->13 decided to inline! queueing 0 callee(s)]\n'
                 '[function 3: inlining direct call #0 to function 7]\n'
                 '[function 4: considering call #1, ... not enough inlining budget]\n'
                 + json.dumps(self.record, separators=(',', ':')) + '[function 5: emitted 9 nodes]\n')
        metrics = ab.check_guest(trace, b'x', (0, b'ok\n'), 'test')
        self.assertEqual(metrics['guest_ms'], 0.25)
        counts = {key: trace.count(needle) for key, needle in ab.INLINING.items()}
        self.assertEqual((counts['decided_to_inline'], counts['not_enough_budget'],
                          counts['direct_call_inlined']), (1, 1, 1))
        for wire, expected in ((b'xy', (0, b'ok\n')), (b'x', (1, b'ok\n')), (b'x', (0, b'no\n'))):
            with self.subTest(wire=wire, expected=expected), self.assertRaises(AssertionError):
                ab.check_guest(trace, wire, expected, 'test')
        with self.assertRaises(AssertionError):
            ab.check_guest(trace + trace, b'x', (0, b'ok\n'), 'test')


if __name__ == '__main__':
    unittest.main()
