"""Owning-key insertion, read-only lookup and recoverable failure cleanup."""
from pathlib import Path
import unittest
import test_arena_domains as helpers

ROOT=Path(__file__).resolve().parents[1]
POLICY='''import core.text.{Text,hash_readonly,eq_readonly}
fn hash_key(key:ref Text)->u64 {return hash_readonly(key)%4}
fn same_key(a:ref Text,b:ref Text)->bool {return eq_readonly(a,b)}
keypolicy TextKey(Text){hash:hash_key,equal:same_key}
'''


def probe(body, extra=''):
    return POLICY+extra+'\nfn work()->!i32 {\n'+body+'''\n}
export extern "C" fn probe()->i32 {let n=work() catch -1 assert_eq(live_allocations(),0) return n}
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
            mut a=try arena(64)
            mut table=try new_in(Text,i32,TextKey,mut a,1)
            assert_eq(arena_remaining(mut a),0)
            let before=live_allocations()
            assert(add_in(Text,i32,TextKey,mut a,mut table,
                          try from_slice([1]u8{65}.view()),9)==allocation_error())
            assert_eq(live_allocations(),before)
            assert_eq(len(Text,i32,TextKey,mut table),0)
            assert_eq(arena_remaining(mut a),0)
            return 17
        ''','''import core.key_map.{new_in,add_in,len}
import core.text.{from_slice}
import "core:key_map" as keyed
fn allocation_error()->keyed.Error!void {return fail(keyed.Error.OutOfMemory)}
'''),17)

    def test_fixed_region_owns_map_and_text_keys_with_readonly_lookup(self):
        raw='[512]u8{'+','.join(['85']*512)+'}'
        self.compare(probe('''
            mut raw=BACKING mut a=try arena_from_slice(mut raw)
            mut table=try new_in(Text,i32,TextKey,mut a,1)
            let key=try from_slice(mut a,[1]u8{65}.view())
            try add_in(Text,i32,TextKey,mut a,mut table,move key,23)
            let query=try from_slice(mut a,[1]u8{65}.view())
            assert(contains(Text,i32,TextKey,mut table,query))
            assert_eq(try take(Text,i32,TextKey,mut table,query),23)
            assert(!contains(Text,i32,TextKey,mut table,query))
            arena_reset(mut a)
            assert_eq(arena_remaining(mut a),512)
            return 23
        '''.replace('BACKING',raw),'''import core.key_map.{new_in,add_in,contains,take}
import core.arena_text.{from_slice}
'''),23)

    def test_local_key_arena_cannot_escape_through_returned_map(self):
        self.reject(POLICY+'''import core.key_map.{Map,new,add}
import core.arena_text.{from_slice}
fn bad()->!Map(Text,i32,TextKey) {
    mut a=try arena(128)
    mut table=try new(Text,i32,TextKey,1)
    let key=try from_slice(mut a,[1]u8{65}.view())
    try add(Text,i32,TextKey,mut table,move key,1)
    return move table
}
''')


if __name__=='__main__':unittest.main()
