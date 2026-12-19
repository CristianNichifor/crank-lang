"""allocator_of(mut owner): the allocator that holds an owner's storage, for the calls that follow."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault
from crank_lang.semantics.function_effects import compute_function_effects
import test_arena_domains as helpers
from test_fixed_region import backing, probe

ROOT = Path(__file__).resolve().parents[1]
ERRORS = 'import "base:mem"\nerror Error { include mem.ArenaError, include mem.PopError }\n'
# Every kind of allocator an owner can come from, bound as a.
PROVIDERS = (
    ('system', 'mut a=system_allocator()'),
    ('arena', 'mut heap=system_allocator() mut a=try arena(mut heap,1024)'),
    ('region', 'mut raw=' + backing(1024) + ' mut a=try arena_from_slice(mut raw)'),
)
ARENAS = PROVIDERS[1:]
REGION = PROVIDERS[2][1]
ROWS = '''type Table {rows:Buffer(i32), names:Buffer(Buffer(u8)), text:ByteBuilder}
fn table(p:mut Allocator)->mem.Error!Table {
    mut names=try buffer.reserve(Buffer(u8),mut p,1) let one=try buffer(u8,mut p,0)
    buffer.push(mut names,move one) catch { fail(mem.Error.OutOfMemory) }
    return Table{rows:try buffer.fill(mut p,2,20), names:move names, text:try byte_builder.with_capacity(mut p,4)}
}
'''


class AllocatorOf(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def refuse(self, source, code, message):
        with self.assertRaises(Fault) as caught:
            self.compile(source)
        found = caught.exception.diagnostic
        self.assertEqual(found.code, code, found.message)
        self.assertIn(message, found.message)
        return found

    def test_new_storage_lands_beside_the_owner(self):
        # arena_remaining tells where each block went; a heap block would leave it as it was.
        forms = '''mut space=allocator_of(mut first)
            let more=try buffer(u8,mut space,16) let filled=try buffer.fill(mut space,16,1 as u8) let copy=try clone(mut space,filled)
            let room=try buffer.reserve(Buffer(u8),mut space,1) let slab=try slab_reserve(i32,mut space,4)
            assert_equal(more.len+filled.len+copy.len+buffer.capacity(room)+slab.len,49) '''
        for kind, make in PROVIDERS:
            body = make + ' mut first=try buffer(u8,mut a,16) ' + forms
            body += 'return 42' if kind == 'system' else 'assert_equal(arena_remaining(mut a),816) return 42'
            with self.subTest(provider=kind): self.compare(probe(body), 42)

    def test_every_owner_names_its_allocator(self):
        owners = ('t.rows', 't.names', 't.text', 't.names[0]', 'ids', 'alias')
        uses = ''.join(f'if true {{ mut space=allocator_of(mut {owner}) let b=try buffer(u8,mut space,16) total+=b.len }} ' for owner in owners)
        uses = uses.replace('{ mut space=allocator_of(mut alias)', '{ let alias=mut t.rows mut space=allocator_of(mut alias)')
        for kind, make in PROVIDERS:
            body = make + ' mut t=try table(mut a) mut ids=try slab_reserve(i32,mut a,1) mut total:usize=0 '
            body += uses if kind == 'system' else 'let before=arena_remaining(mut a) ' + uses + 'assert_equal(before-arena_remaining(mut a),192) '
            with self.subTest(provider=kind):
                self.compare(probe(body + 'assert_equal(total,96) return t.rows[1]+22', ROWS), 42)

    def test_an_empty_block_still_names_its_arena(self):
        for make in ('buffer(u8,mut a,0)', 'buffer.reserve(u8,mut a,0)', 'byte_builder.with_capacity(mut a,0)'):
            with self.subTest(make=make):
                self.compare(probe(REGION + f' mut none=try {make} mut space=allocator_of(mut none) '
                                   'let b=try buffer(u8,mut space,32) assert_equal(arena_remaining(mut a),960) return b.len as i32'), 32)

    def test_a_full_arena_refuses_and_the_heap_is_not_asked(self):
        for make in ('mut heap=system_allocator() mut a=try arena(mut heap,64)', 'mut raw=' + backing(64) + ' mut a=try arena_from_slice(mut raw)'):
            with self.subTest(make=make[:20]):
                self.compare(probe(make + ''' mut first=try buffer(u8,mut a,16) let before=live_allocations()
                    mut space=allocator_of(mut first) let b=buffer(u8,mut space,64) catch return 7+(live_allocations()-before+first.len-16) as i32
                    return b.len as i32'''), 7)

    GROW = '''type Set(comptime T:Type) {items:Buffer(T)}
fn grown(comptime T:Type, set:mut Set(T), extra:usize)->mem.Error!Buffer(T) {
    mut space=allocator_of(mut set.items)
    return buffer.reserve(T,mut space,buffer.capacity(set.items)+extra)
}
fn rebuild(comptime T:Type, set:mut Set(T), extra:usize)->mem.Error!void {
    mut next=try grown(T,mut set,extra)
    for item in set.items { buffer.push(mut next,item) catch { fail(mem.Error.OutOfMemory) } }
    set.items=move next
}
'''

    def test_generic_code_grows_where_the_owner_is(self):
        for kind, make in PROVIDERS:
            body = make + ''' mut set=Set(i32){items:try buffer.fill(mut a,2,21)} try rebuild(i32,mut set,6)
                assert_equal(buffer.capacity(set.items),8) '''
            body += '' if kind == 'system' else 'assert_equal(arena_remaining(mut a),944) '
            with self.subTest(provider=kind): self.compare(probe(body + 'return set.items[0]+set.items[1]', self.GROW), 42)

    def test_the_owner_may_change_after_the_last_use(self):
        for kind, make in PROVIDERS:
            with self.subTest(provider=kind):
                self.compare(probe(make + ''' mut first=try buffer.fill(mut a,1,2 as u8) mut sum=0 mut turn:usize=0
                    while turn<3 { mut space=allocator_of(mut first) let b=try buffer.fill(mut space,1,first[0]) try buffer.grow(mut first,2+turn) sum+=b[0] as i32 turn+=1 }
                    let last=move first return sum+(last[0] as i32)'''), 8)

    def test_an_error_exit_releases_what_was_allocated(self):
        work = '''fn add(rows:mut Buffer(Buffer(u8)), stop:bool)->mem.Error!void {
    mut space=allocator_of(mut rows) let first=try buffer.fill(mut space,3,9 as u8)
    if stop { let huge=try buffer(u8,mut space,100000000) assert_equal(huge.len,0) }
    buffer.push(mut rows,move first) catch { fail(mem.Error.OutOfMemory) }
}
'''
        for kind, make in PROVIDERS:
            with self.subTest(provider=kind):
                self.compare(probe(make + ''' mut rows=try buffer.reserve(Buffer(u8),mut a,2) try add(mut rows,false)
                    mut failed=0 add(mut rows,true) catch { failed=1 } return (rows.len as i32)*10+failed+(rows[0][2] as i32)''', work), 20)

    def program(self, body, extra=''):
        return ERRORS + 'type Table {rows:Buffer(u8), count:i32}\n' + extra + 'fn work()->Error!void {\n' + body + '\n}\nfn main() {}\n'

    def test_the_owner_stays_in_place_while_its_allocator_lives(self):
        for kind, make in PROVIDERS:
            for change in ('try buffer.push(mut t.rows,1)', 'try buffer.grow(mut t.rows,9)', 'let gone=move t', 't.rows=try buffer(u8,mut a,1)', 't.count=1',
                           'let again=mut t.rows again[0]=1', 'for mut x in t.rows {x=1}', 'mut other=allocator_of(mut t.rows) let c=try buffer(u8,mut other,1)'):
                with self.subTest(provider=kind, change=change):
                    self.refuse(self.program(make + f''' mut t=Table{{rows:try buffer(u8,mut a,4),count:0}} mut space=allocator_of(mut t.rows)
                        {change} let b=try buffer(u8,mut space,1)'''), 'E172', 'Cannot change or move t while space, the allocator of its storage, is live')

    # The operands of a call or an assignment are complete before it changes anything.
    ROW = '''import "base:mem"
error Error { include mem.ArenaError }
type Held {rows:Buffer(Buffer(u8))}
fn made(rows:mut Buffer(Buffer(u8)), row:Buffer(u8), n:usize)->Error!Buffer(Buffer(u8)) {
    mut space=allocator_of(mut rows) mut next=try buffer.reserve(Buffer(u8),mut space,n) buffer.push(mut next,move row) catch { fail(Error.OutOfMemory) } return move next
}
fn size(p:mut Allocator)->Error!usize { let b=try buffer(u8,mut p,3) return b.len }
fn both(rows:mut Buffer(Buffer(u8)), p:mut Allocator)->Error!void { let old=buffer.replace(mut rows,0,try buffer(u8,mut p,1)) }
fn pushed(rows:mut Buffer(Buffer(u8)), row:Buffer(u8))->Error!usize { try buffer.push(mut rows,move row) return rows.len }
fn copied(p:mut Allocator, s:[]u8)->Error!Buffer(u8) { return try clone(mut p,s) }
fn sum(a:usize, b:usize)->usize { return a+b }
'''

    def test_the_last_use_may_be_inside_the_change(self):
        for kind, make in PROVIDERS:
            for change, result in (
                    ('try buffer.push(mut rows,try copied(mut space,"abc"))', 23), ('let old=buffer.replace(mut rows,0,try copied(mut space,"abcd"))', 14),
                    ('mut h=Held{rows:move rows} mut own=allocator_of(mut h.rows) h.rows=try made(mut rows2,try buffer(u8,mut own,6),2) return (h.rows.len*10+h.rows[0].len) as i32', 16),
                    ('let old=buffer.replace(mut rows,try size(mut space)-3,try copied(mut space,"abcd"))', 14),
                    ('mut i:usize=0 while i<3 { mut near=allocator_of(mut rows) try buffer.push(mut rows,try copied(mut near,"abc")) i+=1 } let c=1', 43)):
                held = '' if 'near' in change else 'mut space=allocator_of(mut rows) '
                body = (make + ' mut rows=try buffer.reserve(Buffer(u8),mut a,4) try buffer.push(mut rows,try buffer(u8,mut a,1)) mut rows2=try buffer.reserve(Buffer(u8),mut a,1) '
                        + held + change + ('' if 'return' in change else ' return (rows.len*10+rows[rows.len-1].len) as i32'))
                with self.subTest(provider=kind, change=change): self.compare(self.ROW + 'fn work()->Error!i32 { ' + body + ' }\nexport extern "C" fn probe()->i32 { return work() catch -1 }\n', result)

    def test_a_use_beside_or_after_the_change_holds_the_owner(self):
        for kind, make in PROVIDERS:
            for change in (
                    'try buffer.push(mut rows,try copied(mut space,"abc")) let c=try buffer(u8,mut space,1)',
                    'for i in 0..2 { try buffer.push(mut rows,try copied(mut space,"abc")) }',
                    'try both(mut rows,mut space)',
                    'let n=sum(try pushed(mut rows,try copied(mut space,"abc")),try size(mut space))',
                    'let n=sum(try size(mut space),try pushed(mut rows,try buffer(u8,mut heap2,1)))',
                    'let n=try size(mut space)+try pushed(mut rows,try buffer(u8,mut heap2,1))',
                    'for i in 0..2 { defer cleanup(mut rows) if i==1 { break } } let c=try buffer(u8,mut space,1)',
                    'if try size(mut space)==3 { try buffer.push(mut rows,try copied(mut space,"abc")) let c=try buffer(u8,mut space,1) }'):
                with self.subTest(provider=kind, change=change):
                    self.refuse(self.ROW + 'fn cleanup(rows:mut Buffer(Buffer(u8))) { let row=buffer.pop(mut rows) catch { return } }\nfn work()->Error!void { mut heap2=system_allocator() ' + make.replace('let ', '')
                                + ' mut rows=try buffer.reserve(Buffer(u8),mut a,1) mut space=allocator_of(mut rows) ' + change + ' }\nfn main() {}\n', 'E172', 'Cannot change or move rows while space')

    def test_the_example_of_the_specification(self):
        example = next(part for part in (ROOT / 'SPEC.md').read_text().split('```') if 'fn add_name' in part)
        for kind, make in PROVIDERS:
            with self.subTest(provider=kind):
                self.compare(ERRORS + example + 'fn work()->Error!i32 { ' + make + ' mut names=try buffer.reserve(Buffer(u8),mut a,2) try add_name(mut names,"abc") '
                             'try add_name(mut names,"de") return (names.len*10+names[1].len) as i32 }\nexport extern "C" fn probe()->i32 { return work() catch -1 }\n', 22)

    def test_a_place_from_a_call_is_reported_where_it_is_bound(self):
        head = '''import "base:mem"
error Error { include mem.ArenaError }
type Table { rows:Buffer(u8) }
type Set { items:Buffer(Table) }
fn rows_of(set:mut Set, i:usize)->mut Buffer(u8) { return mut set.items[i].rows }
fn work(set:mut Set)->Error!void {
'''
        with self.assertRaises(Fault) as caught:
            self.compile(head + 'mut space=allocator_of(mut set.items[0].rows)\nlet rows=mut rows_of(mut set,0)\nlet c=try buffer(u8,mut space,1)\n}\nfn main() {}\n')
        self.assertEqual((caught.exception.diagnostic.code, caught.exception.diagnostic.token.line), ('E172', 8))
        with self.assertRaises(Fault) as caught:
            self.compile(head + 'mut space=allocator_of(mut rows_of(mut set,0))\n}\nfn main() {}\n')
        self.assertEqual((caught.exception.diagnostic.code, caught.exception.diagnostic.token.line), ('E122', 7))
        self.assertIn('let rows = mut rows_of(mut table, 0)', str(vars(caught.exception.diagnostic)))
        self.compile(head + 'let rows=mut rows_of(mut set,0)\nmut space=allocator_of(mut rows)\nlet c=try buffer(u8,mut space,1)\n}\nfn main() {}\n')

    def test_the_owner_must_be_lent_with_mut(self):
        for body, code, message in (
                ('mut space=allocator_of(b)', 'E111', 'explicit mut owner'),
                ('mut space=allocator_of(mut fixed)', 'E110', 'immutable'),
                ('mut space=allocator_of(mut shared)', 'E122', ''),
                ('mut space=allocator_of(mut shared.rows)', 'E122', ''),
                ('mut space=allocator_of(mut view)', 'E122', 'Buffer, a ByteBuilder or a Slab'),
                ('mut space=allocator_of(mut t)', 'E122', 'Buffer, a ByteBuilder or a Slab'),
                ('mut space=allocator_of(mut heap)', 'E122', 'Buffer, a ByteBuilder or a Slab'),
                ('mut space=allocator_of(mut buffer(u8,mut heap,1))', 'E122', 'stable local'),
                ('mut space=allocator_of()', 'E108', 'one owner')):
            with self.subTest(body=body):
                self.refuse(self.program('', 'fn f(shared:ref Table, view:[]u8)->Error!void { mut heap=system_allocator() mut b=try buffer(u8,mut heap,1) '
                                         'let fixed=try buffer(u8,mut heap,1) mut t=Table{rows:try buffer(u8,mut heap,1),count:0} ' + body + ' }\n'), code, message)

    def test_it_only_allocates(self):
        cases = {
            'arena_reset(mut space)': 'E103', 'let n=arena_remaining(mut space)': 'E103', 'let copy=space': 'E172', 'let held=move space': 'E172',
            'let again=mut space': 'E172', 'space=allocator_of(mut b)': 'E172', 'let c=try buffer(u8,mut allocator_of(mut b),1)': 'E172',
            'defer use(mut space)': 'E172', 'let pair=[1]Allocator{space}': None, 'take(space)': None, 'reset(mut space)': None,
            'allocator_of(mut b)': 'E172'}
        extra = 'fn use(p:mut Allocator) {}\nfn take(p:Allocator) {}\nfn reset(p:mut Arena) {arena_reset(mut p)}\n'
        for kind, make in PROVIDERS:
            for body, code in cases.items():
                with self.subTest(provider=kind, body=body):
                    with self.assertRaises(Fault) as caught:
                        self.compile(self.program(make + ' mut b=try buffer(u8,mut a,1) mut space=allocator_of(mut b) ' + body, extra if 'take' in body else extra.replace('fn take(p:Allocator) {}\n', '')))
                    if code: self.assertEqual(caught.exception.diagnostic.code, code, caught.exception.diagnostic.message)
        for body in ('fn f(b:mut Buffer(u8))->Allocator { mut space=allocator_of(mut b) return space }\n', 'fn f(b:mut Buffer(u8))->Allocator { return allocator_of(mut b) }\n',
                     'type Held {a:Allocator}\nfn f(b:mut Buffer(u8))->Held { mut space=allocator_of(mut b) return Held{a:space} }\n'):
            with self.subTest(body=body), self.assertRaises(Fault): self.compile(self.program('', body))

    # How storage made through space can leave the function that made it.
    PATHS = {
        'call': ('fn make(b:mut Buffer(u8))->Error!Buffer(u8) { mut space=allocator_of(mut b) return try buffer(u8,mut space,1) }\n', 'let made=try make(mut first)'),
        'generic': ('fn make(comptime T:Type,b:mut Buffer(T))->Error!Buffer(T) { mut space=allocator_of(mut b) return try buffer.reserve(T,mut space,1) }\n', 'let made=try make(u8,mut first)'),
        'record': ('fn make(t:mut Table)->Error!Table { mut space=allocator_of(mut t.rows) return Table{rows:try buffer(u8,mut space,1),count:1} }\n', 'mut t=Table{rows:move first,count:0} let made=try make(mut t)'),
        'lent': ('fn fill(p:mut Allocator)->Error!Buffer(u8) { return try buffer(u8,mut p,1) }\nfn make(b:mut Buffer(u8))->Error!Buffer(u8) { mut space=allocator_of(mut b) return try fill(mut space) }\n', 'let made=try make(mut first)'),
        'direct': ('', 'mut space=allocator_of(mut first) let made=try buffer(u8,mut space,1)'),
        'catch': ('', 'mut space=allocator_of(mut first) let made=buffer(u8,mut space,1) catch try buffer(u8,mut space,1)'),
    }

    def test_what_it_allocates_belongs_to_the_same_arena(self):
        for kind, make in PROVIDERS:
            for path, (extra, use) in self.PATHS.items():
                result = 'Table' if path == 'record' else 'Buffer(u8)'
                leak = extra + f'fn leak()->Error!{result} {{ {make} mut first=try buffer(u8,mut a,1) {use} return move made }}\n'
                reset = extra + f'fn early()->Error!void {{ {make} mut first=try buffer(u8,mut a,1) {use} drop_rows(move first) arena_reset(mut a) print(made.{"count" if path == "record" else "len"}) }}\nfn drop_rows(b:Buffer(u8)) {{}}\n'
                if path == 'record': reset = reset.replace('drop_rows(move first)', 'drop_rows(move t)').replace('drop_rows(b:Buffer(u8))', 'drop_rows(b:Table)')
                with self.subTest(provider=kind, path=path):
                    if kind == 'system':
                        self.compile(self.program('', leak))
                        continue
                    self.refuse(self.program('', leak), 'E172', 'cannot outlive its local Arena')
                    self.refuse(self.program('', reset), 'E172', 'Arena')

    def test_the_arena_cannot_end_or_reset_first(self):
        for _, make in ARENAS:
            self.refuse(self.program(make + ' mut b=try buffer(u8,mut a,1) mut space=allocator_of(mut b) arena_reset(mut a) let c=try buffer(u8,mut space,1)'), 'E172', 'Arena')

    def test_effects_show_the_allocation(self):
        source = ERRORS + '''fn peek(b:mut Buffer(u8)) { mut space=allocator_of(mut b) }
fn more(b:mut Buffer(u8))->Error!Buffer(u8) { mut space=allocator_of(mut b) return try buffer(u8,mut space,1) }
fn main() { mut heap=system_allocator() mut b=buffer(u8,mut heap,1) catch { return } peek(mut b) let c=more(mut b) catch { return } print(c.len) }
'''
        ir = self.compile(source)
        effects = compute_function_effects(ir)
        for name, reason in (('peek', 'allocation:allocator_of'), ('more', 'allocation:buffer')):
            found = effects[name]
            self.assertTrue(found['may_allocate'], found)
            self.assertIn(reason, found['reasons'])
            self.assertEqual([row['kind'] for row in ir.functions[name].attrs['allocator_effects']['allocates_from']], ['input'])
        self.assertEqual([row['kind'] for row in ir.functions['main'].attrs['allocator_effects']['allocates_from']], ['system'])

    def test_closures_may_hold_it(self):
        call = 'fn run(f:ref fn()->usize)->usize { return f() }\n'
        for kind, make in PROVIDERS:
            body = make + ' mut b=try buffer(u8,mut a,1) mut space=allocator_of(mut b) let n=run(fn [mut space]()->usize { let c=buffer(u8,mut space,9) catch { return 0 } return c.len }) '
            with self.subTest(provider=kind):
                self.compare(probe(body + 'return n as i32', call), 9)
                self.refuse(probe(body + 'let gone=move b let d=try buffer(u8,mut space,1) return n as i32', call), 'E172', 'Cannot change or move b')

    # A task keeps the allocator until it is joined, and the owner stays in place for as long.
    TASKS = '''fn more(b:mut Buffer(u8))->mem.Error!usize { mut s=allocator_of(mut b) let c=try buffer(u8,mut s,4) return c.len }
fn lent(p:mut Allocator)->mem.Error!usize { let c=try buffer(u8,mut p,4) return c.len }
fn look(b:ref Buffer(u8))->usize { return b.len }
fn run(f:ref fn()->usize)->usize { return f() }
'''

    def test_a_task_that_has_it_holds_the_owner(self):
        mine, owner, arena = 'Cannot use s while task t has it', 'Cannot change or move y while task t reads it', 'belongs to task t until it is joined'
        # (body, what refuses it on the system heap, and where x and y share an arena)
        cases = (
            ('let t=try spawn tasks,lent(mut s) try buffer.push(mut y,1)', owner, owner), ('let t=try spawn tasks,lent(mut s) let z=move y', owner, owner),
            ('let t=try spawn tasks,lent(mut s) let u=try spawn tasks,lent(mut s)', mine, mine), ('let t=try spawn tasks,lent(mut s) let c=try buffer(u8,mut s,1)', mine, mine),
            ('let t=try spawn tasks,lent(mut s) print(y.len)', None, None),
            ('let t=try spawn tasks,lent(mut s) print(try task.join(move t)) try buffer.grow(mut y,9)', None, None),
            ('let t=try spawn tasks,run(fn [mut s]()->usize { let c=buffer(u8,mut s,1) catch { return 0 } return c.len })', None, None),
            ('let t=try spawn tasks,more(mut x) let u=try spawn tasks,more(mut y)', None, arena), ('let t=try spawn tasks,more(mut x) print(try more(mut y))', None, arena),
            ('let t=try spawn tasks,look(x) let c=try buffer(u8,mut s,1)', None, arena))
        head = ERRORS.replace('error Error { ', 'error Error { include task.Error, ') + self.TASKS
        for kind, make in PROVIDERS:
            for body, system, shared in cases:
                source = (head + 'fn work()->Error!void { ' + make + ' mut x=try buffer(u8,mut a,4) mut y=try buffer(u8,mut a,4) mut s=allocator_of(mut y)\n'
                          'try task_scope tasks=task.scope(task.sequential(),task.Policy.join_all) { ' + body + ' }\n}\nfn main() {}\n')
                refusal = system if kind == 'system' else shared
                with self.subTest(provider=kind, body=body):
                    if refusal: self.refuse(source, 'E172', refusal)
                    else: self.compile(source)

    def test_tasks_with_an_arena_each_may_use_it(self):
        source = '''import "base:mem"
error Error { include task.Error, include mem.ArenaError }
fn fill(items:Buffer(u8), rounds:usize)->mem.Error!usize {
    mut held=move items mut total:usize=0
    for i in 0..rounds { mut space=allocator_of(mut held) let part=try buffer.fill(mut space,i%7+1,1 as u8) for x in part { total+=x as usize } }
    return total
}
fn main()->Error!void {
    mut heap = system_allocator()
    mut one=try arena(mut heap, 100000) mut two=try arena(mut heap, 100000) 
    let x=try buffer(u8,mut one,1) let y=try buffer(u8,mut two,1) let z=try buffer(u8,mut heap,1)
    try task_scope tasks=task.scope(task.sequential(),task.Policy.join_all) {
        let a=try spawn tasks, fill(move x,700)
        let b=try spawn tasks, fill(move y,1400)
        let c=try spawn tasks, fill(move z,2100)
        print(try task.join(move a),try task.join(move b),try task.join(move c))
    }
    print(live_allocations())
}
'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(source)
            subprocess.run([sys.executable, ROOT / 'crank.py', 'build', path, '--output', Path(folder) / 'out', '--target', 'native', '--threads', '4'],
                           check=True, capture_output=True, text=True)
            found = subprocess.run([Path(folder) / 'out' / host_target().program_name], capture_output=True, text=True, timeout=60)
        self.assertEqual((found.stdout, found.returncode), ('2800 5600 8400\n0\n', 0), found.stderr)

    def test_freestanding_code_may_use_it(self):
        source = '''import "base:mem"
error Error { include mem.ArenaError }
fn beside(b:mut Buffer(u8))->mem.Error!Buffer(u8) { mut space=allocator_of(mut b) return buffer.fill(mut space,2,21 as u8) }
fn work()->Error!i32 { ''' + REGION + ''' mut b=try buffer(u8,mut a,1) let c=try beside(mut b) return (c[0]+c[1]) as i32 }
export extern "C" fn probe()->i32 { return work() catch -1 }
'''
        for engine in (build, build_direct):
            with self.subTest(engine=engine.__module__), tempfile.TemporaryDirectory() as directory:
                options = {'target': 'wasm', 'optimize': True} if engine is build else {}
                engine(self.compile(source), directory, profile='freestanding', wasm_memory_pages=4, **options)
                evidence = json.loads((Path(directory) / 'module.profile.json').read_text())
                self.assertEqual((evidence['profile'], evidence['wasm']['imports']), ('freestanding', 0))
                self.assertEqual(self.execute(Path(directory), [('probe', [])]), [{'value': '42'}])


if __name__ == '__main__':
    unittest.main()
