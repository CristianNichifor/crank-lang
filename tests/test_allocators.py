"""Explicit borrowed allocator authority and provider lifetime checks."""
from pathlib import Path
import tempfile
import unittest
from crank_lang.backends.c.backend import build
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault
from crank_lang.backends.shared.resource_profile import prepare_freestanding, verify_freestanding_wasm
import test_arena_domains as helpers
from test_fixed_region import backing,canaries,probe

class AllocatorTests(unittest.TestCase):
    compile=helpers.ArenaDomainTests.compile
    reject=helpers.ArenaDomainTests.reject
    compare=helpers.ArenaDomainTests.compare
    execute=helpers.ArenaDomainTests.execute

    def test_one_forwarded_helper_accepts_three_providers(self):
        extra='''fn storage(comptime T:Type,p:mut Allocator,n:usize)->Error!Buffer(T) {return try buffer.reserve(T,mut p,n)}
        fn use(p:mut Allocator)->Error!i32 {
            mut b=try storage(u8,mut p,0) assert_equal(buffer.capacity(b),0)
            try buffer.grow(mut b,1) try buffer.push(mut b,43 as u8)
            return (try buffer.pop(mut b)) as i32
        }'''
        self.compare(probe(f'''
            mut heap=system_allocator() assert_equal(live_allocations(),0)
            assert_equal(try use(mut heap),43) assert_equal(live_allocations(),0)
            mut arena=try arena(mut heap,256) assert_equal(try use(mut arena),43)
            assert_equal(arena_remaining(mut arena),208)
            mut raw={backing(128)} mut fixed=try arena_from_slice(mut raw)
            assert_equal(try use(mut fixed),43) assert_equal(arena_remaining(mut fixed),80)
            {canaries(128,48)} return 43''',extra),43)

    def test_reserve_returned_from_the_caller_result(self):
        # filled's binding lives in its caller's result: a push failure must
        # still release it, and a success must survive the return.
        extra='''fn filled(p:mut Allocator,n:usize,more:usize)->Error!Buffer(u8) {
            mut b=try buffer.reserve(u8,mut p,n)
            mut i:usize=0
            while i<n+more {
                try buffer.push(mut b,(i+5) as u8)
                i+=1
            }
            return move b
        }
        fn full(p:mut Allocator)->Error!i32 {
            mut b=try filled(mut p,3,0) assert_equal(b.len,3)
            return (try buffer.pop(mut b)) as i32
        }
        fn overflow(p:mut Allocator)->Error!i32 {
            // Two bytes and their header take 32, so the third has no room.
            mut heap = system_allocator()
            mut tight=try arena(mut heap, 48)
            let b=filled(mut tight,2,1) catch try buffer.reserve(u8,mut tight,0)
            return b.len as i32
        }'''
        self.compare(probe('''
            mut heap=system_allocator()
            assert_equal(try full(mut heap),7) assert_equal(live_allocations(),0)
            assert_equal(try overflow(mut heap),0) assert_equal(live_allocations(),0)
            mut a=try arena(mut heap,128) assert_equal(try full(mut a),7)
            return 31''',extra),31)

    def test_byte_builder_empty_transfer_and_origin_growth(self):
        extra='''fn empty(p:mut Allocator)->Error!Buffer(u8) {
            let b=try byte_builder.with_capacity(mut p,0) return byte_builder.into_bytes(move b)
        }
        fn change(other:mut Allocator,b:mut Buffer(u8))->Error!void {
            let temporary=try buffer.reserve(u8,mut other,0)
            assert_equal(buffer.capacity(temporary),0) try buffer.grow(mut b,1) return
        }'''
        self.compare(probe('''
            mut heap=system_allocator() let ordinary=try empty(mut heap) assert_equal(ordinary.len,0)
            assert_equal(live_allocations(),0) mut first=try arena(mut heap,128) mut second=try arena(mut heap,128)
            mut b=try empty(mut first) assert_equal(arena_remaining(mut first),112)
            try change(mut second,mut b) assert_equal(buffer.capacity(b),1)
            assert_equal(arena_remaining(mut first),80) assert_equal(arena_remaining(mut second),112)
            return 17''',extra),17)

    def test_recursive_forwarding_and_system_owner_escape(self):
        extra='''fn left(p:mut Allocator,n:i32)->Error!Buffer(u8) {
            if n==0 {return try buffer.reserve(u8,mut p,1)} return right(mut p,n-1)
        }
        fn right(p:mut Allocator,n:i32)->Error!Buffer(u8) {return left(mut p,n)}
        fn owned()->Error!Buffer(u8) {mut heap=system_allocator() return left(mut heap,3)}'''
        source=probe('''let value=try owned() assert_equal(buffer.capacity(value),1)
            mut heap=system_allocator() mut a=try arena(mut heap,128) let rooted=try left(mut a,3)
            assert_equal(buffer.capacity(rooted),1) assert_equal(arena_remaining(mut a),96) return 23''',extra)
        self.compare(source,23)
        ir=self.compile(source)
        self.assertIn({'kind':'allocator','index':0},ir.functions['left'].attrs['allocator_effects']['allocates_from'])
        self.assertIn({'kind':'system','index':0},ir.functions['owned'].attrs['allocator_effects']['allocates_from'])

    def test_authorities_cannot_escape_be_forged_or_deferred(self):
        sources=[
            'fn bad(p:Allocator) {}', 'fn bad()->SystemAllocator {return system_allocator()}',
            'type Box {p:Allocator}', 'type Box {p:SystemAllocator}',
            'type Tag(comptime T:Type){code:i32} fn bad(){let x=Tag(Allocator){code:0}}',
            'fn dead(comptime T:Type){} fn bad(){dead(SystemAllocator)}',
            'fn bad(){mut a=system_allocator() let b=a}',
            'fn bad(){mut a=system_allocator() let n=a as u64}',
            'fn bad(){mut p:Allocator=system_allocator()}',
            'fn noop(p:mut Allocator){} fn bad(){mut a=system_allocator() defer noop(mut a)}',
            'import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\nfn alloc(p:mut Allocator)->Error!Buffer(u8){return try buffer.reserve(u8,mut p,1)} '
            'fn leak()->Error!Buffer(u8){ mut heap = system_allocator() mut a=try arena(mut heap, 64) return alloc(mut a)}',
            'import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\nfn alloc(p:mut Allocator)->Error!Buffer(u8){return try buffer.reserve(u8,mut p,1)} '
            'fn bad()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 64) let b=try alloc(mut a) arena_reset(mut a) print(b.len) return}',
        ]
        for source in sources:
            with self.subTest(source=source[:90]): self.reject(source,('E172','E103','E130','E122'))

    def test_fixed_only_authority_freestanding_and_system_rejection(self):
        extra='fn allocate(p:mut Allocator)->Error!Buffer(u8) {return try buffer.reserve(u8,mut p,1)}'
        source=probe(f'''mut raw={backing(64)} mut a=try arena_from_slice(mut raw)
            let b=try allocate(mut a) assert_equal(buffer.capacity(b),1)
            assert_equal(arena_remaining(mut a),32)
            {canaries(64,32)} return 29''',extra)
        ir=self.compile(source)
        with tempfile.TemporaryDirectory() as temporary:
            for engine in ('direct','clang'):
                out=Path(temporary)/engine
                if engine=='direct': build_direct(ir,out,profile='freestanding')
                else: build(ir,out,target='wasm',optimize=True,profile='freestanding')
                proof=verify_freestanding_wasm((out/'module.wasm').read_bytes(),fixed_memory=True)
                self.assertEqual((proof['imports'],proof['memory_grow']),(0,0))
                self.assertEqual(self.execute(out,[('probe',[])]*3),[{'value':'29'}]*3)
        mixed=source.replace('let b=try allocate(mut a)','mut heap=system_allocator() let b=try allocate(mut heap)')
        with self.assertRaises(Fault) as caught: prepare_freestanding(self.compile(mixed))
        self.assertEqual(caught.exception.diagnostic.code,'P001')

    def test_cross_authority_list_and_map_extractions(self):
        extra='''import "core:owned_list"
        import "core:map"
        fn child(p:mut Allocator)->Error!Buffer(u8) {
            mut b=try buffer.reserve(u8,mut p,1) try buffer.push(mut b,7 as u8) return move b
        }
        '''
        for container in ('list','map'):
            if container=='list':
                create='mut c=try owned_list.with_capacity(Buffer(u8),mut local,0)'
                put='try owned_list.push(Buffer(u8),mut c,try child(mut source))'
                get='return try owned_list.pop(Buffer(u8),mut c)'
            else:
                create='mut c=try map.new(Buffer(u8),mut local,1)'
                put='try map.add(Buffer(u8),mut c,[1]u8{97},try child(mut source))'
                get='return try map.take(Buffer(u8),mut c,[1]u8{97})'
            extra+=f'''fn fixed_{container}(source:mut Allocator)->Error!Buffer(u8) {{
                mut raw={backing(512)} mut local=try arena_from_slice(mut raw)
                {create} {put} {get}
            }}
            fn hosted_{container}(source:mut Allocator)->Error!Buffer(u8) {{
                mut heap=system_allocator() mut local=try arena(mut heap,1024) {create} {put} {get}
            }}\n'''
        self.compare(probe(f'''
            mut heap=system_allocator() mut host=try arena(mut heap,256)
            let a=try fixed_list(mut host) assert_equal(a[0],7 as u8)
            let b=try fixed_map(mut host) assert_equal(b[0],7 as u8)
            assert_equal(arena_remaining(mut host),192)
            mut raw={backing(128)} mut fixed=try arena_from_slice(mut raw)
            let c=try hosted_list(mut fixed) assert_equal(c[0],7 as u8)
            let d=try hosted_map(mut fixed) assert_equal(d[0],7 as u8)
            assert_equal(arena_remaining(mut fixed),64)
            {canaries(128,64)} return 61''',extra,errors=', include map.Error'),61)

    def test_fixed_oom_preserves_stored_child_and_releases_offered_owner(self):
        extra='''import "core:map"
        fn oom()->map.Error!void {fail map.Error.OutOfMemory}
        fn insert(p:mut Allocator,m:mut map.Map(Buffer(u8)),value:Buffer(u8))->map.Error!void {
            return map.add(Buffer(u8),mut m,[1]u8{98},move value)
        }'''
        self.compare(probe(f'''
            mut heap=system_allocator()
            mut raw={backing(512)} mut fixed=try arena_from_slice(mut raw)
            mut m=try map.new(Buffer(u8),mut fixed,1)
            mut full=[4]u8{{97,99,100,101}}
            for i in 0..4 {{try map.add(Buffer(u8),mut m,full[i..i+1],try buffer.fill(mut heap, 1,7 as u8))}}
            let filler=try buffer.reserve(u8,mut fixed,160)
            assert_equal(buffer.capacity(filler),160)
            assert_equal(arena_remaining(mut fixed),16)
            let before=live_allocations()
            let offered=try buffer.fill(mut heap, 1,9 as u8)
            assert(insert(mut fixed,mut m,move offered)==oom())
            assert_equal(live_allocations(),before)
            assert_equal(map.len(Buffer(u8),m),4)
            let existing=try map.take(Buffer(u8),mut m,[1]u8{{97}})
            assert_equal(map.len(Buffer(u8),m),3) assert_equal(existing[0],7 as u8)
            assert_equal(live_allocations(),0)
            assert_equal(arena_remaining(mut fixed),16)
            {canaries(512,496)} return 67''',extra,errors=', include map.Error'),67)

    # Four 4-byte keys fill the 16-byte key slab, and nothing is left to grow it.
    FULL_KEYS='''import "core:map"
        fn oom()->map.Error!void {fail map.Error.OutOfMemory}
        fn holds(m:mut map.Map(i32),keys:[]u8,first:i32)->bool {
            if map.len(m)!=keys.len/4 {return false}
            for i in 0..keys.len/4 {
                let key=keys[i*4..i*4+4]
                let value:i32=map.get(m,key) catch {return false}
                if value!=first+i as i32 {return false}
                if (map.get_key_ref(m,key) catch return false)!=key {return false}
            }
            return true
        }
        fn fill(m:mut map.Map(i32),keys:[]u8)->map.Error!void {
            for i in 0..4 {try map.add(mut m,keys[i*4..i*4+4],i as i32)}
        }
        fn refused(m:mut map.Map(i32))->map.Error!void {
            assert(holds(mut m,"aaaabbbbccccdddd",0))
            assert_equal(try map.take(mut m,"aaaa"),0)
            // The four removed bytes are not enough for eight, and are for four.
            assert(map.add(mut m,"too long",9)==oom())
            assert(!map.contains(mut m,"too long") and !map.contains(mut m,"aaaa"))
            assert(holds(mut m,"bbbbccccdddd",1))
            try map.add(mut m,"eeee",4)
            assert(holds(mut m,"bbbbccccddddeeee",1))
            // Less than half of the slab is removed, so only the refused growth compacts.
            assert_equal(try map.take(mut m,"cccc"),2)
            try map.add(mut m,"ffff",2)
            assert(holds(mut m,"bbbbffffddddeeee",1))
            // The second refusal finds no removed byte left.
            assert_equal(try map.take(mut m,"eeee"),4)
            for _round in 0..2 {
                assert(map.add(mut m,"fiver",9)==oom())
                assert(holds(mut m,"bbbbffffdddd",1))
            }
            try map.add(mut m,"gggg",4)
            assert(holds(mut m,"bbbbffffddddgggg",1))
        }'''

    def test_refused_key_growth_reuses_removed_bytes_in_arenas(self):
        for name,arena in (('arena','mut heap=system_allocator() mut a=try arena(mut heap,512)'),
                           ('fixed',f'mut raw={backing(512)} mut a=try arena_from_slice(mut raw)')):
            with self.subTest(provider=name):
                self.compare(probe(f'''
                    {arena}
                    mut m=try map.new(i32,mut a,4)
                    try fill(mut m,"aaaabbbbccccdddd")
                    let rest=arena_remaining(mut a)-16
                    let filler=try buffer.reserve(u8,mut a,rest)
                    assert_equal(arena_remaining(mut a),0)
                    try refused(mut m)
                    return 71''',self.FULL_KEYS,errors=', include map.Error'),71)

    def test_refused_key_growth_reuses_removed_bytes_at_the_memory_limit(self):
        ir=self.compile(probe('''
            mut heap=system_allocator()
            mut hogs=try buffer.reserve(Hog, mut heap,4096)
            mut m=try map.new(i32,mut heap,4)
            try fill(mut m,"aaaabbbbccccdddd")
            for size in [2]usize {1024,16} {
                while hogs.len<4096 {
                    let bytes=buffer.reserve(u8, mut heap,size) catch break
                    buffer.push(mut hogs,Hog {bytes:move bytes}) catch break
                }
            }
            try refused(mut m)
            assert(hogs.len<4096) // Read last: the blocks stay allocated until here.
            return 72''',self.FULL_KEYS+'\ntype Hog {bytes:Buffer(u8)}',errors=', include map.Error'))
        with tempfile.TemporaryDirectory() as temporary:
            out=Path(temporary)
            build_direct(ir,out/'direct',wasm_memory_pages=3)
            build(ir,out/'clang',target='wasm',optimize=True,wasm_memory_pages=3)
            for engine in ('direct','clang'):
                with self.subTest(engine=engine):
                    self.assertEqual(self.execute(out/engine,[('probe',[])]*2),[{'value':'72'}]*2)

    def test_cross_authority_store_order_is_checked_at_caller(self):
        self.reject('''import "core:owned_list"
            import "base:mem"
            error Error { include mem.Error, include mem.ArenaError }
            fn child(p:mut Allocator)->Error!Buffer(u8) {return try buffer.reserve(u8,mut p,1)}
            fn bad()->Error!void {mut heap=system_allocator()
                mut list=try owned_list.with_capacity(Buffer(u8),mut heap,1)
                mut a=try arena(mut heap, 64) try owned_list.push(Buffer(u8),mut list,try child(mut a))
                print(list.storage.len) return}''')
