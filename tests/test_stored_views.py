"""Stored views slice 1 (docs/STORED-VIEWS.md): mutable subslices and
view-carrying records, compared across the four backends."""
import unittest

import test_arena_domains as helpers

SUBSLICE = '''
fn put_digits(out: mut []u8, value: u32) -> usize {
    mut v = value
    mut n: usize = 0
    mut tmp = [10]u8 {0, 0, 0, 0, 0, 0, 0, 0, 0, 0}
    while v > 0 or n == 0 {
        tmp[n] = (48 + v % 10) as u8
        v = v / 10
        n += 1
    }
    mut i: usize = 0
    while i < n {
        out[i] = tmp[n - 1 - i]
        i += 1
    }
    return n
}

export fn probe() -> usize {
    mut buf = [8]u8 {0, 0, 0, 0, 0, 0, 0, 0}
    mut at: usize = 1
    at += put_digits(mut buf[at..], 42)
    at += put_digits(mut buf[at..6], 7)
    return at * 1000000 + (buf[1] as usize) * 10000 + (buf[2] as usize) * 100 + buf[3] as usize
}
'''


class StoredViewTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def test_mutable_subslice_writes_through(self):
        self.compare(SUBSLICE, 4525055)


if __name__ == '__main__': unittest.main()
