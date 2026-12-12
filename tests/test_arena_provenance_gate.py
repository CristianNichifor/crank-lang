"""The arena provenance gate agrees with its straightforward two-walk form."""
from pathlib import Path
import unittest

from crank_lang.semantics.arena_provenance import (ALLOCATOR_INTRINSICS, ARENA_INTRINSICS, contains_arena,
                              needs_arena_provenance, walk)
from crank_lang.frontend.frontend import Ty, compile_source
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parent.parent


def reference(ir):
    types = [f.attrs['type'] for record in ir.records.values() for f in record.children]
    for fn in ir.functions.values():
        types += [fn.attrs['return'], *(p.attrs['type'] for p in fn.attrs['params'])]
        for node in walk(fn):
            types += [ty for key in ('resolved', 'type') if isinstance((ty := node.attrs.get(key)), Ty)]
    return bool(ir.native_providers or ir.foreign_functions
                or any(contains_arena(t, {}) for t in types)
                or any(node.kind == 'call' and node.children[0].value in ARENA_INTRINSICS | ALLOCATOR_INTRINSICS
                       for fn in ir.functions.values() for node in walk(fn)))


class ArenaProvenanceGateTests(unittest.TestCase):
    def lowered(self, path):
        _, checker, diagnostics, _ = compile_path(path)
        return None if diagnostics else lower(checker)

    def test_gate_matches_reference_over_corpus(self):
        paths = sorted([*ROOT.glob('tests/pass/*.crk'), *ROOT.glob('examples/*.crk')])
        decisions = set()
        for path in paths:
            with self.subTest(path=path.name):
                ir = self.lowered(path)
                if ir is None:
                    continue
                expected = reference(ir)
                self.assertIs(needs_arena_provenance(ir), expected)
                decisions.add(expected)
        self.assertEqual(decisions, {True, False})

    def test_nested_authority_type_and_bare_intrinsic(self):
        plain = 'fn main()->i32 {\n let a: i32 = 1\n return a\n}'
        ir = lower(compile_source(plain)[2])
        self.assertFalse(needs_arena_provenance(ir))
        binding = ir.functions['main'].children[0]
        binding.attrs['resolved'] = Ty('slice', Ty('error', Ty('Arena')))
        self.assertTrue(needs_arena_provenance(ir))
        self.assertTrue(reference(ir))
        binding.attrs['resolved'] = Ty('i32')
        call = binding.children[0]
        call.kind, call.children = 'call', [type(call)('name', call.token, 'arena_remaining')]
        self.assertTrue(needs_arena_provenance(ir))
        self.assertTrue(reference(ir))


if __name__ == '__main__':
    unittest.main()
