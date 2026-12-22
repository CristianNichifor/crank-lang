"""Checked placement, loan and ABI requirements for --parallel-io."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.semantics.task_file_writes import write_group
from crank_lang.semantics.task_io import io_group, io_operation, io_right, native_io_groups
from crank_lang.semantics.task_report import report
from tools.checks.conformance import checked


READ = 'fs.read(mut file0, mut a)'
WRITE = 'fs.write(mut file1, b)'


def program(*calls, before='', outer='', between='', executor='task.parallel(host)'):
    params = ', '.join(f'file{i}: mut core_host.FileAccess' for i in range(len(calls)))
    spawns = '\n'.join(f'let job{i} = try spawn tasks, {call}' for i, call in enumerate(calls))
    if between:
        spawns = spawns.replace('let job1', between + '\nlet job1')
    scope = f'''try task_scope tasks = task.scope({executor}, task.Policy.join_all) {{
        {spawns}
    }}'''
    if outer:
        scope = f'{outer} {{ {scope} }}'
    source = f'''import "core:host" as core_host
import "core:fs"
error Error {{ include fs.Error, include task.Error }}
fn position() -> u64 {{ print(42) return 1 }}
fn sync(file: mut core_host.FileAccess) -> fs.Error!void {{ return fs.sync(mut file) }}
fn work(host: ref Host, {params}, a: mut []u8, b: mut []u8, c: mut []u8, offset: u64) -> Error!void {{
    {before}
    {scope}
}}
fn main() {{}}
'''
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / 'program.crk'
        path.write_text(source, encoding='utf-8')
        ir = checked(path)
    return ir, ir.functions['work'].children


def task_scope(body):
    return next(node for node in body if node.attrs.get('match_scope'))


class TaskIOTests(unittest.TestCase):
    def test_native_forwarding_chain_excludes_replayed_work(self):
        source = (Path(__file__).parent / 'support/parallel-duplex-steps.crk').read_text()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'program.crk'
            for prefix in ('', 'print(42) ', 'bytes[0] = 9 '):
                with self.subTest(prefix=prefix):
                    path.write_text(source.replace('return net.read_half', prefix + 'return net.read_half'))
                    ir = checked(path)
                    body = ir.functions['main'].children
                    self.assertEqual(bool(native_io_groups(body, ir)), not prefix.startswith('print'))
                    self.assertIsNone(io_group(task_scope(body), ir))
                    if not prefix:
                        entry = report(ir, io_groups=True)[0]["conditional"]
                        self.assertEqual(entry["operation"], "net.read_half")
                        self.assertIn("release their execution slot", entry["condition"])
                        self.assertNotIn("available worker", entry["condition"])

    def test_rights_and_order_without_mutating_checked_ir(self):
        ir, body = program(READ, WRITE, 'fs.sync(mut file2)', 'fs.read_at(mut file3, mut c, offset)')
        before = ir.dump()
        group = io_group(task_scope(body), ir)
        self.assertEqual(native_io_groups(body, ir), {id(task_scope(body)): group})
        self.assertEqual([io_operation(s, ir) for s in group[1:]], ['read', 'write', 'sync', 'read_at'])
        self.assertEqual([io_right(s, ir) for s in group[1:]], [1, 2, 2, 1])
        self.assertEqual(ir.dump(), before)

    def test_shared_write_input_can_be_static_or_have_held_backing(self):
        for setup, data in [('', '"bytes"'), ('', 'b'), ('let payload = view("ZZ")', 'payload'),
                            ('mut raw = [3]u8 { repeat 1 } let payload = view(raw)', 'payload')]:
            with self.subTest(data=data, setup=setup):
                ir, body = program(*(f'fs.write(mut file{i}, {data})' for i in range(2)), before=setup)
                self.assertIsNotNone(io_group(task_scope(body), ir))
                self.assertEqual(write_group(task_scope(body), ir) is not None, data == '"bytes"')

    def test_no_partial_selection_at_group_boundaries(self):
        for count in (1, 2, 9, 32, 33):
            with self.subTest(count=count):
                ir, body = program(*(f'fs.write(mut file{i}, "x")' for i in range(count)))
                self.assertEqual(bool(native_io_groups(body, ir)), 2 <= count <= 32)
                self.assertEqual(bool(write_group(task_scope(body), ir)), 2 <= count <= 8)

    def test_scopes_with_fresh_frames(self):
        for outer in ('if offset == 1', 'for pos in 0..offset', 'while offset == 1'):
            with self.subTest(outer=outer):
                ir, body = program(READ, WRITE, outer=outer)
                self.assertTrue(native_io_groups(body, ir))

    def test_checked_user_file_helper(self):
        ir, body = program(READ, 'sync(mut file1)')
        group = native_io_groups(body, ir)[id(task_scope(body))]
        self.assertEqual(io_right(group[-1], ir), 2)

    def test_reject_unsafe_capture_and_noncanonical_scopes(self):
        for calls, options in [
            (('fs.read_at(mut file0, mut a, position())', WRITE), {}),
            ((READ, WRITE), {'executor': 'task.sequential()'}),
            ((READ, WRITE), {'between': 'print(42)'}),
            ((READ, WRITE), {'between': 'try task.join(move job0)'}),
        ]:
            with self.subTest(calls=calls, options=options):
                ir, body = program(*calls, **options)
                self.assertFalse(native_io_groups(body, ir))

    def test_reject_overlapping_backing_in_both_orders_even_with_matching_handle(self):
        for calls in ((READ, WRITE), (WRITE, READ)):
            ir, body = program(*calls)
            group = io_group(task_scope(body), ir)
            read = group[1 + calls.index(READ)]
            write = group[1 + calls.index(WRITE)]
            _, args = ir.call_parts(read.children[0])
            backing = args[1].children[0].attrs['binding']
            call = write.children[0]
            _, args = ir.call_parts(call)
            descriptor = args[1].attrs['binding']
            ir.binding_info[descriptor]['origins'] = {backing}
            self.assertIsNone(io_group(task_scope(body), ir))
            held = set(call.attrs['task_holds']) - {descriptor} | {backing}
            call.attrs['task_holds'] = held
            ir.binding_info[write.attrs['binding']]['origins'] = held
            self.assertIsNone(io_group(task_scope(body), ir))

    def test_sync_must_hold_its_file_and_match_the_mutable_signature(self):
        ir, body = program(READ, 'fs.sync(mut file1)')
        _, _, sync = io_group(task_scope(body), ir)
        call = sync.children[0]
        held = call.attrs.pop('task_holds')
        self.assertIsNone(io_group(task_scope(body), ir))
        call.attrs['task_holds'] = held
        target, _ = ir.call_parts(call)
        ir.functions[target].attrs['params'][0].attrs['mutable'] = False
        self.assertIsNone(io_group(task_scope(body), ir))

    def test_reject_incomplete_or_reordered_groups(self):
        for field in ('number', 'join', 'offset'):
            with self.subTest(field=field):
                ir, body = program('fs.read_at(mut file0, mut a, offset)', WRITE)
                scope = task_scope(body)
                _, first, second = io_group(scope, ir)
                call = second.children[0]
                if field == 'number':
                    name, number = call.attrs['task_spawn']
                    call.attrs['task_spawn'] = (name, number + 1)
                elif field == 'join':
                    scope.attrs['body'][-1].attrs.pop('task_follow_up')
                else:
                    _, args = ir.call_parts(first.children[0])
                    _, write_args = ir.call_parts(call)
                    file = write_args[0].children[0].attrs['binding']
                    ir.binding_info[args[2].attrs['binding']]['origins'] = {file}
                self.assertIsNone(io_group(scope, ir))
