"""Independent arena parser oracle, bounded guests and collection lifetimes."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Interpreter
from tools.bench import benchmark_config_hashed as oracle_harness
import test_arena_domains as helpers
from test_config_program import oracle

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / 'examples/config-arena-report.crk'
OOM = (1, b'allocation failed\n')

GUEST_RUNNER = r'''
import assert from 'node:assert/strict';
import {readFileSync as read} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const dir=process.argv[2], inputs=JSON.parse(read(0,'utf8'));
let input, offset, output;
const guest=await instantiate(read(dir+'/module.wasm'), s=>output.push(Buffer.from(s)), {
  read(dest) {
    const n=Math.min(input.length-offset,dest.length,37);
    dest.set(input.subarray(offset,offset+n)); offset+=n; return n;
  },
  write(data) {output.push(Buffer.from(data)); return 0;}
});
const manifest=JSON.parse(read(dir+'/module.json'));
const run=guest.exports[manifest.__run.symbol], live=guest.exports[manifest.live.symbol];
for(const [hex,status,text] of inputs) {
  input=Buffer.from(hex,'hex'); offset=0; output=[];
  assert.equal(run(),status);
  assert.equal(Buffer.concat(output).toString('hex'),text);
  assert.equal(offset,input.length,'OOM must occur after all input was read');
  assert.equal(live(),0n,'every invocation must release arena backing and carves');
}
'''


class ArenaConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.folder = Path(temporary.name)
        cls.report = checked(REPORT)
        cls.native = cls.folder / 'native'
        build(cls.report, cls.native, target='native', optimize=True)

    def test_native_full_independent_oracle(self):
        cases = oracle_harness.verification_cases()
        self.assertEqual(len(cases), 223)
        self.assertEqual(oracle_harness.verification_fingerprint(),
                         '41565a6048fdb4579d10df0e6765e5531f26bc4b0db9c30b4c0507bb1f0138b7')
        for wire, expected in cases.items():
            with self.subTest(length=len(wire), prefix=wire[:35]):
                result = subprocess.run([self.native / host_target().program_name], input=wire,
                                        capture_output=True, timeout=15)
                self.assertEqual((result.returncode, result.stdout), expected, result.stderr)
                self.assertEqual(result.stderr, b'')

    def test_interpreter_representative_oracle_and_reuse(self):
        # Full deep-collision/workload vectors run natively above. This bounded
        # reference subset covers decoding, precedence and sections. The index
        # is pre-sized, so these documents do not rehash; growth is covered by
        # the map tests and tests/test_config_arena_index.py.
        documents = [b'', b'# comment\n', b'[s]\na="one"\nb="t\\n"\r\n',
                     b'a="1"\n[s]\na="2"\n', b'a="1"\na="2"\n!\n',
                     b'a="1"\na="bad\\q"\n', b'a="1"\na="2"\n#\xff',
                     b'a="x"\r',
                     b''.join(b'k%d="v"\n' % i for i in range(20))]
        current, output = [b''], []
        vm = Interpreter(self.report, lambda line: output.append((line+'\n').encode()),
                         input_reader=lambda limit: current[0], byte_writer=output.append,
                         limit=5000000)
        for wire in documents + documents[:3]:
            with self.subTest(wire=wire[:40]):
                current[0], output[:] = wire, []
                vm.steps = 0
                result = vm.run()
                self.assertIsNone(result.error)
                self.assertEqual((result.value, b''.join(output)), oracle(wire))
                self.assertEqual(vm.live, 0)

    @unittest.skipUnless(shutil.which('node'), 'Node required for Wasm guests')
    def test_real_parse_oom_and_recovery_in_both_bounded_guests(self):
        # The report still reads input and constructs an arena normally. Only its
        # arena budget is reduced, so an input under 4 KiB exhausts actual parser
        # carves rather than failing the arena constructor or input buffer.
        source = REPORT.read_text().replace('arena(mut heap, 67108864)', 'arena(mut heap, 8192)')
        self.assertIn('arena(mut heap, 8192)', source)
        source += '\nexport extern "C" fn live()->usize {return live_allocations()}\n'
        path = self.folder / 'small-report.crk'
        path.write_text(source)
        ir = checked(path)
        normal = b'[s]\na="one"\nb="two"\n'
        duplicate = b'a="1"\na="2"\n'
        exhaustion = b''.join(b'k%d="value"\n' % i for i in range(128))
        self.assertLess(len(exhaustion), 4096)
        self.assertEqual(oracle(exhaustion)[0], 0)
        cases = [(normal, oracle(normal)), (exhaustion, OOM),
                 (normal, oracle(normal)), (duplicate, oracle(duplicate)),
                 (b'\xff', oracle(b'\xff')), (normal, oracle(normal))] * 2
        encoded = [(wire.hex(), expected[0], expected[1].hex()) for wire, expected in cases]
        for engine in ('direct', 'clang'):
            with self.subTest(engine=engine):
                output = self.folder / engine
                if engine == 'direct':
                    build_direct(ir, output, wasm_memory_pages=3)
                else:
                    build(ir, output, target='wasm', optimize=True, wasm_memory_pages=3)
                result = subprocess.run(['node', '--input-type=module', '-e', GUEST_RUNNER,
                                         (ROOT/'runtime/js/wasm-runtime.mjs').as_uri(), str(output)],
                                        input=json.dumps(encoded), text=True,
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_permanent_collection_and_parser_fixtures_four_engines(self):
        helper = helpers.ArenaDomainTests()
        for name, value in [('arena-collections.crk', 42), ('config-arena.crk', 23)]:
            with self.subTest(name=name):
                helper.compare((ROOT/'tests/pass'/name).read_text(), value, pages=4)

    def test_invalid_utf8_keeps_diagnostic_four_engines(self):
        # Whole-input validation still owns the parser diagnostic, the
        # slice-keyed map entry points still reject invalid keys, and the
        # owned-key insert the index uses validates its moved buffer.
        source = '''import "core:config_arena"
import "core:map"
import "base:mem"

pub error ProgramError {
    include map.Error,
    include mem.ArenaError,
    include mem.Error,
    AcceptedInvalidUTF8 = "accepted invalid UTF-8",
}

fn invalid_utf8()->map.Error!void {fail map.Error.InvalidUtf8}
fn duplicate()->map.Error!void {fail map.Error.DuplicateKey}
fn rejected(space:mut Arena,input:[]u8)->ProgramError!usize {
    let parsed=try config_arena.parse(mut space,input)
    match move parsed {
        config_arena.ParseResult.Parsed(rows) { fail ProgramError.AcceptedInvalidUTF8 }
        config_arena.ParseResult.Invalid(problem) {
            assert_equal(problem.kind,config_arena.DiagnosticKind.InvalidUtf8)
            assert_equal(problem.start,0)
            assert_equal(problem.end,input.len)
            return 1
        }
    }
}
fn owned(space:mut Arena,first:u8,second:u8,count:usize)->ProgramError!Buffer(u8) {
    mut raw=try buffer.reserve(u8,mut space,count)
    try buffer.push(mut raw,first)
    if count>1 { try buffer.push(mut raw,second) }
    return move raw
}
fn work()->ProgramError!i32 {
    mut heap = system_allocator()
    mut space=try arena(mut heap, 8192)
    mut total:usize=0
    total+=try rejected(mut space,view([1]u8 {255}))
    total+=try rejected(mut space,view([7]u8 {97,61,34,192,128,34,10}))
    total+=try rejected(mut space,view([12]u8 {91,115,93,10,237,160,128,61,34,120,34,10}))
    total+=try rejected(mut space,view([10]u8 {97,61,34,49,34,10,35,32,226,130}))
    total+=try rejected(mut space,view([16]u8 {97,61,34,49,34,10,97,61,34,50,34,10,244,144,128,128}))
    mut index=try map.new(usize,mut space,1)
    assert(map.add(usize,mut index,view([2]u8 {195,40}),1)==invalid_utf8())
    assert(map.set(usize,mut index,view([1]u8 {128}),2)==invalid_utf8())
    let bad=try owned(mut space,195,40,2)
    assert(map.add(usize,mut index,view(bad),3)==invalid_utf8())
    assert_equal(map.len(usize,index),0)
    let first=try owned(mut space,97,0,1)
    try map.add(usize,mut index,view(first),7)
    let again=try owned(mut space,97,0,1)
    assert(map.add(usize,mut index,view(again),8)==duplicate())
    assert(map.add(usize,mut index,view([1]u8 {97}),9)==duplicate())
    assert_equal(map.len(usize,index),1)
    assert_equal(try map.get(usize,index,view([1]u8 {97})),7)
    return total as i32
}
export extern "C" fn probe()->i32 {
    let answer=work() catch -1
    assert_equal(live_allocations(),0)
    return answer
}'''
        helpers.ArenaDomainTests().compare(source, 5, pages=4)

    def test_collection_extraction_and_iteration_keep_arena_dependencies(self):
        helper = helpers.ArenaDomainTests()
        sources = [
            '''import "core:owned_list"
import "base:mem"

error Error { include mem.Error, include mem.PopError, include mem.ArenaError }

            fn work()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 1024)
                mut list=try owned_list.with_capacity(Buffer(u8),mut a,1)
                try owned_list.push(Buffer(u8),mut list,try buffer.reserve(u8,mut a,1))
                let extracted=try owned_list.pop(Buffer(u8),mut list)
                arena_reset(mut a) print(extracted.len) return}''',
            '''import "core:map"
import "base:mem"

error Error { include map.Error, include mem.ArenaError, include mem.Error }

            fn work()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 2048)
                mut table=try map.new(Buffer(u8),mut a,1)
                let child=try buffer.reserve(u8,mut a,1)
                try map.add(Buffer(u8),mut table,[1]u8{97},move child)
                let extracted=try map.take(Buffer(u8),mut table,[1]u8{97})
                arena_reset(mut a) print(extracted.len) return}''',
            '''import "base:mem"

error Error { include core_text.Error, include mem.ArenaError }

            import "core:text" as core_text
            fn work()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 128)
                let text=try core_text.from_slice(mut a,[1]u8{97}) let bytes=core_text.into_bytes(move text)
                arena_reset(mut a) print(bytes.len) return}''',
            '''import "core:set"
import "core:map"
import "base:mem"

error Error { include map.Error, include mem.ArenaError }

            fn work()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 1024) mut words=try set.create(mut a,1)
                assert(try set.insert(mut words,[1]u8{97}))
                arena_reset(mut a) assert(set.has(mut words,[1]u8{97})) return}''',
            '''import "base:mem"

error Error { include mem.ArenaError, include mem.Error }

fn work()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 128) mut rows=try buffer.reserve(i32,mut a,1)
                try buffer.push(mut rows,1)
                for mut row in rows {arena_reset(mut a)} return}''',
        ]
        for source in sources:
            with self.subTest(source=source[:60]):
                helper.reject(source)


if __name__ == '__main__':
    unittest.main()
