"""Static native archive validation, staging, order, and mutation contracts."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
from crank_lang.backends.c import native_build


ROOT = Path(__file__).resolve().parents[1]
CLANG = shutil.which('clang')
AR = shutil.which('ar')
DECL = 'extern "C" fn foreign_value(x:i32)->i32;\n'


@unittest.skipUnless(CLANG and AR and __import__('sys').platform.startswith('linux'),
                     'Clang, ar and Linux ELF required')
class NativeArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / 'out'

    def compile_ir(self, source):
        path = self.root / 'main.crk'
        path.write_text(source)
        _, checker, diagnostics, _ = compile_path(path)
        if diagnostics:
            d = diagnostics[0]
            raise Fault(d.code, d.message, d.token, d.hint)
        return lower(checker)

    def object(self, source, name):
        c_path = self.root / (name + '.c')
        c_path.write_text('#include <stdint.h>\n' + source)
        obj = self.root / (name + '.o')
        subprocess.run([CLANG, '-std=c11', '-fPIC', '-c', str(c_path), '-o', str(obj)],
                       check=True, capture_output=True, text=True, timeout=30)
        return obj

    def archive(self, name, *objects):
        path = self.root / name
        subprocess.run([AR, 'rcs', str(path), *(str(obj) for obj in objects)],
                       check=True, capture_output=True, text=True, timeout=30)
        return path

    def execute(self, output=None, expected=42):
        target = output or self.output
        result = subprocess.run([str(target / 'program')], capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout), (expected, ''), result.stderr)

    def snapshot(self):
        if not self.output.exists():
            return None
        return {str(path.relative_to(self.output)): path.read_bytes() if path.is_file() else None
                for path in self.output.rglob('*')}

    def test_static_archives_link_in_cli_order_and_receipt_preserves_order(self):
        provider_obj = self.object('int32_t archive_helper(int32_t);\n'
                                   'int32_t foreign_value(int32_t x) {return archive_helper(x)+1;}\n',
                                   'provider_member_with_long_name')
        helper_obj = self.object('int32_t archive_helper(int32_t x) {return x+40;}\n',
                                 'helper_member_with_long_name')
        provider = self.archive('provider.a', provider_obj)
        helper = self.archive('helper.a', helper_obj)
        ir = self.compile_ir(DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}')

        build(ir, self.output, target='native', native_artifact='exe',
              foreign_objects=[provider, helper])
        self.execute()
        receipt = json.loads((self.output / 'module.native.json').read_text())
        self.assertEqual([item['resolved_path'] for item in receipt['foreign_objects']],
                         [str(provider.resolve()), str(helper.resolve())])
        self.assertEqual([item['sha256'] for item in receipt['foreign_objects']],
                         [hashlib.sha256(path.read_bytes()).hexdigest() for path in (provider, helper)])
        command = receipt['commands'][0]
        staged = [arg for arg in command if '/foreign-objects/' in arg]
        self.assertEqual([Path(item).suffix for item in staged], ['.a', '.a'])
        self.assertTrue(Path(staged[0]).name.startswith('0000-'))
        self.assertTrue(Path(staged[1]).name.startswith('0001-'))

    def test_archive_cli_order_selects_first_matching_definition(self):
        first_obj = self.object('int32_t foreign_value(int32_t x) {return x+10;}\n', 'first_definition')
        second_obj = self.object('int32_t foreign_value(int32_t x) {return x+20;}\n', 'second_definition')
        first = self.archive('first.a', first_obj)
        second = self.archive('second.a', second_obj)
        ir = self.compile_ir(DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}')

        build(ir, self.output, target='native', native_artifact='exe',
              foreign_objects=[first, second])
        self.execute(expected=11)
        receipt = json.loads((self.output / 'module.native.json').read_text())
        self.assertEqual([item['resolved_path'] for item in receipt['foreign_objects']],
                         [str(first.resolve()), str(second.resolve())])

        second_output = self.root / 'second-first'
        build(ir, second_output, target='native', native_artifact='exe',
              foreign_objects=[second, first])
        self.execute(second_output, expected=21)
        second_receipt = json.loads((second_output / 'module.native.json').read_text())
        self.assertEqual([item['resolved_path'] for item in second_receipt['foreign_objects']],
                         [str(second.resolve()), str(first.resolve())])

    def test_gnu_name_and_symbol_tables_and_bsd_extended_names_are_supported(self):
        obj = self.object('int32_t foreign_value(int32_t x) {return x;}\n',
                          'member_name_that_requires_gnu_long_name_table')
        gnu = self.archive('gnu-long.a', obj)
        metadata = b'index data ignored as archive metadata'
        member_bytes = obj.read_bytes()
        bsd = self.root / 'bsd-extended.a'

        def ar_member(name, content):
            name_bytes = name.encode('utf-8')
            field = f'#1/{len(name_bytes)}'.encode().ljust(16, b' ')
            header = (field + b'0'.ljust(12) + b'0'.ljust(6) + b'0'.ljust(6)
                      + b'100644'.ljust(8) + str(len(name_bytes) + len(content)).encode().ljust(10)
                      + b'`\n')
            payload = name_bytes + content
            return header + payload + (b'\n' if len(payload) & 1 else b'')

        bsd.write_bytes(b'!<arch>\n' + ar_member('__.SYMDEF SORTED', metadata)
                        + ar_member('bsd_extended_member_name.o', member_bytes))
        for archive in (gnu, bsd):
            with self.subTest(archive=archive.name):
                record = native_build.foreign_object_inputs([archive])[0]
                self.assertEqual(record['sha256'], hashlib.sha256(archive.read_bytes()).hexdigest())

    def test_thin_malformed_wrong_architecture_bitcode_and_bad_members_reject(self):
        valid = self.object('int32_t foreign_value(int32_t x) {return x;}\n', 'valid_member')
        wrong_machine = bytearray(valid.read_bytes())
        wrong_machine[18:20] = b'\x00\x00'
        archives = {
            'thin.a': b'!<thin>\n',
            'bad-magic.a': b'not an ar archive',
            'truncated.a': b'!<arch>\n' + b'name/'.ljust(60, b' '),
        }
        for name, member in (('bitcode', b'BC\xc0\xde'),
                             ('wrong-arch', bytes(wrong_machine)),
                             ('malformed-object', b'\x7fELF\x02\x01' + b'\x00' * 8)):
            archives[name + '.a'] = self._raw_member(name + '.o', member)
        for name, content in archives.items():
            path = self.root / name
            path.write_bytes(content)
            with self.subTest(name=name), self.assertRaises(ValueError):
                native_build.foreign_object_inputs([path])

    def test_an_object_cannot_ask_the_linker_for_a_library_that_nobody_named(self):
        body = 'int32_t foreign_value(int32_t x) {return x;}\n'
        plain = self.object(body, 'plain')
        asks = self.object('#pragma comment(lib, "z")\n' + body, 'asks')
        options = self.root / 'options.o'
        assembly = self.root / 'options.s'
        assembly.write_text('.section ".linker-options","e",@llvm_linker_options\n.asciz "lib"\n.asciz "z"\n')
        subprocess.run([CLANG, '-c', str(assembly), '-o', str(options)], check=True, capture_output=True, timeout=30)
        self.assertEqual(len(native_build.foreign_object_inputs([plain])), 1)
        for path in (asks, options, self.archive('both.a', plain, asks)):
            with self.subTest(path=path.name), self.assertRaisesRegex(ValueError, 'further library or option'):
                native_build.foreign_object_inputs([path])

    @staticmethod
    def _raw_member(name, content):
        """Write a GNU ar member around unvalidated bytes for negative cases."""
        field = (name + '/').encode().ljust(16, b' ')
        header = (field + b'0'.ljust(12) + b'0'.ljust(6) + b'0'.ljust(6)
                  + b'100644'.ljust(8) + str(len(content)).encode().ljust(10) + b'`\n')
        return b'!<arch>\n' + header + content + (b'\n' if len(content) & 1 else b'')

    def test_archive_staging_preserves_full_bytes_and_mutation_is_detected(self):
        obj = self.object('int32_t foreign_value(int32_t x) {return x;}\n', 'stage_member')
        archive = self.archive('stage.a', obj)
        inputs = native_build.foreign_object_inputs([archive])
        with tempfile.TemporaryDirectory() as temporary:
            staged = native_build.stage_foreign_objects(inputs, temporary)[0]
            self.assertEqual(staged.suffix, '.a')
            self.assertEqual(staged.read_bytes(), archive.read_bytes())
            self.assertEqual(staged.stat().st_mode & 0o222, 0)
            native_build.verify_foreign_inputs(inputs)
            archive.write_bytes(archive.read_bytes() + b'mutation')
            with self.assertRaisesRegex(ValueError, 'changed'):
                native_build.verify_foreign_inputs(inputs)

    def test_archive_mutation_relinks_with_new_content_identity(self):
        ir = self.compile_ir(DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}')
        obj = self.object('int32_t foreign_value(int32_t x) {return x+10;}\n', 'mutating_member')
        archive = self.archive('mutating.a', obj)
        build(ir, self.output, target='native', native_artifact='exe', foreign_objects=[archive])
        first = json.loads((self.output / 'module.native.json').read_text())
        self.execute(expected=11)

        obj = self.object('int32_t foreign_value(int32_t x) {return x+20;}\n', 'mutating_member')
        archive = self.archive('mutating.a', obj)
        build(ir, self.output, target='native', native_artifact='exe', foreign_objects=[archive])
        second = json.loads((self.output / 'module.native.json').read_text())
        self.assertNotEqual(first['key'], second['key'])
        self.assertNotEqual(first['foreign_objects'][0]['sha256'], second['foreign_objects'][0]['sha256'])
        self.execute(expected=21)

    def test_archive_mutation_during_link_aborts_transactional_publication(self):
        ir = self.compile_ir(DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}')
        obj = self.object('int32_t foreign_value(int32_t x) {return x+10;}\n', 'during_link')
        archive = self.archive('during-link.a', obj)
        build(ir, self.output, target='native', native_artifact='exe', foreign_objects=[archive])
        before = self.snapshot()
        real_run = subprocess.run

        def mutate_during_link(command, **kwargs):
            result = real_run(command, **kwargs)
            if ('-o' in command and '-c' not in command and '-###' not in command
                    and any(str(arg).endswith('.a') for arg in command)):
                archive.write_bytes(archive.read_bytes() + b'mutated during link')
            return result

        with patch('crank_lang.backends.c.compiler_process.run', side_effect=mutate_during_link):
            with self.assertRaisesRegex(ValueError, '[Cc]hanged during build'):
                build(ir, self.output, target='native', native_artifact='exe', foreign_objects=[archive])
        self.assertEqual(self.snapshot(), before)
        self.execute(expected=11)


@unittest.skipUnless(shutil.which('clang') and sys.platform != 'win32', 'needs Clang on POSIX')
class ReproduceTests(unittest.TestCase):
    def test_a_build_with_a_foreign_object_reproduces(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            subprocess.run(['clang', '-x', 'c', '-', '-c', '-o', root / 'one.o'], input='int one(void) { return 1; }', text=True, check=True)
            (root / 'main.crk').write_text('extern "C" fn one() -> i32;\nfn main() { unsafe { print(one()) } }\n')
            for options in ((), ('--release',)):
                with self.subTest(options=options):
                    done = subprocess.run([sys.executable, Path(__file__).resolve().parents[1] / 'crank', 'build', 'main.crk', '--target', 'native',
                                           '--foreign-object', 'one.o', '-o', 'out', '--reproduce-check', *options],
                                          cwd=root, capture_output=True, text=True, timeout=300)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertNotIn('module.native.json', json.loads((root / 'out/build.json').read_text())['outputs'])


if __name__ == '__main__':
    unittest.main()
