"""Writes through owning buffer elements and owning field replacement, on four engines."""
import unittest

import test_arena_domains as helpers

ELEMENT_FIELDS = '''
type Inner { x: i32, y: i32 }
type Row { id: i32, inner: Inner, bytes: Buffer(u8) }
fn bump(rows: mut Buffer(Row)) { rows[1].inner.x=rows[1].inner.x+40 rows[0].id+=3 }
fn run()->!i32 {
    mut rows=try buffer_reserve(Row,2)
    try buffer_push(mut rows,Row{id:1,inner:Inner{x:2,y:3},bytes:try buffer_reserve(u8,1)})
    try buffer_push(mut rows,Row{id:4,inner:Inner{x:5,y:6},bytes:try buffer_reserve(u8,1)})
    rows[0].inner=Inner{x:7,y:8}
    rows[1].id=9
    bump(mut rows)
    try buffer_push(mut rows[0].bytes, 3)
    return rows[0].id*1000+rows[0].inner.x*100+rows[1].inner.x+rows[1].id*10000+(rows[0].bytes.len as i32)*100000
}
export fn probe()->i32 {return run() catch 0}
'''


class OwnedElementTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute
    reject = helpers.ArenaDomainTests.reject

    def test_plain_fields_of_owning_elements_are_written_in_place(self):
        self.compare(ELEMENT_FIELDS, 4 * 1000 + 700 + 45 + 90000 + 100000)

    def test_owning_parts_of_elements_stay_read_only(self):
        types = 'type Row { id: i32, bytes: Buffer(u8) }\n'
        for function in (
                'fn f(rows: ref Buffer(Row)) { rows[0].id=1 }',
                'fn f(rows: mut Buffer(Row))->!void { rows[0].bytes=try buffer_reserve(u8,1) }',
                'fn f(rows: mut Buffer(Row)) { for r in rows { r.id=1 } }'):
            with self.subTest(function=function):
                self.reject(types + function, ('E110', 'E160', 'E122'))


if __name__ == '__main__':
    unittest.main()
