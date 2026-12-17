"""Owning-key insertion, read-only lookup and recoverable failure cleanup."""
from pathlib import Path
import unittest
import test_arena_domains as helpers

ROOT=Path(__file__).resolve().parents[1]
POLICY='''import "core:text"
fn hash_key(key:ref text.Text)->u64 {return text.hash_readonly(key)%4}
fn same_key(a:ref text.Text,b:ref text.Text)->bool {return text.eq_readonly(a,b)}
keypolicy TextKey(text.Text){hash:hash_key,equal:same_key}
'''


def probe(body, extra=''):
    return POLICY+extra+'\nfn work()->ProgramError!i32 {\n'+body+'''\n}
export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
'''


class OwningKeyPolicies(unittest.TestCase):
    compile=helpers.ArenaDomainTests.compile
    compare=helpers.ArenaDomainTests.compare
    execute=helpers.ArenaDomainTests.execute
    reject=helpers.ArenaDomainTests.reject

    def test_text_collision_growth_duplicate_update_take_and_set(self):
        self.compare((ROOT/'examples/owning-key-policies.crk').read_text(),42)

    def test_failed_insert_consumes_offered_key_once_without_changing_map(self):
        self.compare(probe('''
            mut heap=system_allocator()
            mut a=try arena(mut heap,64)
            mut table=try keyed.new(text.Text,i32,TextKey,mut a,1)
            assert_equal(arena_remaining(mut a),0)
            let before=live_allocations()
            assert(keyed.add(text.Text,i32,TextKey,mut table,
                          try text.from_slice(mut heap,view([1]u8{65})),9)==allocation_error())
            assert_equal(live_allocations(),before)
            assert_equal(keyed.len(text.Text,i32,TextKey,table),0)
            assert_equal(arena_remaining(mut a),0)
            return 17
        ''','''
import "core:key_map" as keyed
import "base:mem"
pub error ProgramError { include keyed.Error, include text.Error, include mem.ArenaError }
fn allocation_error()->keyed.Error!void {fail keyed.Error.OutOfMemory}
'''),17)

    def test_fixed_region_owns_map_and_text_keys_with_readonly_lookup(self):
        raw='[512]u8{'+','.join(['85']*512)+'}'
        self.compare(probe('''
            mut raw=BACKING mut a=try arena_from_slice(mut raw)
            mut table=try key_map.new(text.Text,i32,TextKey,mut a,1)
            let key=try text.from_slice(mut a,view([1]u8{65}))
            try key_map.add(text.Text,i32,TextKey,mut table,move key,23)
            let query=try text.from_slice(mut a,view([1]u8{65}))
            assert(key_map.contains(text.Text,i32,TextKey,mut table,query))
            assert_equal(try key_map.take(text.Text,i32,TextKey,mut table,query),23)
            assert(!key_map.contains(text.Text,i32,TextKey,mut table,query))
            arena_reset(mut a)
            assert_equal(arena_remaining(mut a),512)
            return 23
        '''.replace('BACKING',raw),'''import "core:key_map"
import "base:mem"
error ProgramError { include key_map.Error, include text.Error, include mem.ArenaError }
'''),23)

    def test_local_key_arena_cannot_escape_through_returned_map(self):
        self.reject(POLICY+'''import "core:key_map"
import "base:mem"
error Error { include key_map.Error, include text.Error, include mem.ArenaError }
fn bad()->Error!key_map.Map(text.Text,i32,TextKey) {
    mut heap = system_allocator()
    mut a=try arena(mut heap, 128)
    mut table=try key_map.new(text.Text,i32,TextKey,mut heap,1)
    let key=try text.from_slice(mut a,view([1]u8{65}))
    try key_map.add(text.Text,i32,TextKey,mut table,move key,1)
    return move table
}
''')


if __name__=='__main__':unittest.main()
