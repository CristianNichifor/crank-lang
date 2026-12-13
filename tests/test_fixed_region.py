"""Fixed backing, exclusive loans, rollback and allocator-free Wasm checks."""
from pathlib import Path
import tempfile
import json
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build, native_call
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from tools.checks.conformance import checked
from crank_lang.backends.shared.resource_profile import prepare_freestanding, verify_freestanding_wasm
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter, RegionData
import test_arena_domains as helpers

ROOT = Path(__file__).resolve().parents[1]


def backing(size, byte=85):
    return f'[{size}]u8' + '{' + ','.join([str(byte)] * size) + '}'


def probe(body, extra=''):
    return extra + '\nfn work()->!i32 {\n' + body + '''\n}
export extern "C" fn probe()->i32 {let n=work() catch -1 assert_eq(live_allocations(),0) return n}
'''


def canaries(size, used):
    return f'''mut i:usize=0 while i<{size} {{
        if i<{used} {{assert_eq(raw[i],0 as u8)}} else {{assert_eq(raw[i],85 as u8)}}
        i+=1
    }}'''


class FixedRegionTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    reject = helpers.ArenaDomainTests.reject
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def compare_without_optimization(self, source, expected):
        # Large fixed literals plus nested generics exercise optimizer cost
        # independently; this case verifies storage semantics without that cost.
        ir=self.compile(source)
        vm=Interpreter(ir,limit=2000000)
        for _ in range(3):
            self.assertEqual(vm.run('probe'),expected)
            self.assertEqual(vm.live,0)
        with tempfile.TemporaryDirectory() as temporary:
            out=Path(temporary)
            build(ir,out/'native',target='native',optimize=False)
            for _ in range(3): self.assertEqual(native_call(out/'native','probe',[]),expected)
            build_direct(ir,out/'direct',wasm_memory_pages=4)
            build(ir,out/'clang',target='wasm',optimize=False,wasm_memory_pages=4)
            for engine in ('direct','clang'):
                self.assertEqual(self.execute(out/engine,[('probe',[])]*3),[{'value':str(expected)}]*3)

    def test_scalar_growth_scrubs_retired_slabs_and_preserves_tail(self):
        self.compare(probe(f'''
            mut raw={backing(128)}
            mut a=try arena_from_slice(mut raw)
            assert_eq(live_allocations(),0)
            mut b=try arena_reserve(mut a,i32,1)
            try buffer_push(mut b,42)
            try buffer_grow(mut b,2)
            assert_eq(live_allocations(),1)
            let answer=try buffer_pop(mut b)
            assert_eq(live_allocations(),0)
            assert_eq(arena_remaining(mut a),64)
            {canaries(128,64)}
            return answer
        '''), 42)

    def test_raw_backing_keeps_array_abi_after_arena_drop(self):
        extra=f"""fn first(bytes:[64]u8)->u8 {{return bytes[0]}}
            fn fill(bytes:mut [64]u8) {{bytes={backing(64,42)}}}
            fn identity_view(bytes:[]u8)->[]u8 {{return bytes}}
        """
        self.compare(probe(f"""
            mut raw={backing(64)} mut a=try arena_from_slice(mut raw)
            let b=try arena_reserve(mut a,u8,1) assert_eq(b.len,0)
            assert_eq(arena_remaining(mut a),32)
            let copy=raw assert_eq(first(copy),0 as u8)
            if true {{
                let alias=mut raw fill(mut alias)
                for mut byte in alias {{byte+=1}}
            }}
            let view=identity_view(raw) assert_eq(view[0],43 as u8)
            return first(raw) as i32
        """,extra),43)

    def test_boundary_budgets_zero_headers_and_empty_constructor(self):
        source = 'fn oom()->!void {return fail("allocation failed")}\n'
        source += 'fn invalid()->!void {return fail("invalid arena size")}\n'
        source += 'fn attempt(a:mut Arena,n:usize)->!void {let b=try arena_reserve(mut a,u8,n) return}\n'
        source += 'fn empty()->!void {mut raw=[0]u8{} mut a=try arena_from_slice(mut raw) return}\n'
        names = []
        for size, requested, used in [(1,0,0), (15,0,0), (16,0,16), (31,1,0), (32,1,32)]:
            name = f'case{size}'
            names.append(name)
            operation = f'try attempt(mut a,{requested})' if used else f'assert(attempt(mut a,{requested})==oom())'
            source += f'''fn {name}()->!void {{mut raw={backing(size)}
                mut a=try arena_from_slice(mut raw)
                assert_eq(arena_remaining(mut a),{size})
                {operation}
                assert_eq(arena_remaining(mut a),{size-used})
                {canaries(size,used)}
                return
            }}\n'''
        self.compare(probe('assert(empty()==invalid())\n' + '\n'.join(f'try {name}()' for name in names) + '\nreturn 19', source), 19)

    def test_nested_default_owner_and_bytebuf_reset_scrub(self):
        source = '''type Box {bytes:Buffer(u8)}
            fn detached()->!Buffer(u8) {
                mut raw=BACKING
                mut a=try arena_from_slice(mut raw)
                mut rows=try arena_reserve(mut a,Box,1)
                try buffer_push(mut rows,Box{bytes:try buffer_fill(1,9 as u8)})
                let Box{bytes:child}=try buffer_pop(mut rows)
                return move child
            }
        '''.replace('BACKING',backing(128))
        self.compare(probe(f'''
            let child=try detached() assert_eq(child[0],9 as u8)
            mut raw={backing(128)}
            mut a=try arena_from_slice(mut raw)
            mut bytes=try bytebuf_with_capacity_in(mut a,1)
            try bytebuf_append_slice(mut bytes,[3]u8{{65,66,67}}.view())
            let result=bytebuf_into_bytes(move bytes)
            assert_eq(result[2],67 as u8)
            arena_reset(mut a)
            assert_eq(arena_remaining(mut a),128)
            let empty=try arena_reserve(mut a,u8,0)
            assert_eq(buffer_capacity(empty),0)
            assert_eq(arena_remaining(mut a),112)
            {canaries(128,64)}
            return 29
        ''',source), 29)

    def test_hosted_nested_collections_share_fixed_region_storage(self):
        extra="""import core.map.{new_in,add_in,get,len}
            import core.owned_list.{with_capacity_in,push,pop}
            import core.set.{create_in,insert_in,has,size}
            import core.arena_text.{from_slice}
            import core.text.{into_bytes}
        """
        self.compare_without_optimization(probe(f"""
            mut raw={backing(1024)} mut a=try arena_from_slice(mut raw)
            mut table=try new_in(i32,mut a,1)
            mut key:u8=0 while key<3 {{
                try add_in(i32,mut a,mut table,[1]u8{{97+key}}.view(),key as i32)
                key+=1
            }}
            assert_eq(len(i32,mut table),3)
            assert_eq(try get(i32,mut table,[1]u8{{99}}.view()),2)
            mut list=try with_capacity_in(Buffer(u8),mut a,0)
            try push(Buffer(u8),mut list,try buffer_fill(1,11 as u8))
            let item=try pop(Buffer(u8),mut list) assert_eq(item[0],11 as u8)
            mut words=try create_in(mut a,1)
            assert(try insert_in(mut a,mut words,[1]u8{{120}}.view()))
            assert(has(mut words,[1]u8{{120}}.view())) assert_eq(size(mut words),1)
            let text=try from_slice(mut a,[2]u8{{65,66}}.view())
            let bytes=into_bytes(move text) assert_eq(bytes[1],66 as u8)
            let used=1024-arena_remaining(mut a)
            arena_reset(mut a)
            assert_eq(arena_remaining(mut a),1024)
            {canaries(1024,'used')}
            return 53
        """,extra),53)

    def test_loan_rejects_raw_access_escape_and_deferred_error_edges(self):
        raw=backing(128)
        bodies=[
            f'mut raw={raw} mut a=try arena_from_slice(mut raw) raw[0]=1 print(arena_remaining(mut a))',
            f'mut raw={raw} mut a=try arena_from_slice(mut raw) print(raw[0]) print(arena_remaining(mut a))',
            f'mut raw={raw} mut a=try arena_from_slice(mut raw) let v=raw.view() print(v[0]) print(arena_remaining(mut a))',
            f'mut raw={raw} let v=raw.view() mut a=try arena_from_slice(mut raw) print(v[0]) print(arena_remaining(mut a))',
            f'mut raw={raw} mut a=try arena_from_slice(mut raw) mut b=try arena_from_slice(mut raw) print(arena_remaining(mut a)) print(arena_remaining(mut b))',
            f'mut raw={raw} defer print(raw[0]) mut a=try arena_from_slice(mut raw) let b=try arena_reserve(mut a,u8,1) print(b.len)',
            f'mut raw={raw} defer print(raw.view()) mut a=try arena_from_slice(mut raw) if true {{let b=try arena_reserve(mut a,u8,1) print(b.len)}}',
            f'mut raw={raw} mut a=try arena_from_slice(mut raw) if true {{defer print(raw[0]) print(arena_remaining(mut a))}}',
        ]
        for body in bodies:
            with self.subTest(body=body[-100:]): self.reject(probe(body+'\nreturn 0'))
        for source in [
            'fn leak(raw:mut [64]u8)->!void {mut a=try arena_from_slice(mut raw) return}',
            'fn leak()->!Buffer(u8) {mut raw='+raw+' mut a=try arena_from_slice(mut raw) return arena_reserve(mut a,u8,1)}',
            'fn bad()->!void {let raw='+raw+' mut a=try arena_from_slice(mut raw) return}',
            'fn bad()->!void {mut raw='+raw+' let v=raw.view() mut a=try arena_from_slice(mut v) return}',
        ]:
            with self.subTest(source=source[:60]): self.reject(source, ('E172','E110'))

    def test_prior_defer_is_safe_after_actual_drops_and_on_early_exits(self):
        extra='fn later()->!void {return fail("later")}\nfn discard(value:!Buffer(u8)) {}\n'
        body=f'''mut raw={backing(64)}
            defer assert_eq(raw[0],0 as u8)
            mut a=try arena_from_slice(mut raw)
            // The callee consumes either variant, so no propagation edge executes
            // the caller's defer while the backing loan is still active.
            discard(arena_reserve(mut a,u8,1))
            try later()
            return 0'''
        # The error is expected and all cleanup must precede the adapter's live0.
        source=extra+'\nfn work()->!i32 {\n'+body+'''\n}
            export extern "C" fn probe()->i32 {let n=work() catch 31 assert_eq(live_allocations(),0) return n}
        '''
        self.compare(source,31)
        source=probe(f'''
            mut raw={backing(64)}
            mut i:i32=0
            while i<2 {{
                mut a=try arena_from_slice(mut raw)
                let b=try arena_reserve(mut a,u8,0)
                assert_eq(buffer_capacity(b),0)
                i+=1
                if i==1 {{continue}}
                break
            }}
            assert_eq(raw[0],0 as u8)
            return 37
        ''')
        self.compare(source,37)

    def test_freestanding_both_wasm_emitters_have_fixed_memory_and_no_host_allocator(self):
        source=probe(f"""
            mut raw={backing(128)} mut a=try arena_from_slice(mut raw)
            mut b=try arena_reserve(mut a,i32,1) try buffer_push(mut b,43)
            try buffer_grow(mut b,2) let value=try buffer_pop(mut b)
            assert_eq(arena_remaining(mut a),64)
            {canaries(128,64)}
            return value
        """)
        ir=self.compile(source)
        with tempfile.TemporaryDirectory() as temporary:
            for engine in ('direct','clang'):
                with self.subTest(engine=engine):
                    out=Path(temporary)/engine
                    if engine=='direct': build_direct(ir,out,profile='freestanding')
                    else: build(ir,out,target='wasm',optimize=True,profile='freestanding')
                    proof=verify_freestanding_wasm((out/'module.wasm').read_bytes(),fixed_memory=True)
                    self.assertEqual(proof['imports'],0)
                    self.assertEqual(proof['memory_grow'],0)
                    self.assertEqual(proof['initial_pages'],proof['max_pages'])
                    evidence=json.loads((out/'module.profile.json').read_text())['wasm']
                    self.assertTrue(evidence['region_allocator'])
                    self.assertFalse(evidence['hosted_allocator'])
                    self.assertEqual(self.execute(out,[('probe',[])]*3),[{'value':'43'}]*3)

    def test_nested_collections_are_fixed_only_in_both_freestanding_emitters(self):
        source=(ROOT/'tests/support/fixed-region-collections.crk').read_text()
        self.compare_without_optimization(source,53)
        ir=self.compile(source)
        with tempfile.TemporaryDirectory() as temporary:
            for engine in ('direct','clang'):
                out=Path(temporary)/engine
                if engine=='direct': build_direct(ir,out,profile='freestanding',wasm_memory_pages=4)
                else: build(ir,out,target='wasm',optimize=False,profile='freestanding',wasm_memory_pages=4)
                proof=verify_freestanding_wasm((out/'module.wasm').read_bytes(),fixed_memory=True)
                self.assertEqual((proof['imports'],proof['memory_grow']),(0,0))
                self.assertEqual(proof['initial_pages'],proof['max_pages'])
                self.assertEqual(self.execute(out,[('probe',[])]*3),[{'value':'53'}]*3)

    def test_freestanding_rejects_hosted_default_and_unproved_storage(self):
        prefix=f'mut raw={backing(256)} mut a=try arena_from_slice(mut raw) '
        cases=[
            probe(prefix+'let b=try buffer_reserve(u8,1) print(b.len) return 0'),
            probe(prefix+'mut b=try arena(64) return arena_remaining(mut b) as i32'),
            probe(prefix+'let b=try arena_reserve(mut a,u8,1) let c=try clone(b) return c.len as i32'),
        ]
        for source in cases:
            with self.subTest(source=source[-130:]):
                ir=self.compile(source)
                with self.assertRaises(Fault) as caught: prepare_freestanding(ir)
                self.assertEqual(caught.exception.diagnostic.code,'P001')

    def test_interpreter_failed_growth_never_dirties_uncarved_tail(self):
        for bytebuf in (False,True):
            with self.subTest(bytebuf=bytebuf):
                if bytebuf:
                    setup='''mut b=try bytebuf_with_capacity_in(mut a,2)
                        try bytebuf_append_slice(mut b,[2]u8{7,8}.view())
                        assert(bytebuf_append_slice(mut b,[1]u8{9}.view())==oom())
                        assert_eq(bytebuf_len(b),2)
                        let bytes=bytebuf_into_bytes(move b)
                        assert_eq(bytes[0],7 as u8) assert_eq(bytes[1],8 as u8)'''
                else:
                    setup='''mut b=try arena_reserve(mut a,u8,2)
                        try buffer_push(mut b,7 as u8) try buffer_push(mut b,8 as u8)
                        assert(buffer_grow(mut b,4)==oom())
                        assert_eq(buffer_capacity(b),2)
                        assert_eq(b[0],7 as u8) assert_eq(b[1],8 as u8)'''
                source=probe(f'''mut raw={backing(128)} mut a=try arena_from_slice(mut raw)
                    {setup}
                    assert_eq(arena_remaining(mut a),96)
                    {canaries(128,32)}
                    return 41''','fn oom()->!void {return fail("allocation failed")}')
                ir=self.compile(source)
                original=RegionData.__setitem__
                failures=[]
                def injected(storage,index,value):
                    if not storage.published and index==1:
                        failures.append(index)
                        raise MemoryError('injected partial payload preparation')
                    return original(storage,index,value)
                vm=Interpreter(ir)
                with patch.object(RegionData,'__setitem__',injected):
                    self.assertEqual(vm.run('probe'),41)
                self.assertEqual(vm.live,0)
                self.assertGreaterEqual(len(failures),2 if bytebuf else 1)


if __name__=='__main__': unittest.main()
