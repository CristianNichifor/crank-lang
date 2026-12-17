"""Pushed record literals of tiling scalars are stored into the element directly."""
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter

import test_arena_domains as helpers
from test_wasm_stable_views import copy_counts

PUSHES = '''import "base:mem"

pub error Error { include mem.ArenaError }

type Node { left: usize, right: usize }
type Padded { tag: u8, value: u32 }
fn bump(counter:mut usize)->usize {counter+=1 return counter}
fn fill(nodes:mut Buffer(Node),counter:mut usize)->Error!usize {
    try buffer.push(mut nodes,Node{left:bump(mut counter),right:bump(mut counter)*10})
    return nodes.len
}
fn padded(items:mut Buffer(Padded))->Error!u32 {
    try buffer.push(mut items,Padded{tag:3 as u8,value:9 as u32})
    return items[0].value+items[0].tag as u32
}
fn run()->Error!usize {
    mut heap = system_allocator()
    // Two nodes and their header take 48 bytes, so a third has no room.
    mut space=try arena(mut heap, 80)
    mut nodes=try buffer.reserve(Node,mut space,2)
    mut counter:usize=0
    let first=fill(mut nodes,mut counter) catch 100
    let second=fill(mut nodes,mut counter) catch 100
    let full=fill(mut nodes,mut counter) catch 100
    mut items=try buffer.reserve(Padded,mut heap,1)
    let p=padded(mut items) catch 0
    return nodes[0].left+nodes[0].right*10+nodes[1].left*1000+nodes[1].right*10000
        +(first+second*10+full)*1000000+counter*1000000000+(p as usize)*100000000000
}
export extern "C" fn probe()->usize {return run() catch 0}
'''


class PushLiteralTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def test_pushed_literals_agree_across_backends(self):
        # Operands run before the push is refused, as in the interpreter.
        expected = 1 + 20 * 10 + 3 * 1000 + 40 * 10000 + 121 * 1000000 + 6 * 1000000000 + 12 * 100000000000
        self.compare(PUSHES, expected)

    def test_tiling_literal_is_not_copied(self):
        ir = self.compile(PUSHES)
        counts = copy_counts(ir, ('fill', 'padded'))
        with patch.object(MemoryEmitter, 'scalar_record_fields', lambda *args: None):
            conservative = copy_counts(ir, ('fill', 'padded'))
        copies = {name: counts[name].get('memory.copy', 0) for name in counts}
        baseline = {name: conservative[name].get('memory.copy', 0) for name in conservative}
        self.assertEqual(copies['fill'], baseline['fill'] - 1)
        self.assertEqual(copies['padded'], baseline['padded'])


if __name__ == '__main__': unittest.main()
