"""Cross-check pruned branch hints against a fresh structural walk."""
import unittest
from unittest.mock import patch

from crank_lang.backends.shared.wasm_binary import Module, OP, call, const
import test_wasm_binary


IF = b'\x04\x40\x0b'
SECTION = 'metadata.code.branch_hint'


def hints(binary):
    sections, _ = test_wasm_binary.EngineTests().custom_sections(binary)
    return dict(sections).get(SECTION)


def define(module, code=b'', result=None):
    index = module.declare_function((), result)
    module.define_function(index, (), code)
    return index


class BranchHints(unittest.TestCase):
    def check_reuse(self, module):
        with patch.object(module, '_hint_sites', {}):
            expected = module.encode()
        with patch.object(module, '_walk_hint_sites', side_effect=AssertionError('unexpected walk')):
            self.assertEqual(module.encode(), expected)
            self.assertEqual(module.encode(), expected)
        return expected

    def test_index_and_first_hint_cross_128_with_lines_and_large_local_count(self):
        module = Module()
        for _ in range(128):
            define(module)
        target = define(module, const(1, 'i32'), 'i32')
        caller = module.declare_function((), None, export='entry')
        # Four local declaration bytes and 121 nops put the first if at 128.
        # Removing function zero shortens each call by one byte.
        code = b'\x01' * 121 + (call(target) + IF) * 2
        module.define_function(caller, ('i32',) * 128, code,
                               lines=[(121, 'a', 1), (124, 'a', 2), (130, 'a', 3)])
        mapping = module.remove_functions({0})
        self.assertEqual((mapping[target], mapping[caller]), (127, 128))
        module.failure_status_functions = {mapping[target]}
        binary = self.check_reuse(module)
        self.assertEqual(hints(binary), bytes.fromhex('01 8001 02 7f 0100 8401 0100'))
        start, *lines = test_wasm_binary.EngineTests().source_lines(binary)[-4:]
        self.assertEqual([(pc - start[0], file, line) for pc, file, line in lines],
                         [(125, 'a', 1), (127, 'a', 2), (132, 'a', 3)])
        self.assertEqual([binary[pc] for pc, _, _ in lines], [0x10, 0x04, 0x04])

    def test_choose_status_functions_after_each_removal(self):
        module = Module()
        imported = module.import_function('host', 'status', (), 'i32')
        first, second = define(module), define(module)
        target = define(module, const(1, 'i32'), 'i32')
        # A fake pair in a constant and a call followed by eqz never qualify.
        fake = b'\x44' + call(imported) + IF + bytes(3) + OP['drop']
        define(module, fake + call(target) + OP['i32.eqz'] + IF + call(imported) + IF + call(target) + IF)
        for dead in (first, second - 1):
            target = module.remove_functions({dead})[target]
            for statuses, count in ((set(), 0), ({imported}, 1), ({target}, 1), ({imported, target}, 2)):
                module.failure_status_functions = statuses
                binary = self.check_reuse(module)
                if count:
                    self.assertEqual(hints(binary)[2], count)
                else:
                    self.assertIsNone(hints(binary))

    def test_walk_only_unrecorded_or_replaced_bodies(self):
        module = Module()
        dead = define(module)
        target = define(module, const(1, 'i32'), 'i32')
        original = define(module, call(target) + IF)
        module.failure_status_functions = {target}
        module.remove_functions(set())
        with patch.object(module, '_walk_hint_sites', wraps=module._walk_hint_sites) as walk:
            self.assertIn(SECTION.encode(), module.encode())
            self.assertEqual(walk.call_count, 3)
        mapping = module.remove_functions({dead})
        module.failure_status_functions = {mapping[target]}
        extra = define(module, call(mapping[target]) + IF)
        with patch.object(module, '_walk_hint_sites', wraps=module._walk_hint_sites) as walk:
            binary = module.encode()
            walk.assert_called_once_with(module._bodies[extra])
        self.assertEqual(hints(binary)[0], 2)
        # Replacing a recorded body with equal-length bytes must drop its hint.
        module._bodies[mapping[original]] = b'\x00' + b'\x01' * 5 + OP['end']
        binary = module.encode()
        self.assertEqual(hints(binary)[0], 1)
        with patch.object(module, '_hint_sites', {}):
            self.assertEqual(module.encode(), binary)
