"""Run the private immutable liveness pilot through the real lowering pipeline."""
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend import CBackend
from benchmark_semantic_session import canonical_ir_sha256
from frontend import Fault
from immutable_ir import freeze_function
from ir import _lower_owned_fresh
import liveness
import liveness_sidecar as pilot
from modules import ModuleLoader
from tests.test_function_snapshot_context import mutable_ids


SCALAR = '''
fn scalar(x:i32)->i32 {
    let x = x + 1
    let y = x * 2
    return y + x
}
'''
CONTROL = 'fn control(x:i32)->i32 { if x > 0 { return x } else { return 0 } }\n'


class LivenessSidecarTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'main.uni'

    def lower(self, source, *, stable=False, stamped=True):
        self.path.write_text(source)
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=stamped).load(self.path)
        self.assertEqual(diagnostics, [], [item.message for item in diagnostics])
        return _lower_owned_fresh(checker, stable_bindings=stable)

    def lower_pilot(self, source, *, stable=False, stamped=True, adapted=1):
        with patch.object(liveness, 'analyze_liveness', pilot._analyze_liveness_with_sidecars), \
             patch.object(pilot, '_solve', wraps=pilot._solve) as solves, \
             patch.object(pilot, 'Bindings', wraps=liveness.Bindings) as bindings:
            ir = self.lower(source, stable=stable, stamped=stamped)
        bindings.assert_called_once_with(ir, stable=stable)
        self.assertEqual(solves.call_count, adapted)
        return ir, [call.args for call in solves.call_args_list]

    @staticmethod
    def c_bundle(ir):
        backend = CBackend(ir)
        source, manifest = backend.generate()
        return (source, manifest, backend.native_header, tuple(backend.native_modules.items()),
                backend.native_entry)

    @staticmethod
    def snapshot_payload(ir):
        snapshot = freeze_function(ir, 'scalar')
        return snapshot.root, snapshot.binding_info, snapshot.summary_context, snapshot.graph

    def test_real_lowering_snapshot_and_c_parity_with_stable_and_ordinary_bindings(self):
        source = CONTROL + SCALAR + '''
            fn generic(comptime T:Type, x:T)->T { return x }
            fn main()->i32 { return scalar(4) + generic(i32, control(1)) }
        '''
        for stable in (False, True):
            with self.subTest(stable=stable):
                expected = self.lower(source, stable=stable)
                actual, ((shape, _),) = self.lower_pilot(source, stable=stable)
                self.assertEqual(tuple(shape.nodes[slot].kind for slot in shape.statements),
                                 ('bind', 'bind', 'return'))
                self.assertTrue(any('__ct_' in name for name in actual.functions))
                self.assertEqual(canonical_ir_sha256(actual), canonical_ir_sha256(expected))
                self.assertEqual(self.snapshot_payload(actual), self.snapshot_payload(expected))
                self.assertEqual(self.c_bundle(actual), self.c_bundle(expected))

                fn = actual.functions['scalar']
                param = fn.attrs['params'][0]
                shadow = fn.children[0]
                parameter_id, shadow_id = param.attrs['binding'], shadow.attrs['binding']
                self.assertIs(actual.binding_info[parameter_id]['token'], param.token)
                self.assertIs(actual.binding_info[shadow_id]['token'], shadow.token)
                self.assertEqual(shadow.children[0].children[0].attrs['binding'], parameter_id)
                self.assertEqual(shadow.attrs['live_before'], [parameter_id])
                self.assertEqual(shadow.attrs['live_after'], [shadow_id])

    def test_shared_structure_uses_independent_binding_contexts_and_result_lists(self):
        first, ((shape, first_bindings),) = self.lower_pilot(SCALAR)
        second, ((other_shape, second_bindings),) = self.lower_pilot(CONTROL + SCALAR)
        self.assertEqual(shape, other_shape)
        self.assertNotEqual(first_bindings, second_bindings)
        self.assertEqual(mutable_ids(shape), set())
        one = pilot._solve(shape, first_bindings)
        two = pilot._solve(shape, second_bindings)
        slot = shape.statements[0]
        self.assertNotEqual(one[slot]['live_before'], two[slot]['live_before'])
        self.assertEqual(one, pilot._solve(shape, first_bindings))

        first_attrs = first.functions['scalar'].children[0].attrs
        second_attrs = second.functions['scalar'].children[0].attrs
        for name in pilot._LIVE_FIELDS:
            self.assertEqual(tuple(first_attrs[name]), one[slot][name])
            self.assertEqual(tuple(second_attrs[name]), two[slot][name])
            self.assertIsNot(first_attrs[name], second_attrs[name])
            first_attrs[name].append(-1)
            self.assertEqual(tuple(second_attrs[name]), two[slot][name])
        self.assertEqual(shape, other_shape)
        self.assertEqual(one, pilot._solve(shape, first_bindings))

    def test_aliased_executable_shape_and_unfamiliar_metadata_decline(self):
        bound = []
        project = pilot._project

        def capture(fn):
            bound.append(copy.deepcopy(fn))
            return project(fn)

        with patch.object(pilot, '_project', capture):
            self.lower_pilot(SCALAR)
        fn, = bound
        self.assertIsNotNone(project(fn))

        for alias in ('node', 'children', 'attrs', 'function_body', 'root_containers',
                      'unknown_attr', 'malformed_attr', 'specialization'):
            with self.subTest(alias=alias):
                candidate = copy.deepcopy(fn)
                binary = candidate.children[-1].children[0]
                left, right = binary.children
                if alias == 'node':
                    binary.children[1] = left
                elif alias == 'children':
                    right.children = left.children
                elif alias == 'attrs':
                    right.attrs = left.attrs
                elif alias == 'function_body':
                    candidate.attrs['other'] = candidate.children
                elif alias == 'root_containers':
                    candidate.attrs['params'] = candidate.children
                elif alias == 'unknown_attr':
                    candidate.attrs['other'] = 1
                elif alias == 'malformed_attr':
                    candidate.attrs['public_name'] = []
                else:
                    identity, _ = candidate.attrs['function_instance_id']
                    candidate.attrs['function_instance_id'] = (identity, (('T', 'i32'),))
                self.assertIsNone(project(candidate))
        unstamped, _ = self.lower_pilot(SCALAR, stamped=False, adapted=0)
        self.assertEqual(canonical_ir_sha256(unstamped),
                         canonical_ir_sha256(self.lower(SCALAR, stamped=False)))

    def test_pilot_preserves_downstream_origin_diagnostic(self):
        source = SCALAR + 'fn bad()->[]u8 { let a=[1]u8{7} return a.view() }'
        with self.assertRaises(Fault) as expected:
            self.lower(source)
        with patch.object(liveness, 'analyze_liveness', pilot._analyze_liveness_with_sidecars), \
             patch.object(pilot, '_solve', wraps=pilot._solve) as solves:
            with self.assertRaises(Fault) as actual:
                self.lower(source)
        solves.assert_called_once()
        self.assertEqual(actual.exception.diagnostic, expected.exception.diagnostic)


if __name__ == '__main__':
    unittest.main()
