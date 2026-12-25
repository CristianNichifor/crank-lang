"""Model observable destruction, transfer and failed construction independently of the VM."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from tools.checks import fuzz_differential as fuzz
from tools.checks.conformance import checked


PRELUDE = '''import "base:cleanup"
import "base:mem"
import "core:pool"

error Error { include mem.Error, include mem.ArenaError, include pool.Error }
type Token { bytes: Buffer(u8) }
impl cleanup.Cleanup for Token {
    fn cleanup(self: mut Token) { print("drop", self.bytes[0]) }
}
fn token(space: mut Allocator, n: u8) -> mem.Error!Token {
    mut bytes = try buffer(u8, mut space, 1)
    bytes[0] = n
    return Token { bytes: move bytes }
}
'''

CONSTRUCTION = '''
type Batch { items: [3]Token, tail: Token }
fn exit_count() { print("exit", live_allocations()) }
fn construct(space: mut Arena) -> mem.Error!void {
    defer exit_count()
    let first = try token(mut space, 1)
    let batch = Batch {
        items: [3]Token { move first, try token(mut space, 2), try token(mut space, 3) },
        tail: try token(mut space, 4)
    }
    print("ok", batch.tail.bytes[0])
}
fn budget(n: usize) -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, n)
    construct(mut space) catch print("oom")
    print("left", arena_remaining(mut space))
    arena_reset(mut space)
    print("reset", arena_remaining(mut space))
}
'''


def construction_trace():
    calls, expected = [], []
    # Each one-byte carve takes 16 bytes for the header and 16 for the payload.
    for count in range(5):
        budget = 32 * count + 16
        calls.append(f'    try budget({budget})')
        if count == 4:
            expected.append('ok 4')
        # Pending operands unwind newest first. Once all array elements exist
        # the single array owner cleans them in increasing index order.
        order = list(range(count, 0, -1)) if count < 3 else [1, 2, 3]
        if count == 4:
            order.insert(0, 4)
        expected.extend(f'drop {n}' for n in order)
        expected.append('exit 1')  # Just the arena remains before the defer.
        if count < 4:
            expected.append('oom')
        expected.extend(['left 16', f'reset {budget}'])
    return '\n'.join(calls), expected


def pool_trace():
    """Track logical handles separately from the dense order used only at teardown."""
    lines = ['fn transfers(space: mut Arena) -> Error!void {', '    mut heap = system_allocator()']
    expected, owners, dense = [], {}, {'a': [], 'b': []}
    for name in dense:
        lines.append(f'    mut {name} = try pool.new(Token, mut heap)')

    def insert(name, value, expr):
        handle = f'h{len(owners)}'
        lines.append(f'    let {handle} = try pool.insert(mut {name}, {expr})')
        owners[handle] = (name, value)
        dense[name].append(handle)
        return handle

    def transfer(handle, target):
        source, value = owners[handle]
        owners[handle] = (None, value)
        entries = dense[source]
        entries[entries.index(handle)] = entries[-1]
        entries.pop()
        return insert(target, value, f'try pool.remove(mut {source}, {handle})')

    def replace(name, handle, value):
        source, old = owners[handle]
        call = f'pool.replace(mut {name}, {handle}, try token(mut space, {value}))'
        if name == source:
            lines.append(f'    try {call}')
            expected.append(f'drop {old}')
            owners[handle] = (name, value)
        else:
            lines.append(f'    assert(replace_invalid(mut {name}, {handle}, try token(mut space, {value})) == missing())')
            expected.append(f'drop {value}')

    def verify():
        for name, entries in dense.items():
            lines.append(f'    assert_equal(pool.len({name}), {len(entries)})')
            for handle, (source, value) in owners.items():
                if name == source:
                    lines.append(f'    assert_equal((try pool.get({name}, {handle})).bytes[0], {value})')
                else:
                    lines.append(f'    assert(!pool.contains({name}, {handle}))')

    first, second, third = [insert('a', n, f'try token(mut space, {n})') for n in range(1, 4)]
    moved = transfer(first, 'b')
    replace('a', first, 4)
    replace('a', moved, 5)
    verify()
    returned = transfer(moved, 'a')
    replace('a', third, 6)
    replace('a', first, 7)
    transfer(second, 'b')
    verify()
    transfer(returned, 'b')
    verify()
    # Simultaneous last uses end both pools in reverse declaration order.
    lines.extend(['    assert_equal(pool.len(a) + pool.len(b), 3)', '}'])
    for entries in reversed(list(dense.values())):
        expected.extend(f'drop {owners[handle][1]}' for handle in entries)
    return '\n'.join(lines), expected


POOL_HELPERS = '''
fn offer(p: mut pool.Pool(Token), n: u8) -> pool.Error!void {
    mut heap = system_allocator()
    let h = try pool.insert(mut p, try token(mut heap, n))
}
fn oom() -> pool.Error!void { fail pool.Error.OutOfMemory }
fn pressure(limit: usize) -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, limit)
    mut p = try pool.new(Token, mut space)
    // Refuse the new slot or its dense item. A retry may reuse capacity.
    assert(offer(mut p, 8) == oom())
    assert_equal(pool.len(p), 0)
    assert(offer(mut p, 9) == oom())
    assert_equal(pool.len(p), 0)
    print("live", live_allocations())
    arena_reset(mut space)
}
fn missing() -> pool.Error!void { fail pool.Error.InvalidHandle }
fn replace_invalid(p: mut pool.Pool(Token), h: pool.Handle, t: Token) -> pool.Error!void {
    let old = try pool.replace(mut p, h, move t)
}
'''


class OwnerTransferTests(unittest.TestCase):
    def test_partial_construction_and_pool_transfers(self):
        calls, construction = construction_trace()
        transfers, drops = pool_trace()
        source = PRELUDE + CONSTRUCTION + POOL_HELPERS + transfers + '''
fn main() -> Error!void {
''' + calls + '''
    mut heap = system_allocator()
    try pressure(32)
    try pressure(80)
    mut space = try arena(mut heap, 256)
    try transfers(mut space)
    print("live", live_allocations())
    arena_reset(mut space)
}
'''
        pressure = ['drop 8', 'drop 9', 'live 1'] * 2
        self.compare(source, construction + pressure + drops + ['live 1'])

    def compare(self, source, expected):
        for release in (False, True):
            with tempfile.TemporaryDirectory() as work:
                results = fuzz.execute(source, work, release=release)
            for backend, result in results.items():
                with self.subTest(backend=backend, release=release):
                    self.assertEqual(result['status'], 'exit:0', result)
                    self.assertEqual(result['output'].decode().splitlines(), expected)

    def test_extracted_owner_rejects_reset_and_partial_moves(self):
        source = PRELUDE + '''
fn main() -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 64)
    mut p = try pool.new(Token, mut heap)
    let h = try pool.insert(mut p, try token(mut space, 1))
    let out = try pool.remove(mut p, h)
    OPERATION
}
'''
        for operation, code in (
            ('arena_reset(mut space) print(out.bytes[0])', 'E172'),
            ('let bytes = move out.bytes', 'E332'),  # taken apart as in the next line
            ('print(buffer.capacity(move out.bytes))', 'E160'),
            ('let Token { bytes: data } = move out', 'E332'),
        ):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as work:
                path = Path(work, 'main.crk')
                path.write_text(source.replace('OPERATION', operation))
                with self.assertRaises(Fault) as caught:
                    checked(path)
                self.assertEqual(caught.exception.diagnostic.code, code)

    def test_interleaved_temporary_lifetimes(self):
        # A plain buffer can be either older or newer than the Cleanup
        # temporary. Its release is observable from the Cleanup body.
        source = '''import "base:cleanup"
import "base:mem"
type Marker { n: usize }
impl cleanup.Cleanup for Marker {
    fn cleanup(self: mut Marker) { print("marker", self.n, live_allocations()) }
}
fn marker(n: usize) -> Marker { return Marker { n } }
fn observe(a: usize, b: usize) -> bool { return a == b }
fn missing_length() -> mem.Error!usize { fail mem.Error.OutOfMemory }
fn missing_buffer() -> mem.Error!Buffer(u8) { fail mem.Error.OutOfMemory }
fn log_live() { print("defer", live_allocations()) }
fn returning() -> mem.Error!bool {
    mut heap = system_allocator()
    defer log_live()
    return observe(marker(4).n, (try buffer(u8, mut heap, 4)).len)
}
fn main() -> mem.Error!void {
    mut heap = system_allocator()
    print(observe(marker(1).n, (try buffer(u8, mut heap, 1)).len))
    print(observe((try buffer(u8, mut heap, 2)).len, marker(2).n))
    while observe(marker(3).n, (try buffer(u8, mut heap, 1)).len) { assert(false) }
    print(true and (try buffer(u8, mut heap, 1)).len == 1, live_allocations())
    print(false or (try buffer(u8, mut heap, 1)).len == 1, live_allocations())
    print((try buffer(u8, mut heap, 5)).len,
        missing_length() catch (try buffer(u8, mut heap, 6)).len, live_allocations())
    print((missing_buffer() catch try buffer(u8, mut heap, 7)).len, live_allocations())
    print(try returning())
    print(live_allocations())
}
'''
        self.compare(source, ['true', 'marker 1 0', 'true', 'marker 2 1',
                              'marker 3 0', 'true 0', 'true 0', '5 6 1', '7 1',
                              'defer 1', 'marker 4 0', 'true', '0'])

    def test_slab_clear_invalidates_all_previous_indices(self):
        for cleared in (False, True):
            with tempfile.TemporaryDirectory() as work:
                path = Path(work, 'main.crk')
                actions = ['let first = try slab_push(mut s, 1 as u32)']
                if cleared:
                    actions.append('slab_clear(mut s)')
                actions.extend(['let next = try slab_push(mut s, 2 as u32)',
                                'print(s[next], s[first])'])
                path.write_text('''import "base:mem"
error Error { include mem.Error, include mem.ArenaError, include mem.SlabError }
fn main() -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 128)
    mut s = try slab_reserve(u32, mut space, 2)
''' + '\n'.join(actions) + '\n}\n')
                if cleared:
                    with self.assertRaises(Fault) as caught:
                        checked(path)
                    self.assertEqual(caught.exception.diagnostic.code, 'E242')
                else:
                    checked(path)
