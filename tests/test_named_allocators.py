"""buffer, buffer_fill, buffer_reserve, clone and slab_reserve take their storage from a named allocator."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.backends.shared.resource_profile import prepare_freestanding
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, ALLOCATOR_POSITIONS, Fault, compile_source
from crank_lang.tooling import alloc_profile
from tools.checks.conformance import checked
import test_arena_domains as helpers
from test_fixed_region import backing, canaries, probe

SLAB = ', include mem.SlabError'
TYPES = '''type Row {id:i32, mark:u8}
'''
# Every form once, with the allocator written as P. The blocks take 32, 48, 48, 48 and 80 bytes of an arena.
FORMS = '''
    mut zeros=try buffer(i32,mut P,3) assert_equal(zeros[0]+zeros[1]+zeros[2],0) zeros[2]=40
    mut rows=try buffer_fill(mut P,4,Row{id:1,mark:7}) rows[1].id=9 assert_equal(rows[0].id,1) assert_equal(rows[3].mark,7 as u8)
    let copy=try clone(mut P,rows) rows[1].id=5 assert_equal(copy.len,4) assert_equal(copy[1].id,9) assert_equal(copy[3].id,1)
    mut nested=try buffer_reserve(Buffer(u8),mut P,1) assert_equal(nested.len,0) assert_equal(buffer_capacity(nested),1)
    mut slab=try slab_reserve(Row,mut P,8) let id=try slab_push(mut slab,Row{id:3,mark:0}) assert_equal(slab[id].id,3)
'''


class NamedAllocators(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    reject = helpers.ArenaDomainTests.reject
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def test_every_form_with_every_provider(self):
        shared = TYPES + 'fn forms(p:mut Allocator)->Error!i32 {' + FORMS.replace('P', 'p') + 'return zeros[2]}\n'
        self.compare(probe('mut heap=system_allocator()\n' + FORMS.replace('P', 'heap') + 'return zeros[2]', TYPES, SLAB), 40)
        self.compare(probe('mut heap=system_allocator() return try forms(mut heap)', shared, SLAB), 40)
        used = self.charged()
        for provider in ('mut raw=' + backing(1024) + ' mut a=try arena_from_slice(mut raw)', 'mut heap=system_allocator() mut a=try arena(mut heap,1024)'):
            with self.subTest(provider=provider[:20]):
                self.compare(probe(provider + FORMS.replace('P', 'a') + f'assert_equal(arena_remaining(mut a),{1024 - used}) return zeros[2]', TYPES, SLAB), 40)
                self.compare(probe(provider + f' let n=try forms(mut a) assert_equal(arena_remaining(mut a),{1024 - used}) return n', shared, SLAB), 40)

    @staticmethod
    def charged():
        """What FORMS takes: a 16-byte header for each block and its bytes rounded up to 16."""
        return sum(16 + (size + 15) // 16 * 16 for size in (3 * 4, 4 * 8, 4 * 8, 24, 8 * 8))

    def test_an_empty_block_grows_where_it_was_made(self):
        # The header of the empty block says which arena a later growth asks.
        for make in ('buffer(u8,mut P,0)', 'buffer_fill(mut P,0,1 as u8)', 'clone(mut P,[0]u8 {}[0..0])', 'buffer_reserve(u8,mut P,0)'):
            use = f'mut b=try {make} assert_equal(b.len,0) assert_equal(buffer_capacity(b),0) try buffer_grow(mut b,1) try buffer_push(mut b,43 as u8) return b[0] as i32'
            use = use.replace('clone(mut P,[0]u8 {}[0..0])', 'clone(mut P,none[0..0])').replace('mut b=', 'let none=[1]u8 {9} mut b=' if 'clone' in make else 'mut b=')
            extra = 'fn use(p:mut Allocator)->Error!i32 {' + use.replace('P', 'p') + '}\n'
            with self.subTest(make=make):
                self.compare(probe(f'mut raw={backing(128)} mut a=try arena_from_slice(mut raw) assert_equal(try use(mut a),43) '
                                   f'assert_equal(arena_remaining(mut a),80) {canaries(128, 48)} '
                                   'mut heap=system_allocator() return try use(mut heap)', extra), 43)

    POOL = '''import "base:pool"
import "base:fixed_buffers"
fn stored(allocator:mut Allocator)->pool.Error!i32 {
    mut rows=try pool.new(i32,mut allocator)
    let first=try pool.insert(mut rows,20) let second=try pool.insert(mut rows,22) let third=try pool.insert(mut rows,1)
    assert_equal(try pool.remove(mut rows,third),1) assert(!pool.contains(rows,third)) assert_equal(pool.len(rows),2)
    let sum=(try pool.get(rows,first))+(try pool.get(rows,second))
    mut slots=try fixed_buffers.filled(i32,mut allocator,4,sum)
    return fixed_buffers.get(mut slots,3) catch 0
}
'''

    def test_pools_and_fixed_buffers_live_in_the_given_allocator(self):
        # The base: modules hold no storage of their own, so a program with one fixed region may use them.
        region = 'mut raw=' + backing(1024) + ' mut a=try arena_from_slice(mut raw) let n=try stored(mut a) assert(arena_remaining(mut a)<800) '
        errors = ', include pool.Error'
        self.compare(probe(region + 'mut heap=system_allocator() assert_equal(try stored(mut heap),n) return n', self.POOL, errors), 42)
        source = self.POOL + '''import "base:mem"
error Error { include mem.ArenaError, include pool.Error }
fn work()->Error!i32 { ''' + region + 'return n }\nexport extern "C" fn probe()->i32 { return work() catch -1 }\n'
        for engine in (build, build_direct):
            with self.subTest(engine=engine.__module__), tempfile.TemporaryDirectory() as directory:
                options = {'target': 'wasm', 'optimize': True} if engine is build else {}
                engine(self.compile(source), directory, profile='freestanding', wasm_memory_pages=4, **options)
                evidence = json.loads((Path(directory) / 'module.profile.json').read_text())
                self.assertEqual((evidence['profile'], evidence['wasm']['imports']), ('freestanding', 0))
                self.assertEqual(self.execute(Path(directory), [('probe', [])]), [{'value': '42'}])

    def test_a_full_region_refuses_a_pool_entry(self):
        self.compare(probe('mut raw=' + backing(256) + ''' mut a=try arena_from_slice(mut raw) mut rows=try pool.new(i64,mut a)
            let first=try pool.insert(mut rows,5) mut held=1 as i64
            while held<100 { let next=pool.insert(mut rows,held) catch { break } held+=1 }
            assert(held<100) assert_equal(pool.len(rows) as i64,held) return (try pool.get(rows,first)) as i32''',
            'import "base:pool"\n', ', include pool.Error'), 5)

    def test_a_full_arena_refuses_and_keeps_what_it_holds(self):
        for make in ('buffer(u8,mut a,4096)', 'buffer_fill(mut a,4096,1 as u8)', 'buffer_reserve(u8,mut a,4096)', 'clone(mut a,large)', 'slab_reserve(u8,mut a,4096)'):
            with self.subTest(make=make):
                self.compare(probe(f'''mut heap=system_allocator() let large=try buffer_fill(mut heap,4096,1 as u8)
                    mut raw={backing(64)} mut a=try arena_from_slice(mut raw) let kept=try buffer_fill(mut a,1,6 as u8)
                    let before=live_allocations()
                    let failed={make} catch return (kept[0] as i32)+(live_allocations()-before+large.len-4096) as i32
                    return 0'''), 6)

    def test_the_system_heap_costs_nothing_to_name(self):
        # A provider known at compile time is called directly, and the arena runtime stays out.
        source, _ = CBackend(self.compile(probe('mut heap=system_allocator()\n' + FORMS.replace('P', 'heap') + 'return zeros[2]', TYPES, SLAB))).generate()
        self.assertNotIn('uni_allocate_from', source)
        self.assertNotIn('uni_arena_allocate', source)
        self.assertNotIn('heap', re.search(r'\n[^\n]* u_function_work_\w+\(.*?\n}', source, re.S)[0])

    def test_freestanding_takes_a_fixed_region_and_no_heap(self):
        region = f'mut raw={backing(1024)} mut a=try arena_from_slice(mut raw)'
        with tempfile.TemporaryDirectory() as directory:
            build(self.compile(probe(region + FORMS.replace('P', 'a') + 'return zeros[2]', TYPES, SLAB)), directory,
                  target='wasm', optimize=True, profile='freestanding', wasm_memory_pages=4)
        for call in ('buffer(u8,mut heap,1)', 'buffer_fill(mut heap,1,1 as u8)', 'buffer_reserve(u8,mut heap,1)', 'clone(mut heap,raw)', 'slab_reserve(u8,mut heap,1)'):
            program = ('import "base:mem"\nfn work(raw:[]u8)->mem.Error!i32 { mut heap=system_allocator() let b=try ' + call + ' return 1 }\n'
                       'export extern "C" fn probe()->i32 { let raw=[1]u8 {1} return work(raw) catch 0 }\n')
            with self.subTest(call=call), tempfile.TemporaryDirectory() as directory, self.assertRaises(Fault) as caught:
                build(self.compile(program), directory, target='wasm', optimize=True, profile='freestanding', wasm_memory_pages=4)
            self.assertIn('is unavailable in reachable function work', caught.exception.diagnostic.message)

    def test_reports_use_the_names_of_the_source(self):
        calls = {'buffer', 'buffer_fill', 'buffer_reserve', 'clone', 'slab_reserve'}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'main.crk'
            path.write_text(probe('mut heap=system_allocator() mut a=try arena(mut heap,1024)' + FORMS.replace('P', 'a') + 'return zeros[2]', TYPES, SLAB) + 'fn main() { print(probe()) }\n')
            report, _ = alloc_profile.profile_interpreter(path)
            self.assertEqual({row['callee'] for row in report['sites']}, calls | {'arena'})
            with self.assertRaises(Fault) as caught:
                prepare_freestanding(checked(path))
            self.assertNotIn('allocator_', caught.exception.diagnostic.message)

    def test_an_arena_block_cannot_leave_its_arena(self):
        for make in ('buffer(u8,mut a,1)', 'buffer_fill(mut a,1,1 as u8)', 'buffer_reserve(u8,mut a,1)', 'clone(mut a,[1]u8 {1}[0..1])'):
            with self.subTest(make=make):
                make = make.replace('[1]u8 {1}[0..1]', 'bytes')
                self.reject('import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\n'
                            f'fn leak(bytes:[]u8)->Error!Buffer(u8) {{ mut heap = system_allocator() mut a=try arena(mut heap, 64) return try {make} }}\nfn main() {{}}')

    def test_a_call_names_its_allocator(self):
        def first(body):
            program = 'import "base:mem"\ntype Item { n: i32 }\nfn f(bytes: []u8, shared: mut Allocator) -> mem.Error!void {\n' + body + '\n}\nfn main() {}\n'
            return compile_source(program)[-1][0]
        heap = 'mut heap = system_allocator() '
        for body, code, message, help_ in (
                ('let b = try buffer(u8, 2)', 'E108', 'buffer names no allocator', 'buffer(T, mut allocator, length)'),
                ('let b = try buffer_fill(2, 1)', 'E108', 'buffer_fill names no allocator', 'buffer_fill(mut allocator, length, value)'),
                ('let b = try buffer_reserve(Item, 2)', 'E108', 'buffer_reserve names no allocator', 'buffer_reserve(T, mut allocator, capacity)'),
                ('let b = try buffer_reserve(Buffer(u8), 2)', 'E108', 'buffer_reserve names no allocator', 'mut heap = system_allocator()'),
                ('let b = try clone(bytes)', 'E108', 'clone names no allocator', 'clone(mut allocator, value)'),
                ('let b = try slab_reserve(Item, 2)', 'E108', 'slab_reserve names no allocator', 'slab_reserve(T, mut allocator, capacity)'),
                (heap + 'let b = try buffer(u8, mut heap)', 'E108', 'buffer expects 3 arguments', 'buffer(T, mut allocator, length)'),
                (heap + 'let b = try buffer(mut heap, u8, 2)', 'E108', 'buffer expects a numeric type', ''),
                (heap + 'let b = try buffer(u8, heap, 2)', 'E172', 'Allocation authority must be an explicit mutable direct name', 'mut heap = system_allocator()'),
                ('let b = try buffer(u8, mut system_allocator(), 2)', 'E172', 'Allocation authority must be an explicit mutable direct name', 'mut heap = system_allocator()'),
                ('let heap = system_allocator() let b = try buffer(u8, mut heap, 2)', 'E110', "Cannot mutate immutable binding 'heap'", ''),
                ('mut n = 1 let b = try buffer(u8, mut n, 2)', 'E172', 'Expected SystemAllocator, Arena or borrowed Allocator', ''),
                (heap + 'let b = try allocator_reserve(mut heap, u8, 2)', 'E204', 'allocator_reserve is not a function', 'buffer_reserve(T, mut allocator, capacity)')):
            with self.subTest(body=body):
                found = first(body)
                self.assertEqual(found.code, code, found.message)
                self.assertIn(message, found.message)
                self.assertIn(help_, found.hint or '')
        self.assertEqual(ALLOCATOR_FORMS.keys(), ALLOCATOR_POSITIONS.keys())

    def test_an_element_type_may_be_applied(self):
        self.compare(probe('''mut heap=system_allocator() mut rows=try buffer_reserve(Buffer(Buffer(u8)),mut heap,1)
            mut inner=try buffer_reserve(Buffer(u8),mut heap,1) try buffer_push(mut inner,try buffer_fill(mut heap,2,21 as u8)) try buffer_push(mut rows,move inner)
            mut a=try arena(mut heap,64) let kept=try buffer_reserve(Buffer(u8),mut a,1)
            return (rows[0][0][0]+rows[0][0][1]) as i32+(buffer_capacity(kept) as i32)'''), 43)
        with self.assertRaises(Fault) as caught:
            self.compile('import "base:mem"\nfn f() -> mem.Error!void { mut heap = system_allocator() let b = try buffer_reserve(Missing(u8), mut heap, 1) }\nfn main() {}')
        self.assertNotEqual(caught.exception.diagnostic.code, 'E108')


if __name__ == '__main__':
    unittest.main()
