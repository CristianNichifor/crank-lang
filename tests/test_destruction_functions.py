"""A long destruction is one function of the program, and its text does not grow with the exits that end such a value."""
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.backend import CBackend  # noqa: E402
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend  # noqa: E402
from crank_lang.backends.shared.backend_cleanup import DestructionPlans  # noqa: E402
from crank_lang.backends.shared.destruction_functions import with_destruction_functions  # noqa: E402
from crank_lang.frontend.frontend import Ty, compile_source  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from tools.checks import number_programs  # noqa: E402

FIXTURE = ROOT / 'tests' / 'pass' / 'destruction-functions.crk'
LAST_USE = ROOT / 'tests' / 'pass' / 'destruction-last-use.crk'


CHECKS = '    try check(held.f0.len)\n    try check(held.f2.len)\n'  # one call would be inlined


def functions_of(source):
    checker, faults = compile_source(source)[2:]
    assert not faults, [fault.message for fault in faults]
    return checker, {name: function for name, function in with_destruction_functions(lower(checker))[0].functions.items() if 'destroys' in function.attrs}


def closures(count, exits, failing):
    """A function with `exits` more exits that each end an array of own fn values of a signature with `count` closures."""
    made = '\n'.join(f'    let f{i} = try closure_in(mut space, fn [copy name](n: Buffer(u8)) -> usize {{ return n.len + name.len + {i} }})'
                     for i in range(count))
    left = '\n'.join('    try check(name)' if failing else f'    if name.len == {i + 20} {{ return {i} }}' for i in range(exits))
    chosen = ', '.join(f'move f{i}' for i in range(count))
    return f'''import "base:mem"
error Error {{ Long = "long", include mem.Error, include mem.ArenaError }}
fn check(name: str) -> Error!void {{ if name.len > 9 {{ fail Error.Long }} }}
fn pick(name: str) -> Error!usize {{
    mut heap = system_allocator()
    mut space = try arena(mut heap, 4096)
{made}
    let all = [{count}]own fn(Buffer(u8)) -> usize {{ {chosen} }}
{left}
    let one = ref all[1]
    return one(try buffer.reserve(u8, mut heap, 1))
}}
fn main() -> Error!void {{ print(try pick("a")) }}
'''


def record(storage, allocator, check):
    """A program that ends a record of twelve buffers, with these statements before its last use."""
    fields = ', '.join(f'f{i}: Buffer(u8)' for i in range(12))
    made = ', '.join(f'f{i}: try buffer.reserve(u8, mut {allocator}, 1)' for i in range(12))
    return f'''import "base:mem"
error Error {{ Long = "long", include mem.Error, include mem.ArenaError }}
type Held {{ {fields} }}
fn check(n: usize) -> Error!void {{ if n > 0 {{ fail Error.Long }} }}
fn run() -> Error!i32 {{
    {storage}
    let held = Held {{ {made} }}
{check}    return buffer.capacity(held.f1) as i32
}}
fn main() -> i32 {{ return run() catch 9 }}
'''


def emitted(backend):
    backend.generate()
    return backend.functions.keys() if isinstance(backend, DirectWasmBackend) else backend.ir.functions.keys()


class DestructionFunctionTests(unittest.TestCase):
    def test_only_a_long_destruction_becomes_a_function(self):
        _, found = functions_of(FIXTURE.read_text(encoding='utf-8'))
        self.assertEqual(set(found), {'__destroy_Work', '__destroy_Work@Both', '__destroy_Desk'})
        for name, function in found.items():
            self.assertEqual(function.children, [])  # the backends write it from the DestructionPlan
            self.assertTrue(function.attrs['params'][0].attrs['mutable'], name)

    def test_the_limits_and_the_storage_of_a_value_that_ended_after_its_last_use(self):
        source = LAST_USE.read_text(encoding='utf-8')
        checker, faults = compile_source(source)[2:]
        self.assertEqual(faults, [])
        program = lower(checker)
        self.assertFalse([name for name in program.functions if name.startswith('__destroy_')])  # a check makes none
        plans = with_destruction_functions(program)[1]
        self.assertEqual([(plan.function, plan.always) for plan in (plans.plan(Ty(f'Steps{steps}')) for steps in (22, 24, 98, 100))],
                         [(None, False), ('__destroy_Steps24', False), ('__destroy_Steps98', False), ('__destroy_Steps100', True)])
        self.assertIsNone(DestructionPlans(program.records).plan(Ty('Steps100')).function)  # nor the interpreter
        expected = []
        for few, count in ((4, 6), (3, 7), (23, 25), (22, 26)):
            steps = 4 * few + 6 * (count - few) // 2
            lines = [f'made 2 {few + 8} {count}', f'kept 40 {count}']
            expected += ['made 1', 'end 0', *lines, f'steps {steps} 40 41 200 201 {count + 2}', *lines, 'late 0']
        output = ''.join(line + '\n' for line in [*expected, 'live 0'])
        backends = [name for name, tools in (('native', ()), ('release', ()), ('clang-wasm', ('node', 'clang', 'wasm-ld')), ('direct-wasm', ('node',)))
                    if sys.platform == 'linux' and all(map(shutil.which, tools))]
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(number_programs.differences(source, output, [], folder, backends=backends), [])

    def test_an_exit_adds_a_call_and_not_a_release_for_each_closure(self):
        # A failing exit calls the function of a long destruction, and every exit that of a very long one.
        for count, failing in ((12, True), (30, False)):
            with self.subTest(count=count, failing=failing):
                sizes = {}
                for exits in (1, 9):
                    checker, found = functions_of(closures(count, exits, failing))
                    self.assertEqual(len(found), 1)
                    text = CBackend(checker).generate()[0]
                    sizes[exits] = text.count(f'.tag == {count})'), text.count('\n'), len(DirectWasmBackend(checker).generate()[0])
                self.assertEqual(sizes[1][0], sizes[9][0])
                self.assertLess(sizes[9][1] - sizes[1][1], 8 * 60)  # 650 lines and 4,200 bytes for each exit when written in place
                self.assertLess(sizes[9][2] - sizes[1][2], 8 * 500)

    def test_a_function_that_nothing_calls_is_no_part_of_the_wasm_module(self):
        # Without its caller a value with a Cleanup impl has a function whose Cleanup body is pruned as well.
        checker, found = functions_of(FIXTURE.read_text(encoding='utf-8').split('fn run(')[0] + 'fn main() {}\n')
        self.assertEqual(len(found), 3)
        self.assertFalse(emitted(DirectWasmBackend(checker)) & set(found))
        for check, called in (('', False), (CHECKS, True)):
            with self.subTest(called=called):
                checker, found = functions_of(record('mut heap = system_allocator()', 'heap', check))
                self.assertEqual(set(found), {'__destroy_Held'})
                self.assertEqual('__destroy_Held' in emitted(DirectWasmBackend(checker)), called)

    def test_a_freestanding_program_keeps_the_functions_of_its_records(self):
        source = record('mut raw = [2048]u8 { repeat 0 } mut region = try arena_from_slice(mut raw)', 'region',
                        CHECKS)
        checker = functions_of(source)[0]
        for backend in (CBackend, DirectWasmBackend):
            with self.subTest(backend.__name__): self.assertIn('__destroy_Held', emitted(backend(checker, profile='freestanding')))


if __name__ == '__main__':
    unittest.main()
