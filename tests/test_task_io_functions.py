"""Whole-frame scheduling keeps the same effects and capture obligations as direct I/O."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Ty
from crank_lang.semantics.drop_calls import _nodes
from crank_lang.semantics.task_io_functions import user_file_index, user_file_right, user_io_spawn
from tools.checks.conformance import checked


SOURCE = '''import "core:host" as system
import "core:fs"
error Error { include task.Error, include fs.Error }

fn done(flag: mut bool) { flag = true }

fn inspect(file: mut system.FileAccess, dest: mut []u8) -> fs.Error!usize {
    return fs.read(mut file, mut dest)
}

fn transfer(file: mut system.FileAccess, dest: mut []u8, flag: mut bool, save: bool) -> fs.Error!void {
    defer done(mut flag)
    for i in 0..2 {
        let n = try inspect(mut file, mut dest)
        if n == 0 { break }
    }
    if save { try fs.write(mut file, "done") }
}
fn run(host: ref Host, left: mut system.FileAccess, right: mut system.FileAccess, dest: mut []u8, flag: mut bool, save: bool) -> Error!void {
    try task_scope group = task.scope(task.parallel(host), task.Policy.join_all) {
        let one = try spawn group, transfer(mut left, mut dest, mut flag, save)
        let two = try spawn group, fs.sync(mut right)
    }
}
fn main() {}
'''


def inspect(source):
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / 'main.crk'
        path.write_text(source)
        ir = checked(path)
        spawn = next(n for n in _nodes(ir.functions['run']) if n.kind == 'bind' and n.value == 'one')
        return spawn, ir


class UserIOFunctions(unittest.TestCase):
    def test_rights_and_roots_cover_all_branches_and_defers(self):
        spawn, ir = inspect(SOURCE)
        operation, number, exclusive, shared = user_io_spawn(spawn, ir)
        self.assertEqual((operation, number), ('user_file', 1))
        self.assertEqual(user_file_right(spawn, ir), 3)
        _, args = ir.call_parts(spawn.children[0])
        self.assertEqual(exclusive, {arg.children[0].attrs['binding'] for arg in args[:3]})
        self.assertEqual(shared, {args[-1].attrs['binding']})
        self.assertTrue(exclusive.isdisjoint(shared))

    def test_atomic_signal_is_shared_and_retained_until_join(self):
        source = 'import "base:atomic"\n' + SOURCE
        source = source.replace('save: bool', 'save: bool, signal: ref atomic.AtomicCell(u32)')
        source = source.replace('mut flag, save)', 'mut flag, save, ref signal)')
        source = source.replace('defer done(mut flag)', 'defer done(mut flag)\n    let previous = atomic.wrapping_add(ref signal, 1, atomic.MemoryOrder.sequentially_consistent)\n    if previous > 42 { return }')
        spawn, ir = inspect(source)
        _, _, exclusive, shared = user_io_spawn(spawn, ir)
        self.assertEqual(len(shared), 2)
        self.assertEqual(len(exclusive), 3)

    def test_no_hidden_effects_in_helpers_or_deferred_calls(self):
        for at, effect in (('return fs.read', 'print(1)'), ('flag = true', 'print(2)'),
                           ('return fs.read', 'assert(false)'), ('flag = true', 'assert_equal(1, 2)')):
            with self.subTest(at=at, effect=effect):
                spawn, ir = inspect(SOURCE.replace(at, effect + ' ' + at))
                self.assertIsNone(user_io_spawn(spawn, ir))
                with self.assertRaises(ValueError):
                    user_file_right(spawn, ir)

    def test_missing_loan_cannot_be_hidden_by_matching_the_handle(self):
        spawn, ir = inspect(SOURCE)
        call = spawn.children[0]
        call.attrs['task_holds'] = call.attrs['task_holds'][:-1]
        ir.binding_info[spawn.attrs['binding']]['origins'] = set(call.attrs['task_holds'])
        self.assertIsNone(user_io_spawn(spawn, ir))

    def test_reject_inconsistent_resource_and_captured_inputs(self):
        spawn, ir = inspect(SOURCE)
        _, args = ir.call_parts(spawn.children[0])
        args[-1].attrs['binding'] = args[2].children[0].attrs['binding']
        self.assertIsNone(user_io_spawn(spawn, ir))
        spawn, ir = inspect(SOURCE)
        ir.functions['transfer'].attrs['params'][0].attrs['mutable'] = False
        self.assertIsNone(user_io_spawn(spawn, ir))

    def test_no_reclassification_of_direct_file_calls(self):
        _, ir = inspect(SOURCE)
        direct = next(n for n in _nodes(ir.functions['run']) if n.kind == 'bind' and n.value == 'two')
        self.assertIsNone(user_io_spawn(direct, ir))

    def test_file_can_follow_plain_record_and_array_captures(self):
        source = SOURCE.replace('fn done', 'type Header { tail: [2]u8 }\ntype Packet { offset: u32, header: Header }\nfn done')
        source = source.replace('fn transfer(file:', 'fn transfer(plan: ref Packet, result: mut [2]u8, file:')
        source = source.replace('defer done(mut flag)', 'defer done(mut flag) result[0] = plan.header.tail[1]')
        source = source.replace('fn run(host:', 'fn run(plan: ref Packet, result: mut [2]u8, host:')
        source = source.replace('transfer(mut left', 'transfer(ref plan, mut result, mut left')
        spawn, ir = inspect(source)
        _, _, exclusive, shared = user_io_spawn(spawn, ir)
        self.assertEqual(user_file_index(spawn, ir), 2)
        self.assertEqual(user_file_right(spawn, ir), 3)
        self.assertEqual((len(exclusive), len(shared)), (4, 2))
        # A nested slice would require checking another backing loan.
        ir.records["Header"].children[0].attrs["type"] = Ty("slice", Ty("u8"))
        self.assertIsNone(user_io_spawn(spawn, ir))
        with self.assertRaises(ValueError):
            user_file_index(spawn, ir)

    def test_infallible_scalar_and_void_helpers_keep_their_file_index(self):
        for result, body in [(' -> usize', 'return fs.read(mut file, mut dest) catch 0'),
                             ('', 'let count = fs.read(mut file, mut dest) catch 0 flag = count > 0')]:
            with self.subTest(result=result):
                source = SOURCE[:SOURCE.index('fn transfer')] + (
                    f'fn transfer(save: bool, dest: mut []u8, flag: mut bool, file: mut system.FileAccess){result} {{ {body} }}\n'
                    + SOURCE[SOURCE.index('fn run'):])
                spawn, ir = inspect(source.replace('transfer(mut left, mut dest, mut flag, save)',
                                                   'transfer(save, mut dest, mut flag, mut left)'))
                self.assertEqual(user_file_index(spawn, ir), 3)
                self.assertEqual(user_file_right(spawn, ir), 1)
