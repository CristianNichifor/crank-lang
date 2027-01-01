"""Every pass that sorts builtins by effect knows every pure scalar builtin.

The passes once kept their own lists, and a builtin added to some of them was
rejected only by programs that reached the pass it was missing from."""
import subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.shared import resource_profile
from crank_lang.frontend import frontend, key_policies, task_forms
from crank_lang.frontend.builtin_registry import BUILTINS, FIELDS, having
from crank_lang.frontend.frontend import (FLOAT_BITS_INTRINSICS, NUMERIC_INTRINSICS, PURE_SCALAR_INTRINSICS,
                                          RESERVED_DECLARATIONS, SETTLED_READ_INTRINSICS)
from crank_lang.semantics import arena_provenance, function_effects, host_uses, native_callback_effects
from tools.checks.conformance import checked

SUMMARIES = {
    'function effects': function_effects._KNOWN_INTRINSICS,
    'native callback effects': native_callback_effects._NO_CALLBACK_INTRINSICS,
    'owner effects': arena_provenance._NO_OWNER_EFFECT_INTRINSICS,
    'key policies': key_policies.PURE_INTRINSICS,
    'settled reads': SETTLED_READ_INTRINSICS,
    'task-safe calls': task_forms.TASK_SAFE_INTRINSICS,
    'resource profile': resource_profile._PURE_INTRINSICS,
}
# The same builtins beside an arena, in a closure and behind a borrowed call: the passes that only some programs reach.
PROGRAM = """import "base:mem"
import "core:number"
fn call(read: ref fn() -> u64) -> u64 { return read() }
fn sized(room: usize, bits: u64) -> mem.ArenaError!f64 {
    mut heap = system_allocator()
    mut space = try arena(mut heap, room)
    let value = f64_from_bits(bits)
    let small = f32_from_bits(int.truncate(u32, bits))
    let narrow = int.convert(u8, bits) catch 255
    return value + (f32_to_bits(small) as f64) + (narrow as f64) + float.sqrt(4.0)
}
fn main() {
    let value = sized(64, f64_to_bits(1.5)) catch 0.0
    print(value, call(fn[copy value]() -> u64 { return f64_to_bits(value) }))
}
"""


class BuiltinRegistryTests(unittest.TestCase):
    def test_the_registry_holds_the_numeric_and_bit_builtins(self):
        self.assertLessEqual(NUMERIC_INTRINSICS | FLOAT_BITS_INTRINSICS, PURE_SCALAR_INTRINSICS)

    def test_every_pass_has_every_pure_scalar_builtin(self):
        for summary, names in SUMMARIES.items():
            with self.subTest(summary=summary):
                self.assertEqual(sorted(PURE_SCALAR_INTRINSICS - names), [])

    def test_the_unqualified_names_are_reserved(self):
        bare = {name for name in PURE_SCALAR_INTRINSICS if '.' not in name}
        self.assertEqual(sorted(bare - RESERVED_DECLARATIONS), [])

    def test_the_shared_set_is_its_field(self):
        self.assertEqual(sorted(having('pure_scalar')), sorted(PURE_SCALAR_INTRINSICS))

    def test_every_frontend_builtin_has_a_row(self):
        # The checker keeps these sets for its own typing rules; a name added to one needs a row.
        for kind in ('NUMERIC_INTRINSICS', 'BYTE_BUILDER_INTRINSICS', 'BUFFER_MUTATION_INTRINSICS', 'ARENA_INTRINSICS',
                     'ALLOCATOR_INTRINSICS', 'HOST_FILE_INTRINSICS', 'SLAB_INTRINSICS', 'OS_INTRINSICS'):
            with self.subTest(kind=kind):
                names = getattr(frontend, kind)
                self.assertEqual(sorted(set(names) - set(BUILTINS)), [])
                self.assertEqual(sorted(name for name in names if '.' not in name and 'reserved' not in BUILTINS[name]), [])

    def test_directory_lock_requires_core_and_file_authority(self):
        name = 'host_dir_lock'
        self.assertIn(name, RESERVED_DECLARATIONS)
        self.assertIn(name, having('io'))
        self.assertIn(name, having('profile_host'))
        self.assertEqual(host_uses.HOST_FUNCTIONS[name], 'files')
        self.assertNotIn(name, task_forms.TASK_SAFE_INTRINSICS)
        _, _, _, diagnostics = frontend.compile_source('fn main() { print(host_dir_lock(-1, view("held"))) }')
        self.assertEqual([diagnostic.code for diagnostic in diagnostics], ['E204'])

    def test_file_kind_is_a_reserved_host_effect(self):
        name = 'host_file_kind'
        self.assertIn(name, RESERVED_DECLARATIONS)
        self.assertIn(name, having('io'))
        self.assertIn(name, having('profile_host'))
        self.assertEqual(host_uses.HOST_FUNCTIONS[name], 'files')
        self.assertNotIn(name, PURE_SCALAR_INTRINSICS)
        self.assertNotIn(name, task_forms.TASK_SAFE_INTRINSICS)

    def test_file_kind_intrinsic_is_inaccessible_to_user_code(self):
        _, _, _, diagnostics = frontend.compile_source('fn main() { print(host_file_kind(3)) }')
        self.assertEqual([diagnostic.code for diagnostic in diagnostics], ['E204'])

    def test_file_kind_requires_files_permission(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            library = root / 'lib'
            library.mkdir()
            (library / 'inspect.crk').write_text(
                'import "core:fs"\nimport "core:host"\n'
                'pub fn query(file: ref host.FileAccess) -> fs.Error!fs.Kind { return fs.kind(ref file) }\n')
            source = root / 'main.crk'
            source.write_text('import "lib:inspect"\nimport "core:fs"\n'
                              'fn main(host: Host) -> fs.Error!void {\n'
                              '    let file = try fs.open_path(host.anywhere, "held")\n'
                              '    defer fs.discard(move file)\n'
                              '    let found = try inspect.query(ref file)\n'
                              '    assert(found == fs.Kind.Regular)\n}\n')
            for allowed in ('[]', '["files"]'):
                with self.subTest(allowed=allowed):
                    (root / 'crank.toml').write_text('[collections]\nlib = "lib"\n[permissions]\n'
                                                    'project = ["anywhere", "files"]\nlib = ' + allowed + '\n')
                    result = subprocess.run([sys.executable, ROOT / 'crank', 'check', '--unlocked', source],
                                            cwd=root, capture_output=True, text=True, timeout=120)
                    if allowed == '[]':
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn('E410', result.stderr)
                        self.assertIn('lib uses files', result.stderr)
                        self.assertIn('host_file_kind', result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)

    def test_file_kind_is_denied_in_reachable_freestanding_code(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'inspect.crk'
            source.write_text('import "core:fs"\nimport "core:host"\n'
                              'export fn inspect(file: ref host.FileAccess) -> fs.Error!fs.Kind {\n'
                              '    return fs.kind(ref file)\n}\n')
            ir = checked(source)
            # Select the borrowed helper as a reachability root for this profile check.
            # Opening or minting a file first would trigger another host-effect rejection.
            ir.tests.append(ir.functions['inspect'])
            with self.assertRaises(frontend.Fault) as caught:
                resource_profile.prepare_freestanding(ir)
            self.assertEqual(caught.exception.diagnostic.code, 'P001')
            self.assertIn('host intrinsic host_file_kind is unavailable', str(caught.exception))

    def test_every_row_says_something(self):
        self.assertEqual(sorted(name for name, row in BUILTINS.items() if not any(row)), [])

    def test_every_row_names_known_fields(self):
        self.assertEqual(sorted((name, field) for name, row in BUILTINS.items() for field in row if field not in FIELDS), [])

    def test_every_builtin_has_a_function_effect_summary(self):
        # A caller of a builtin without one gets every effect; these are checker forms, not calls a pass sees.
        without = {'Buffer', 'Id', 'Slab', '[]', 'closure_in', 'context', 'error_message', 'error_name',
                   'key_equal', 'key_hash', 'key_policy_check', 'read_host_file', 'write_host_file'}
        self.assertEqual(sorted(set(BUILTINS) - having('effect_summary')), sorted(without))

    def test_an_effect_implies_a_summary(self):
        for field in ('io', 'observes_state', 'allocates', 'releases', 'mutates_allocator'):
            with self.subTest(field=field):
                self.assertEqual(sorted(having(field) - having('effect_summary')), [])

    def test_a_pure_scalar_builtin_is_emitted_by_direct_wasm(self):
        self.assertEqual(sorted(having('pure_scalar') - having('wasm_direct')), [])
        self.assertEqual(sorted(having('wasm_allocates') - having('wasm_direct')), [])

    def test_a_program_that_reaches_every_pass_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'registry.crk'
            source.write_text(PROGRAM)
            outputs = set()
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(backend=backend):
                    result = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', '--backend', backend, str(source)],
                                            capture_output=True, text=True, check=True, timeout=300)
                    outputs.add(result.stdout.splitlines()[0])
            self.assertEqual(len(outputs), 1, outputs)


if __name__ == '__main__':
    unittest.main()
