"""Storage comes from an allocator that the caller names: no builtin and no library function takes the system heap by itself."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.backends.shared.resource_profile import prepare_freestanding
from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, ARENA_FORMS, Fault, lex
from crank_lang.semantics import function_effects
from tools.checks.conformance import checked
import test_arena_domains as helpers
from test_fixed_region import probe

ROOT = Path(__file__).resolve().parents[1]
LIBRARY = sorted([*ROOT.glob('base/*.crk'), *ROOT.glob('core/*.crk')])

# Every builtin that can allocate, by where its storage comes from. The first call names
# the allocator, the second is the same call without it.
NAMED = {
    'buffer': ('buffer(u8, mut heap, 2)', 'buffer(u8, 2)'),
    'buffer.fill': ('buffer.fill(mut heap, 2, 1 as u8)', 'buffer.fill(2, 1 as u8)'),
    'buffer.reserve': ('buffer.reserve(u8, mut heap, 2)', 'buffer.reserve(u8, 2)'),
    'clone': ('clone(mut heap, bytes)', 'clone(bytes)'),
    'slab_reserve': ('slab_reserve(i32, mut heap, 2)', 'slab_reserve(i32, 2)'),
    'byte_builder_with_capacity': ('byte_builder_with_capacity(mut heap, 2)', 'byte_builder_with_capacity(2)'),
    'arena': ('arena(mut heap, 64)', 'arena(64)'),
    'os.args': ('os.args(system, mut heap)', 'os.args(system)'),
    'os.env': ('os.env(system, mut heap, bytes)', 'os.env(system, bytes)'),
}
# These grow or fill storage that the caller passes, in the allocator it already has.
OWNER = {'buffer.push', 'buffer.grow', 'buffer.append', 'buffer.extend', 'buffer.replace', 'buffer.swap_remove', 'slab_push',
         'byte_builder_reserve', 'byte_builder_append_slice'}
# These are the allocators themselves; none of them takes heap storage.
PROVIDERS = {'system_allocator', 'allocator_of', 'native_allocator', 'arena_from_slice', 'arena_from_address'}
# Operations of the IR, and the two reads that core:io and core:fs call with their allocator.
INTERNAL = {*ALLOCATOR_FORMS.values(), *ARENA_FORMS.values(), 'read_stdin', 'allocator_read_stdin', 'allocator_read_file'}
# What the IR calls on the system heap, and what makes a system allocator.
HEAP = {*ALLOCATOR_FORMS, 'read_stdin', 'arena', 'system_allocator', 'native_allocator'}

# Each collection starts with no room and grows, so the growth has to find its allocator too.
EVERYTHING = '''import "base:mem"
import "core:byte_builder"
import "core:config"
import "core:config_hashed"
import "core:fixed_buffers"
import "core:key_map"
import "core:key_set"
import "core:map"
import "core:owned_list"
import "core:path"
import "core:pool"
import "core:set"
import "core:text"
import "core:text_builder"
import "core:text_intern"
error Error { include mem.ArenaError, include mem.PopError, include pool.Error, include key_map.Error, include map.Error, include path.Error,
    include text_intern.Error, include text.Error, include fixed_buffers.Error }
fn hash_key(k:i32)->u64 {return (k as u64)%4}
fn equal_key(a:i32,b:i32)->bool {return a==b}
keypolicy IntKey(i32) {hash:hash_key,equal:equal_key}
fn policies(a:mut Allocator)->Error!i32 {
    mut keyed=try key_map.new(i32,i32,IntKey,mut a,1) mut members=try key_set.create(i32,IntKey,mut a,1)
    for i in 0 as i32..24 { try key_map.set(mut keyed,i,i) let _new=try key_set.insert(mut members,i) }
    return (key_map.len(keyed)+key_set.size(members)) as i32
}
fn strings(a:mut Allocator)->Error!i32 {
    mut table=try map.new(i32,mut a,0) mut words=try set.create(mut a,0)
    for i in 0 as i32..24 { let key=[2]u8 {65+(i as u8),66} try map.set(mut table,key,i) let _new=try set.insert(mut words,key) }
    return (map.len(table)+set.size(words)) as i32
}
fn sequences(a:mut Allocator)->Error!i32 {
    mut numbers=try owned_list.new(i32,mut a) mut rows=try pool.new(i32,mut a) mut slots=try fixed_buffers.filled(i32,mut a,3,1)
    mut builder=try byte_builder.new(mut a) mut line=try text_builder.new(mut a,0) mut names=try text_intern.new(mut a,1,1)
    for i in 0 as i32..24 {
        let key=[2]u8 {65+(i as u8),66} try owned_list.push(mut numbers,i) let _row=try pool.insert(mut rows,i)
        try byte_builder.append_slice(mut builder,key) try text_builder.push_slice(mut line,key) let _symbol=try text_intern.intern(mut names,key)
    }
    return (owned_list.len(numbers)+byte_builder.len(mut builder)) as i32+(try fixed_buffers.get(mut slots,2))
}
fn texts(a:mut Allocator)->Error!i32 {
    let copy=try text.from_slice(mut a,"abc") let file=try path.parse(mut a,"a/b") let both=try path.join(mut a,ref file,ref file)
    let plain=try config.parse(mut a,"[s]\\nk=\\"v\\"\\n") let hashed=try config_hashed.parse(mut a,"[s]\\nk=\\"v\\"\\n")
    return text.as_bytes(copy).len as i32
}
'''


def named_calls(path):
    """(line, name) of every call in a source file, also in generic functions that nothing instantiates."""
    tokens = [token for token in lex(path.read_text())[0] if token.kind not in {'space', 'comment', 'whitespace', 'newline'}]
    return [(token.line, token.text) for token, after in zip(tokens, tokens[1:]) if after.text == '(']


class NoHiddenHeap(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def test_every_allocating_builtin_is_accounted_for(self):
        groups = [set(NAMED), OWNER, PROVIDERS, INTERNAL]
        self.assertEqual(set().union(*groups), set(function_effects._ALLOCATE))
        self.assertEqual(sum(map(len, groups)), len(function_effects._ALLOCATE))

    def test_a_builtin_without_an_allocator_is_refused(self):
        program = ('import "core:host"\nfn work(system:ref host.Host,bytes:[]u8) using IO { mut heap=system_allocator() let made=CALL catch return }\n'
                   'fn main(system:host.Host) { with IO=host.stdio(system) { work(ref system,"a") } }\n')
        for name, (with_it, without) in NAMED.items():
            with self.subTest(name=name):
                # An arena has to be bound with try.
                source = probe('mut heap=system_allocator() mut made=try CALL return 1') if name == 'arena' else program
                self.compile(source.replace('CALL', with_it))
                with self.assertRaises(Fault) as caught:
                    self.compile(source.replace('CALL', without))
                self.assertEqual(caught.exception.diagnostic.code, 'E108', caught.exception.diagnostic.message)
        for name in sorted(INTERNAL):
            with self.subTest(name=name), self.assertRaises(Fault) as caught:
                self.compile(program.replace('CALL', f'{name}(mut heap, 2)'))

    def test_no_library_source_names_the_heap(self):
        self.assertGreater(len(LIBRARY), 35)
        for path in LIBRARY:
            with self.subTest(module=path.stem):
                self.assertEqual([call for call in named_calls(path) if call[1] in {'system_allocator', 'native_allocator', 'arena'}], [])

    def test_no_library_function_reaches_the_heap_in_the_ir(self):
        seen = 0
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / 'everything.crk'
            program.write_text(EVERYTHING + 'fn main() {}\n')
            for path in [program, *LIBRARY]:
                with self.subTest(module=path.stem):
                    ir = checked(path)
                    for name, function in ir.functions.items():
                        if name == 'main': continue
                        seen += 1
                        calls = {node.children[0].value for node in nodes_of(function) if node.kind == 'call' and node.children[0].kind == 'name'}
                        self.assertFalse(calls & HEAP, name)
                        effects = function.attrs.get('allocator_effects') or {'allocates_from': ()}
                        self.assertNotIn('system', {atom['kind'] for atom in effects['allocates_from']}, name)
        self.assertGreater(seen, 300)

    def test_the_library_runs_in_one_fixed_region(self):
        # A freestanding build has no heap at all, and refuses a program that could reach one.
        parts = ('policies', 'strings', 'sequences', 'texts')
        regions = ''.join(f'fn in_{part}()->Error!i32 {{ mut raw=[8192]u8 {{repeat 0}} mut a=try arena_from_slice(mut raw) return {part}(mut a) }}\n' for part in parts)
        ir = self.compile(EVERYTHING + regions + 'fn work()->Error!i32 { return ' + '+'.join(f'(try in_{part}())' for part in parts) + ' }\n'
                          'export extern "C" fn probe()->i32 { return work() catch -1 }\n')
        prepare_freestanding(ir)
        for engine in (build, build_direct):
            with self.subTest(engine=engine.__module__), tempfile.TemporaryDirectory() as directory:
                options = {'target': 'wasm', 'optimize': True} if engine is build else {}
                engine(ir, directory, profile='freestanding', wasm_memory_pages=6, **options)
                self.assertEqual(self.execute(Path(directory), [('probe', [])]), [{'value': '172'}])

    GROWN = '''import "core:key_map"
import "core:map"
import "core:text"
error Error { include key_map.Error, include map.Error, include text.Error, include mem.ArenaError }
fn hash_key(k:i32)->u64 {return (k as u64)%4}
fn equal_key(a:i32,b:i32)->bool {return a==b}
keypolicy IntKey(i32) {hash:hash_key,equal:equal_key}
import "base:mem"
fn copied(a:mut Allocator,names:mut Buffer(text.Text))->Error!usize {
    mut beside=allocator_of(mut names) let first=try text.from_slice(mut beside,"ab") try buffer.push(mut names,move first) try buffer.push(mut names,try text.from_slice(mut a,"cde"))
    return text.as_bytes(names[0]).len+text.as_bytes(names[1]).len
}
fn work()->Error!i32 {
    mut heap=system_allocator() mut table=try key_map.new(i32,i32,IntKey,mut heap,1) mut words=try map.new(i32,mut heap,1)
    for i in 0 as i32..40 { try key_map.add(mut table,i,i) let key=[1]u8 {65+(i as u8)} try map.set(mut words,key,i) }
    mut names=try buffer.reserve(text.Text,mut heap,2) let n=try copied(mut heap,mut names)
    EXTRA
    return (key_map.len(table)+map.len(words)+n) as i32
}
export extern "C" fn probe()->i32 { let n=work() catch -1 assert_equal(live_allocations(),0) return n }
'''

    def test_a_program_on_the_system_heap_needs_no_arena_runtime(self):
        plain = self.GROWN.replace('EXTRA', '')
        with_arena = self.GROWN.replace('EXTRA', 'mut space=try arena(mut heap,64) assert_equal(arena_remaining(mut space),64)')
        for source, used in ((plain, False), (with_arena, True)):
            with self.subTest(arena=used):
                ir = self.compile(source)
                before = {name: function.dump() for name, function in ir.functions.items()}
                text, _ = CBackend(ir).generate()
                for call in ('uni_allocate_from', 'uni_allocate_like', 'uni_arenas'):
                    self.assertEqual(call in text, used, call)
                self.assertEqual({name: function.dump() for name, function in ir.functions.items()}, before)  # other backends read the same IR
                self.compare(source, 85)

    def test_reading_all_input_needs_no_arena_runtime(self):
        # io.read_all passes its two causes, and still reads on the system heap.
        ir = self.compile('import "core:io"\nfn main(host: Host) {\n    with IO = stdio(host) {\n        mut heap = system_allocator()\n'
                          '        let bytes = io.read_all(mut heap) catch return\n        print(bytes.len)\n    }\n}\n')
        text, _ = CBackend(ir).generate()
        self.assertIn('uni_read_all(', text)
        for call in ('uni_read_all_from', 'uni_allocate_from', 'uni_arenas'):
            self.assertNotIn(call, text)


if __name__ == '__main__':
    unittest.main()
