"""Logical carve boundaries within a fixed two-page Wasm memory."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.backends.shared.resource_profile import verify_freestanding_wasm
from crank_lang.interpreter.runtime import Interpreter
import test_arena_domains as helpers


def backing(size):
    return f'[{size}]u8' + '{' + ','.join(['85'] * size) + '}'


def source(size, body, used, answer):
    return '''import "base:mem"
error Error { include mem.ArenaError, include mem.PopError }
fn allocation_error()->Error!void {fail Error.OutOfMemory}
fn reserve(a:mut Allocator,n:usize)->Error!void {
    let b=try buffer.reserve(u8,mut a,n) assert_equal(b.len,0) return
}
fn work()->Error!i32 {
    mut raw=BACKING
    if true {
        mut a=try arena_from_slice(mut raw)
        BODY
    }
    assert_equal(live_allocations(),0)
    mut i:usize=0 while i<SIZE {
        if i<USED {assert_equal(raw[i],0 as u8)}
        else {assert_equal(raw[i],85 as u8)}
        i+=1
    }
    return ANSWER
}
export extern "C" fn probe()->i32 {
    let result=work() catch -1 assert_equal(live_allocations(),0) return result
}
'''.replace('BACKING',backing(size)).replace('BODY',body).replace('SIZE',str(size)).replace('USED',str(used)).replace('ANSWER',str(answer))


class FixedRegionBoundaryTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    execute = helpers.ArenaDomainTests.execute

    def compare_fixed(self, program, expected):
        ir=self.compile(program)
        vm=Interpreter(ir,limit=2000000)
        for _ in range(3):
            self.assertEqual(vm.run('probe'),expected)
            self.assertEqual(vm.live,0)
        with tempfile.TemporaryDirectory() as temporary:
            output=Path(temporary)
            for engine in ('direct','clang'):
                destination=output/engine
                if engine=='direct':
                    build_direct(ir,destination,profile='freestanding',wasm_memory_pages=2)
                else:
                    build(ir,destination,target='wasm',optimize=False,
                          profile='freestanding',wasm_memory_pages=2)
                proof=verify_freestanding_wasm((destination/'module.wasm').read_bytes(),fixed_memory=True)
                self.assertEqual(proof['imports'],0)
                self.assertEqual(proof['memory_grow'],0)
                self.assertEqual((proof['initial_pages'],proof['max_pages']),(2,2))
                self.assertEqual(self.execute(destination,[('probe',[])]*3),
                                 [{'value':str(expected)}]*3)

    def test_exact_remaining_charge_succeeds_then_header_fails(self):
        # 96 - (16-byte header + 16-byte rounded payload) = 64.
        # A 48-byte payload then consumes exactly the remaining 64 bytes.
        self.compare_fixed(source(96,'''
            mut first=try buffer.reserve(u8,mut a,1)
            try buffer.push(mut first,73 as u8)
            assert_equal(arena_remaining(mut a),64)
            mut last=try buffer.reserve(u8,mut a,48)
            try buffer.push(mut last,74 as u8)
            assert_equal(arena_remaining(mut a),0)
            assert(reserve(mut a,0)==allocation_error())
            assert_equal(arena_remaining(mut a),0)
            assert_equal(live_allocations(),2)
            assert_equal(first[0],73 as u8) assert_equal(last[0],74 as u8)
        ''',96,47),47)

    def test_next_charge_one_above_remaining_leaves_tail_untouched(self):
        # 63 - 32 = 31 remains; the next one-byte payload needs 32,
        # exactly one byte more than this Arena's remaining budget.
        self.compare_fixed(source(63,'''
            mut first=try buffer.reserve(u8,mut a,1)
            try buffer.push(mut first,91 as u8)
            assert_equal(arena_remaining(mut a),31)
            assert(reserve(mut a,1)==allocation_error())
            assert_equal(arena_remaining(mut a),31)
            assert_equal(live_allocations(),1)
            assert_equal(first[0],91 as u8)
        ''',32,48),48)


if __name__=='__main__':
    unittest.main()
