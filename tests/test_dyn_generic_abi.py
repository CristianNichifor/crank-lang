"""Specialized data in the argument and result ABI of borrowed method slots."""
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

from crank_lang.frontend.frontend import compile_source
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.pass_verify import verification

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'tests/fixtures/dyn-generic-abi.crk'
BOX = 'type Box(comptime T: Type) { value: T }\n'


class DynGenericAbiTests(unittest.TestCase):
    def test_nested_application_has_flat_arguments_and_distinct_result_layouts(self):
        with verification('native'):
            _, checker, diagnostics, _ = compile_path(SOURCE)
            self.assertEqual(diagnostics, [])
            ir = lower(checker)
        apply, inspect = [field.attrs['type'] for field in ir.records['mutdyn$Update$table'].children]
        self.assertEqual([arg.name for arg in apply.args], ['EnvPtr', 'i64', 'bool', 'i64', 'bool'])
        self.assertEqual(apply.elem.name, 'error')
        self.assertEqual(ir.records[apply.elem.elem.name].attrs['display_name'], 'Pair(Sample(i64))')
        self.assertEqual(ir.records[inspect.elem.name].attrs['display_name'], 'Sample(i32)')

    def test_specialization_cannot_hide_owners_borrows_or_private_fields(self):
        for field in ('value: Buffer(u8)', 'value: []u8', 'private value: i32'):
            for signature in ('fn read(self: ref Self) -> Box(Hidden)',
                              'fn read(self: ref Self, data: Box(Hidden))'):
                with self.subTest(field=field, signature=signature):
                    source = BOX + f'''
type Hidden {{ {field} }}
trait Read {{ {signature} }}
fn show(item: ref dyn Read) {{}}
fn main() {{}}
'''
                    self.assertEqual([d.code for d in compile_source(source)[3]], ['E228'])

    def test_source_function_pointer_rules_unchanged(self):
        source = BOX + 'fn show(f: fn() -> Box(i32)) {} fn main() {}'
        self.assertEqual([d.code for d in compile_source(source)[3]], ['E711'])

    @unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang required')
    def test_nested_round_trip_on_all_engines(self):
        run = subprocess.run([sys.executable, ROOT / 'crank', 'test', SOURCE, '--backend', 'all'],
                             cwd=ROOT, capture_output=True, timeout=90)
        self.assertEqual(run.returncode, 0, run.stderr)
