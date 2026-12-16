"""Temporary: the builtin table reproduces every hand-kept list exactly, before the lists are deleted."""
import ast, sys, textwrap, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.direct_wasm import direct_wasm
from crank_lang.backends.shared import resource_profile
from crank_lang.frontend import frontend, key_policies, task_forms
from crank_lang.frontend.builtin_registry import BUILTINS, Builtin, having
from crank_lang.semantics import arena_provenance, function_effects, native_callback_effects


def wasm_sets():
    """The two sets DirectWasm.validate builds as locals."""
    source = (ROOT / 'crank_lang/backends/direct_wasm/direct_wasm.py').read_text()
    names = dict(vars(direct_wasm))
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == 'validate':
            for statement in node.body:
                segment = ast.get_source_segment(source, statement)
                if segment.startswith(('allocation_calls', 'supported')): exec(textwrap.dedent(segment), names)
    return names['supported'], names['allocation_calls']


class ListsMatchTests(unittest.TestCase):
    def test_every_list_is_its_field(self):
        supported, allocation_calls = wasm_sets()
        lists = {
            'pure_scalar': frontend.PURE_SCALAR_INTRINSICS,
            'reserved': frontend.RESERVED_DECLARATIONS - frontend.TYPES,
            'settled_read': frontend.SETTLED_READ_INTRINSICS,
            'key_policy_pure': key_policies.PURE_INTRINSICS,
            'effect_summary': function_effects._KNOWN_INTRINSICS,
            'io': function_effects._IO,
            'observes_state': function_effects._STATE_OBSERVATION,
            'allocates': function_effects._ALLOCATE,
            'releases': function_effects._RELEASE,
            'mutates_allocator': function_effects._ALLOCATOR_MUTATION,
            'no_native_callback': native_callback_effects._NO_CALLBACK_INTRINSICS,
            'no_owner_effect': arena_provenance._NO_OWNER_EFFECT_INTRINSICS,
            'task_safe': task_forms.TASK_SAFE_INTRINSICS,
            'task_allocates': task_forms._ALLOCATING_INTRINSICS,
            'profile_pure': resource_profile._PURE_INTRINSICS,
            'profile_allocates': resource_profile._ALLOCATION_INTRINSICS,
            'profile_host': resource_profile._HOST_INTRINSICS,
            'wasm_direct': supported,
            'wasm_allocates': allocation_calls,
        }
        self.assertEqual(set(lists), set(Builtin._fields))
        for field, names in lists.items():
            with self.subTest(field=field):
                self.assertEqual(sorted(having(field)), sorted(names))
        self.assertEqual(sorted(BUILTINS), sorted(set().union(*lists.values())))


if __name__ == '__main__':
    unittest.main()
