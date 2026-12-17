"""Native language integration with real, instrumented C storage providers."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import signal
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parents[1]
CLANG = shutil.which('clang')
DECL = 'extern "C" allocator custom_storage;\n'
CONTROL = '''extern "C" fn fixture_set_limit(bytes:u64)->void;
extern "C" fn fixture_requests()->u64;
extern "C" fn fixture_opens()->u64;
extern "C" fn fixture_closes()->u64;
extern "C" fn fixture_live()->u64;
'''
PROVIDER = r'''
#include "uni_allocator_provider.h"
#include <assert.h>
#include <stdlib.h>
#include <string.h>
typedef struct allocation { void *base; size_t bytes; struct allocation *next; } allocation;
typedef struct context { allocation *blocks; unsigned live; } context;
static uint64_t requests, opens, closes, live, maximum=UINT64_MAX;
extern int32_t pure_probe(void);
extern int uni_run(void);
extern void uni___test_0(void);
static void reenter(const char *phase) {
    const char *selected=getenv("UNI_PROVIDER_REENTER");
    const char *entry=getenv("UNI_PROVIDER_ENTRY");
    static unsigned entered;
    if (!selected || strcmp(phase,selected) || entered) return;
    entered=1;
    if (!entry || !strcmp(entry,"export")) (void)pure_probe();
    else if (!strcmp(entry,"run")) (void)uni_run();
    else if (!strcmp(entry,"test")) uni___test_0();
    else abort();
    _Exit(91); /* A missing entry guard must fail with a distinct status. */
}
static int provider_open(void **out) {
    reenter("open"); assert(!*out);
    context *state=calloc(1,sizeof(context)); assert(state); *out=state; ++opens; return 0;
}
static void *provider_allocate(void *opaque,size_t bytes,size_t alignment) {
    reenter("allocate"); context *state=opaque; assert(state && bytes && alignment==16 && !(bytes&15));
    ++requests; if (bytes>maximum) return NULL;
    allocation *record=malloc(sizeof(allocation)); assert(record);
    record->base=aligned_alloc(alignment,bytes); assert(record->base);
    record->bytes=bytes; record->next=state->blocks; state->blocks=record;
    ++state->live; ++live; memset(record->base,0xa5,bytes); return record->base;
}
static void provider_release(void *opaque,void *base,size_t bytes,size_t alignment) {
    reenter("release"); context *state=opaque; assert(state && alignment==16 && state->live && live);
    allocation **link=&state->blocks;
    while (*link && (*link)->base!=base) link=&(*link)->next;
    assert(*link && (*link)->bytes==bytes);
    allocation *record=*link; *link=record->next;
    --state->live; --live; free(base); free(record);
}
static void provider_close(void *opaque) {
    reenter("close"); context *state=opaque; assert(state && !state->live && !state->blocks);
    free(state); ++closes;
}
const uni_allocator_provider_v1 custom_storage = {1,sizeof(uni_allocator_provider_v1),provider_open,provider_allocate,provider_release,provider_close};
const uni_allocator_provider_v1 other_storage = {1,sizeof(uni_allocator_provider_v1),provider_open,provider_allocate,provider_release,provider_close};
void fixture_set_limit(uint64_t bytes) { maximum=bytes; }
uint64_t fixture_requests(void) { return requests; }
uint64_t fixture_opens(void) { return opens; }
uint64_t fixture_closes(void) { return closes; }
uint64_t fixture_live(void) { return live; }
int32_t fixture_foreign_entry(void) { reenter("foreign"); return 42; }
'''
ADAPTERS = '''export extern "C" fn pure_probe()->i32 {return 31}
fn main() {assert_equal(probe(),42)}
test "provider adapter" {assert_equal(probe(),42)}
'''


def no_core_dump():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


@unittest.skipUnless(CLANG, 'clang required')
class NativeProviderIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.output = self.directory / 'out'
        self.provider = self.directory / 'provider.c'
        self.provider.write_text(PROVIDER)
        self.object = self.directory / 'provider.o'
        subprocess.run([CLANG, '-std=c11', '-Wall', '-Wextra', '-Werror', '-fPIC',
                        '-I', str(ROOT / 'runtime/c'), '-c', str(self.provider), '-o', str(self.object)],
                       check=True, capture_output=True, text=True)

    def compile(self, source):
        path = self.directory / 'main.crk'
        path.write_text(source)
        _, checker, diagnostics, _ = compile_path(path)
        if diagnostics:
            d = diagnostics[0]
            raise Fault(d.code, d.message, d.token, d.hint)
        return lower(checker)

    def assemble(self, source, *, optimize=False):
        ir = self.compile(source)
        artifacts, manifest = build(ir, self.output, target='native', native_artifact='both',
                                    optimize=optimize, foreign_objects=[self.object])
        return ir, artifacts, manifest

    def execute(self, source, *, optimize=False):
        result = self.assemble(source, optimize=optimize)
        completed = subprocess.run([str(self.output / 'program')], capture_output=True, text=True,
                                   preexec_fn=no_core_dump)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        library = ctypes.CDLL(str(self.output / 'module.so'))
        probe = getattr(library, result[2]['probe']['symbol'])
        probe.restype = ctypes.c_int32
        self.assertEqual(probe(), 42)
        return result

    def sanitize_output(self):
        binary = self.directory / 'sanitized'
        command = [CLANG, '-std=c11', '-O1', '-g', '-Wall', '-Werror',
                   '-Wno-unused-variable', '-Wno-unused-function', '-I', str(ROOT / 'runtime/c'),
                   '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                   str(self.output / 'module.c'), str(self.provider), '-lm', '-o', str(binary)]
        compiled = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(compiled.returncode, 0, compiled.stderr)
        env = dict(os.environ, ASAN_OPTIONS='detect_leaks=1:halt_on_error=1', UBSAN_OPTIONS='halt_on_error=1')
        executed = subprocess.run([str(binary)], env=env, capture_output=True, text=True,
                                  preexec_fn=no_core_dump)
        self.assertEqual(executed.returncode, 0, executed.stderr)


    def test_stdin_read_lands_in_a_native_provider_with_one_request(self):
        # A provider has no free tail: the input is read into system storage,
        # copied once into an exact provider block, and the temporary released.
        source = DECL + CONTROL + '''
        import "base:mem"
        import "core:io"
        error Error { include mem.Error, include io.Error }
        fn read(p:mut Allocator)->Error!Buffer(u8) using IO {return try io.read_all(mut p)}
        fn work()->Error!i32 using IO {unsafe {
            mut p=try native_allocator(custom_storage)
            let requests=fixture_requests()
            let bytes=try read(mut p)
            assert_equal(fixture_requests(),requests+1)
            assert_equal(bytes.len,5) assert_equal(bytes[0],104 as u8) assert_equal(bytes[4],111 as u8)
            return 42
        }}
        export extern "C" fn probe(host: Host)->i32 {
            mut n: i32 = -1
            with IO = stdio(host) { n = work() catch -1 }
            assert_equal(live_allocations(),0) return n
        }
        ''' + ADAPTERS
        self.assemble(source)
        completed = subprocess.run([str(self.output / 'program')], input=b'hello', capture_output=True,
                                   preexec_fn=no_core_dump)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)

    def test_over_aligned_elements_start_at_their_alignment(self):
        # The provider sees a 16-aligned request that much longer; the payload
        # starts at the next multiple of 128 and a release finds the block again.
        # The sanitized run checks each access against the 128-byte alignment.
        source = DECL + CONTROL + '''
        import "base:mem"
        error Error { include mem.ArenaError }
        type Padded { align(128) value: u64 }
        fn work()->Error!i32 { unsafe {
            mut p=try native_allocator(custom_storage)
            mut items=try buffer.reserve(Padded,mut p,1)
            try buffer.push(mut items,Padded { value: 40 })
            try buffer.grow(mut items,3)
            try buffer.push(mut items,Padded { value: 2 })
            mut filled=try buffer.fill(mut p,3,Padded { value: 1 })
            filled[2].value=0
            mut from=allocator_of(mut items)
            mut more=try buffer.reserve(Padded,mut from,2)
            try buffer.push(mut more,Padded { value: 0 })
            return (items[0].value + items[1].value + more[0].value + filled[2].value) as i32
        }}
        export extern "C" fn probe()->i32 {
            let result=work() catch -1
            assert_equal(live_allocations(),0)
            unsafe {assert_equal(fixture_live(),0) assert_equal(fixture_opens(),fixture_closes())}
            return result
        }
        ''' + ADAPTERS
        self.execute(source)
        self.sanitize_output()

    def test_scoped_erased_authority_zero_adoption_and_growth(self):
        source = DECL + CONTROL + '''
        import "base:mem"
        error Error { include mem.ArenaError }
        fn empty(p:mut Allocator)->Error!Buffer(u8) {
            let b=try byte_builder_with_capacity(mut p,0) return byte_builder_into_bytes(move b)
        }
        fn change(other:mut Allocator,b:mut Buffer(u8))->Error!void {
            let temporary=try buffer.reserve(u8,mut other,0)
            assert_equal(buffer.capacity(temporary),0) try buffer.grow(mut b,1) return
        }
        fn work()->Error!i32 { mut heap = system_allocator() unsafe {
            mut first=try native_allocator(custom_storage)
            mut second=try arena(mut heap, 256)
            mut b=try empty(mut first)
            assert_equal(live_allocations(),2)
            let requests=fixture_requests()
            try change(mut second,mut b)
            assert_equal(fixture_requests(),requests+1)
            try buffer.push(mut b,42 as u8)
            assert_equal(b[0],42 as u8) return 42
        }}
        export extern "C" fn probe()->i32 {
            let result=work() catch -1
            assert_equal(live_allocations(),0)
            unsafe {assert_equal(fixture_live(),0) assert_equal(fixture_opens(),fixture_closes())}
            return result
        }
        ''' + ADAPTERS
        ir, _, _ = self.execute(source)
        receipt = json.loads((self.output / 'module.native.json').read_text())
        provider = receipt['native_providers']
        self.assertEqual(provider['abi_version'], 1)
        self.assertEqual(provider['descriptor_symbols'], ['custom_storage'])
        abi = (self.output / 'uni_allocator_provider.h').read_bytes()
        self.assertEqual(provider['abi_header_sha256'], hashlib.sha256(abi).hexdigest())
        self.assertIn('extern const uni_allocator_provider_v1 custom_storage;',
                      (self.output / 'module.imports.h').read_text())
        self.assertEqual(len(ir.native_providers), 1)

    def test_nested_mixed_domains_list_map_set_and_text(self):
        source = (ROOT / 'tests/pass/arena-collections.crk').read_text()
        source = source.replace('mut slabs = try arena(mut heap, 8192)', 'mut slabs = try native_allocator(custom_storage)')
        source = source.replace('mut children = try arena(mut heap, 512)', 'mut children = try arena(mut heap, 512)')
        source = source.replace('mut keys = try arena(mut heap, 2048)', 'mut keys = try native_allocator(other_storage)')
        source = source.replace('arena_reset(mut keys)', '').replace('arena_reset(mut slabs)', '')
        source = source.replace('assert_equal(arena_remaining(mut slabs), 8192)', '')
        source = source.replace('!i32 {', '!i32 {unsafe {')
        source = source.replace('return 42\n}', 'return 42\n}}')
        source = source.replace('fn main() { print(probe()) }', 'fn main() { assert_equal(probe(),42) }')
        source = DECL + 'extern "C" allocator other_storage;\n' + source
        # C fixture adapter references remain valid even though this test has its own test body.
        source += '\nexport extern "C" fn pure_probe()->i32 {return 31}\n'
        self.execute(source, optimize=True)
        self.sanitize_output()

    def test_owning_field_replacement_returns_provider_blocks_once(self):
        # The provider's own live count and ASan both see each replaced
        # owner returned exactly once: no leak and no double release.
        source = DECL + CONTROL + '''
        type Holder { id: i32, bytes: Buffer(u8) }
        import "base:mem"
        error Error { include mem.ArenaError }
        fn regrow(h:mut Holder,p:mut Allocator,n:usize)->Error!void {h.bytes=try buffer.reserve(u8,mut p,n) return}
        fn work()->Error!i32 { mut heap = system_allocator() unsafe {
            mut p=try native_allocator(custom_storage)
            mut h=Holder{id:1,bytes:try buffer.reserve(u8,mut p,4)}
            let live=fixture_live()
            mut i:usize=0
            while i<5 {
                h.bytes=try buffer.reserve(u8,mut p,i+1)
                assert_equal(fixture_live(),live)
                i+=1
            }
            try regrow(mut h,mut p,9)
            assert_equal(fixture_live(),live)
            h.bytes=try buffer.reserve(u8,mut heap,3)
            assert_equal(fixture_live(),live-1)
            return 39+(buffer.capacity(h.bytes) as i32)
        }}
        export extern "C" fn probe()->i32 {
            let result=work() catch -1
            assert_equal(live_allocations(),0)
            unsafe {assert_equal(fixture_live(),0) assert_equal(fixture_opens(),fixture_closes())}
            return result
        }
        ''' + ADAPTERS
        self.execute(source)
        self.sanitize_output()

    def test_growth_refusal_preserves_owner_then_retries_exact_minimum(self):
        source = DECL + CONTROL + '''
        import "core:owned_list"
        import "base:mem"
        error Error { include mem.Error, include mem.PopError }
        fn oom()->mem.Error!void {fail mem.Error.OutOfMemory}
        fn work()->Error!i32 {unsafe {
            mut p=try native_allocator(custom_storage)
            mut list=try owned_list.with_capacity(u8,mut p,17)
            mut i:usize=0 while i<17 {try owned_list.push(u8,mut list,i as u8) i+=1}
            fixture_set_limit(48)
            // Preferred 34-byte growth charges 64 and fails, minimum18 charges48.
            let before=fixture_requests()
            try owned_list.push(u8,mut list,42 as u8)
            assert_equal(fixture_requests(),before+2)
            assert_equal(buffer.capacity(list.storage),18)
            assert_equal(list.storage[0],0 as u8) assert_equal(list.storage[16],16 as u8)
            fixture_set_limit(16)
            let live=live_allocations()
            assert(buffer.grow(mut list.storage,50)==oom())
            assert_equal(live_allocations(),live) assert_equal(buffer.capacity(list.storage),18)
            assert_equal(try owned_list.pop(u8,mut list),42 as u8)
            let requests=fixture_requests()
            assert(buffer.grow(mut list.storage,67108865)==oom())
            assert_equal(fixture_requests(),requests)
            fixture_set_limit(18446744073709551615)
            return 42
        }}
        export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''' + ADAPTERS
        self.execute(source)
        self.sanitize_output()

    def test_map_growth_failure_releases_offered_child_and_preserves_entries(self):
        source = DECL + CONTROL + '''
        import "core:map"
        import "base:mem"
        error Error { include map.Error, include mem.Error }
        fn oom()->map.Error!void {fail map.Error.OutOfMemory}
        fn insert(p:mut Allocator,m:mut map.Map(Buffer(u8)),value:Buffer(u8))->map.Error!void {
            return map.add(Buffer(u8),mut m,[1]u8{113},move value)
        }
        fn work()->Error!i32 { mut heap = system_allocator() unsafe {
            mut p=try native_allocator(custom_storage)
            mut m=try map.new(Buffer(u8),mut p,4)
            // Four keys fill the entries and half the index.
            try map.add(Buffer(u8),mut m,[1]u8{97},try buffer.fill(mut heap,1,7 as u8))
            try map.add(Buffer(u8),mut m,[1]u8{99},try buffer.fill(mut heap,1,8 as u8))
            try map.add(Buffer(u8),mut m,[1]u8{103},try buffer.fill(mut heap,1,9 as u8))
            try map.add(Buffer(u8),mut m,[1]u8{109},try buffer.fill(mut heap,1,10 as u8))
            fixture_set_limit(208)
            let before=live_allocations()
            let requests=fixture_requests()
            let offered=try buffer.fill(mut heap,1,11 as u8)
            assert(insert(mut p,mut m,move offered)==oom())
            assert_equal(fixture_requests(),requests+3)
            assert_equal(live_allocations(),before) assert_equal(map.len(Buffer(u8),m),4)
            let existing=try map.take(Buffer(u8),mut m,[1]u8{97})
            assert_equal(existing[0],7 as u8) assert_equal(map.len(Buffer(u8),m),3)
            fixture_set_limit(18446744073709551615)
            return 42
        }}
        export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''' + ADAPTERS
        self.execute(source)
        self.sanitize_output()

    def test_provider_only_all_callbacks_reject_public_adapter_reentry(self):
        source = DECL + '''
        import "base:mem"
        error Error { include mem.Error }
        fn work()->Error!i32 {unsafe {
            mut p=try native_allocator(custom_storage)
            let b=try buffer.reserve(u8,mut p,0)
            assert_equal(buffer.capacity(b),0) return 42
        }}
        export extern "C" fn probe()->i32 {return work() catch -1}
        ''' + ADAPTERS
        self.assemble(source)
        emitted = (self.output / 'module.c').read_text()
        self.assertIn('uni_provider_entry_guard(&uni_native_provider_runtime)', emitted)
        for callback in ('open', 'allocate', 'release', 'close'):
            for entry in ('export', 'run', 'test'):
                with self.subTest(callback=callback, entry=entry):
                    environment = dict(os.environ, UNI_PROVIDER_REENTER=callback, UNI_PROVIDER_ENTRY=entry)
                    result = subprocess.run([str(self.output / 'program')], env=environment,
                                            capture_output=True, preexec_fn=no_core_dump)
                    self.assertEqual(result.returncode, -signal.SIGABRT, result.stderr.decode())

    def test_foreign_activity_uses_the_same_provider_guard(self):
        source = DECL + 'extern "C" fn fixture_foreign_entry()->i32;' + '''
        export extern "C" fn probe()->i32 {unsafe {return fixture_foreign_entry()}}
        ''' + ADAPTERS
        self.assemble(source)
        for entry in ('export', 'run', 'test'):
            with self.subTest(entry=entry):
                env = dict(os.environ, UNI_PROVIDER_REENTER='foreign', UNI_PROVIDER_ENTRY=entry)
                result = subprocess.run([str(self.output / 'program')], env=env,
                                        capture_output=True, preexec_fn=no_core_dump)
                if entry == 'export':  # the wrapper reports before the guard of the provider runtime
                    self.assertIn(result.returncode, (-signal.SIGILL, -signal.SIGTRAP))
                    self.assertIn(b'error[R013]', result.stderr)
                else:
                    self.assertEqual(result.returncode, -signal.SIGABRT, result.stderr.decode())

    def test_error_and_loop_cleanup_under_native_sanitizers(self):
        source = DECL + CONTROL + '''
        import "base:mem"
        error Error { include mem.Error, Stop = "stop" }
        fn stop()->Error!Buffer(u8) {fail Error.Stop}
        fn expected()->Error!void {fail Error.Stop}
        fn consume(a:Buffer(u8),b:Buffer(u8)) {}
        fn early()->Error!void {unsafe {
            mut p=try native_allocator(custom_storage)
            consume(try buffer.reserve(u8,mut p,0),try stop())
            return
        }}
        fn looping()->Error!void {
            mut i:i32=0
            while i<3 {unsafe {
                mut p=try native_allocator(custom_storage)
                let b=try buffer.reserve(u8,mut p,0)
                assert_equal(buffer.capacity(b),0)
                i+=1
                if i==1 {continue}
                if i==2 {break}
            }}
            return
        }
        export extern "C" fn probe()->i32 {
            assert(early()==expected())
            looping() catch assert(false)
            assert_equal(live_allocations(),0)
            unsafe {assert_equal(fixture_opens(),fixture_closes()) assert_equal(fixture_live(),0)}
            return 42
        }
        ''' + ADAPTERS
        self.assemble(source)
        self.sanitize_output()

    def test_unused_provider_is_typed_linked_and_native_only(self):
        source = DECL + '''export extern "C" fn probe()->i32 {return 42}''' + ADAPTERS
        _, artifacts, _ = self.execute(source)
        self.assertIn(self.output / 'uni_allocator_provider.h', artifacts)
        for target in ('wasm', 'both'):
            with self.subTest(target=target), self.assertRaises((Fault, ValueError)):
                build(self.compile(source), self.directory / target, target=target, foreign_objects=[self.object])
            self.assertFalse((self.directory / target).exists())

    def test_module_descriptor_identity_and_native_cache_receipts(self):
        (self.directory / 'storage.crk').write_text('module storage\nexport extern "C" allocator custom_storage;\n')
        source = 'import storage.{custom_storage}\n' + '''
        import "base:mem"
        error Error { include mem.ArenaError }
        fn work()->Error!i32 {unsafe {
            mut p=try native_allocator(custom_storage)
            let b=try buffer.reserve(u8,mut p,0)
            assert_equal(buffer.capacity(b),0) return 42
        }}
        export extern "C" fn probe()->i32 {return work() catch -1}
        ''' + ADAPTERS
        ir, _, _ = self.assemble(source)
        self.assertIn('m1__custom_storage', ir.native_providers)
        first = json.loads((self.output / 'module.native.json').read_text())
        self.assertEqual(first['native_providers']['descriptor_symbols'], ['custom_storage'])
        self.assemble(source)
        repeated = json.loads((self.output / 'module.native.json').read_text())
        self.assertEqual(first['key'], repeated['key'])
        units = json.loads((self.output / '.native-cache' / 'build.json').read_text())['units']
        self.assertTrue(all(unit['reused'] for unit in units))
        # Foreign object identity invalidates the link receipt; generated native
        # units can still reuse their unchanged content-addressed objects.
        self.provider.write_text(PROVIDER + '\nuint64_t fixture_build_marker=1;\n')
        subprocess.run([CLANG, '-std=c11', '-fPIC', '-I', str(ROOT / 'runtime/c'), '-c', str(self.provider),
                        '-o', str(self.object)], check=True, capture_output=True, text=True)
        self.assemble(source)
        changed = json.loads((self.output / 'module.native.json').read_text())
        self.assertNotEqual(first['key'], changed['key'])
        self.assertNotEqual(first['foreign_objects'], changed['foreign_objects'])
        units = json.loads((self.output / '.native-cache' / 'build.json').read_text())['units']
        self.assertTrue(all(unit['reused'] for unit in units))

    def test_feature_free_emission_has_no_provider_artifacts(self):
        ir = self.compile('export extern "C" fn probe()->i32 {return 42} fn main(){assert_equal(probe(),42)}')
        emitted, _ = CBackend(ir).generate()
        self.assertNotIn('uni_provider_', emitted)
        self.assertNotIn('uni_allocator_provider_v1', emitted)
        self.assertNotIn('NativeAllocator', CBackend(ir).layout_manifest()['targets']['native64'])
