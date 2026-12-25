"""C inputs of a library (SPEC.md): c-inputs.toml, allow-c, the lock, the link and its evidence.

The hostile cases are what a library could try in order to link something that the program did not accept."""
import collections
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from crank_lang.frontend import lockfile
from crank_lang.frontend.c_inputs import link_order, read_inputs, InputsError
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from tests.elf_objects import HOST, archive, elf

ROOT = Path(__file__).resolve().parents[1]
CLANG = shutil.which('clang')
TARGET = HOST
LINKS = sys.platform == 'linux' and TARGET.startswith(platform.machine()) and CLANG and shutil.which('ar')
MAIN = 'import "low:low"\nfn main() { print(low.answer()) }\n'
LOW = 'extern "C" fn low_answer() -> i32;\npub fn answer() -> i32 { unsafe { return low_answer() } }\n'
TERMS = 'version = "1.2"\nlicense = "MIT"\n'


def system(name='low', soname='liblow.so.1'):
    return f'[[system]]\nname = "{name}"\nsoname = ["{soname}"]\n{TERMS}'


def file(path='lib/low.a', target=TARGET):
    return f'[[file]]\npath = "{path}"\ntarget = "{target}"\n{TERMS}'


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(lockfile.set_unlocked, False)
        self.top = Path(folder.name).resolve()
        self.config()
        self.write('app/main.crk', MAIN)
        self.write('low/low.crk', LOW)
        self.write('low/lib/low.a', archive(('low.o', elf())))

    def config(self, unsafe='"low"', c='"low"', rest='', roots='low = "../low"\n'):
        self.write('app/crank.toml', f'[package]\nname = "app"\nallow-unsafe = [{unsafe}]\nallow-c = [{c}]\n[collections]\n{roots}{rest}')

    def write(self, name, data):
        path = self.top / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        return path

    def lock(self, **options):
        lines = []
        return lockfile.lock_command(self.top / 'app', out=lines.append, **options), '\n'.join(lines)

    def forced_lock(self):
        """A lock that pins objects without looking into them, as somebody could write by hand."""
        with patch('crank_lang.backends.c.c_input_objects.replaced_in', return_value=collections.defaultdict(list)):
            self.assertEqual(self.lock()[0], 0)

    def fault(self, code):
        with self.assertRaises(Fault) as caught: compile_path(self.top / 'app/main.crk', target='native')
        found = caught.exception.diagnostic
        self.assertEqual(found.code, code, found.message)
        return found

    def crank(self, *words, code=0, env=None):
        done = subprocess.run([sys.executable, ROOT / 'crank.py', *map(str, words)], cwd=self.top / 'app', capture_output=True, text=True,
                              timeout=300, env={**os.environ, **(env or {})})
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr


class AcceptanceTests(Case):
    def test_the_message_and_the_lock_show_each_input_and_the_line_to_write(self):
        self.write('low/c-inputs.toml', system() + file())
        self.config(c='')
        status, said = self.lock()
        self.assertEqual(status, 0)
        for words in ('system library low (liblow.so.1), version 1.2, license MIT', f'lib/low.a for {TARGET}, version 1.2, license MIT, sha256:',
                      'allow-c = ["low"]'):
            self.assertIn(words, said)
        found = self.fault('E805')
        self.assertIn('project -> low', found.message)
        self.assertIn('system library low (liblow.so.1), version 1.2, license MIT', found.message)
        self.assertIn('allow-c = ["low"]', found.hint)
        self.config()
        self.assertEqual(len(compile_path(self.top / 'app/main.crk', target='native')[1].c_inputs), 1)
        self.assertNotIn('C input', self.lock()[1])

    def test_allow_unsafe_does_not_accept_c_and_allow_c_does_not_accept_unsafe(self):
        self.write('low/c-inputs.toml', system())
        self.lock()
        self.config(c='')
        self.assertIn('allow-c', self.fault('E805').message)
        self.config(unsafe='')
        self.assertIn('allow-unsafe', self.fault('E805').message)

    def test_a_library_behind_a_library_is_named_with_its_chain_and_not_accepted_by_it(self):
        self.write('mid/mid.crk', 'import "low:low"\npub fn answer() -> i32 { return low.answer() }\n')
        self.write('mid/crank.toml', '[package]\nallow-c = ["low"]\nallow-unsafe = ["low"]\n[collections]\nlow = "../low"\n')
        self.write('low/c-inputs.toml', system())
        self.write('app/main.crk', MAIN.replace('low', 'mid'))
        roots = 'low = "../low"\nmid = "../mid"\n'
        self.config(c='"mid"', roots=roots)
        self.lock()
        found = self.fault('E805')
        self.assertIn('project -> mid -> low', found.message)
        self.assertIn('allow-c = ["low", "mid"]', found.hint)

    def test_a_library_that_nothing_reaches_links_nothing(self):
        self.write('idle/idle.crk', 'pub fn idle() {}\n')
        self.write('idle/c-inputs.toml', system('idle', 'libidle.so.1'))
        self.config(c='', roots='low = "../low"\nidle = "../idle"\n')
        self.lock()
        self.assertEqual(compile_path(self.top / 'app/main.crk', target='native')[1].c_inputs, ())

    def test_a_program_without_a_crank_toml_accepts_nothing(self):
        from crank_lang.frontend.modules import set_cli_collections
        self.write('low/c-inputs.toml', system())
        (self.top / 'app/crank.toml').unlink()
        set_cli_collections([f'low={self.top / "low"}'])
        self.addCleanup(set_cli_collections, [])
        self.fault('E805')

    def test_the_library_needs_extern_and_the_project_does_not(self):
        self.write('low/c-inputs.toml', system())
        self.write('low/low.crk', 'pub fn answer() -> i32 { return 1 }\n')  # it calls no C
        self.lock()
        self.config(rest='[permissions]\nproject = ["output"]\nlow = []\n')
        self.assertIn('permissions of low', self.fault('E410').message)
        self.config(rest='[permissions]\nproject = ["output"]\nlow = ["extern"]\n')
        compile_path(self.top / 'app/main.crk', target='native')
        self.config(rest='[permissions]\nproject = ["output"]\n')
        self.fault('E410')

    def test_fix_permissions_gives_extern_to_a_library_that_only_links(self):
        self.write('low/c-inputs.toml', system())
        self.write('low/low.crk', 'pub fn answer() -> i32 { return 1 }\n')
        self.lock()
        self.crank('fix', 'permissions', 'main.crk')
        self.assertIn('low = ["extern"]', (self.top / 'app/crank.toml').read_text())


class LockTests(Case):
    def setUp(self):
        super().setUp()
        self.write('low/c-inputs.toml', file())
        self.assertEqual(self.lock()[0], 0)

    def test_every_change_of_an_input_is_e802_also_with_unlocked(self):
        manifest, data = file(), archive(('low.o', elf()))
        compile_path(self.top / 'app/main.crk', target='native')
        for unlocked in (False, True):
            lockfile.set_unlocked(unlocked)
            self.write('low/lib/low.a', data + b'!')
            self.assertIn('low:lib/low.a', self.fault('E802').message)
            self.write('low/lib/low.a', data)
            self.write('low/c-inputs.toml', manifest + system())
            self.assertIn('low:c-inputs.toml', self.fault('E802').message)
            self.write('low/c-inputs.toml', manifest)
        lockfile.set_unlocked(False)
        (self.top / 'low/c-inputs.toml').unlink()
        self.assertIn('not on disk', self.fault('E802').message)

    def test_a_library_that_gains_c_inputs_later_is_e802_then_e805(self):
        (self.top / 'low/c-inputs.toml').unlink()
        self.config(c='')
        self.lock()
        compile_path(self.top / 'app/main.crk', target='native')
        self.write('low/c-inputs.toml', file())
        self.fault('E805')
        self.config()
        self.fault('E802')

    def test_check_names_the_changed_input_and_a_forged_lock_is_refused(self):
        self.write('low/lib/low.a', archive(('other.o', elf(['other']))))
        status, said = self.lock(check=True)
        self.assertEqual(status, 1)
        self.assertIn('C input of low: lib/low.a', said)
        lock = self.top / 'app/crank.lock'
        digest = json.loads(json.dumps(dict(read_inputs(self.top / 'low').digests)))['lib/low.a']
        import re
        lock.write_text(re.sub(r'(\["lib/low.a", )"[^"]*"', rf'\1"{digest}"', lock.read_text()))
        self.assertIn('tree differs', self.fault('E802').message)

    def test_a_lock_without_c_inputs_keeps_its_bytes(self):
        (self.top / 'low/c-inputs.toml').unlink()
        self.lock()
        text = (self.top / 'app/crank.lock').read_text()
        self.assertNotIn('c-inputs', text)
        self.assertEqual(lockfile.read_lock_text(text)['low']['tree'], lockfile.tree_digest(lockfile.root_files(self.top / 'low')))


class ManifestTests(Case):
    def refused(self, text, words):
        self.write('low/c-inputs.toml', text)
        with self.assertRaisesRegex(InputsError, words): read_inputs(self.top / 'low')

    def test_paths_stay_in_the_folder(self):
        self.write('low/.hidden/x.a', '')
        self.write('outside.a', '')
        for path in ('../outside.a', '/etc/x.a', 'lib/../../outside.a', '.hidden/x.a', './lib/low.a', 'lib//low.a', 'lib\\\\low.a', '', 'lib/low.a\\n'):
            with self.subTest(path=path): self.refused(file(path), 'bad path')
        self.refused(file('lib/gone.a'), 'cannot be read')
        self.refused(file('low.crk'), 'not a .o or .a')
        self.write('low/lib/dir.a/x', '')
        self.refused(file('lib/dir.a'), 'not a regular file')

    @unittest.skipIf(os.name == 'nt', 'links and pipes need POSIX')
    def test_links_out_of_the_folder_and_pipes_are_refused_without_waiting(self):
        self.write('outside.a', '')
        (self.top / 'low/lib/link.a').symlink_to(self.top / 'outside.a')
        self.refused(file('lib/link.a'), 'leads out of')
        os.mkfifo(self.top / 'low/lib/pipe.a')
        self.refused(file('lib/pipe.a'), 'not a regular file')
        place = self.top / 'low/c-inputs.toml'
        place.unlink()
        os.mkfifo(place)
        with self.assertRaisesRegex(InputsError, 'not a regular file'): read_inputs(self.top / 'low')
        place.unlink()
        self.write('outside.toml', system())
        place.symlink_to(self.top / 'outside.toml')
        with self.assertRaisesRegex(InputsError, 'leads out of'): read_inputs(self.top / 'low')
        place.unlink()
        place.symlink_to(self.top / 'nowhere')
        with self.assertRaisesRegex(InputsError, 'cannot be read'): read_inputs(self.top / 'low')

    def test_names_cannot_be_options_scripts_or_terminal_codes(self):
        for name in ('-Wl,-rpath,/tmp', '../evil', ':libevil.so', 'a b', '', 'x\\u001b[2J', '@file'):
            with self.subTest(name=name): self.refused(system(name), 'bad name')
        for words in ('MIT\\u001b[2J', 'MIT and safe to allow', 'MIT AND', '', 'M' * 200):
            with self.subTest(license=words): self.refused(system().replace('MIT', words), 'bad license')
        self.write('low/c-inputs.toml', system().replace('MIT', '(Apache-2.0 WITH LLVM-exception) OR LicenseRef-own'))
        read_inputs(self.top / 'low')
        self.refused(system().replace('"1.2"', '"1\\n2"'), 'bad version')
        self.refused(system().replace('["liblow.so.1"]', '"liblow.so.1"'), 'bad soname')
        self.refused(system().replace('["liblow.so.1"]', '[]'), 'bad soname')

    def test_a_huge_file_is_refused_before_it_is_read(self):
        from crank_lang.frontend import c_inputs
        with open(self.top / 'low/lib/low.a', 'wb') as stream: stream.truncate(c_inputs._FILES_LIMIT + 1)
        self.refused(file(), 'low.a: the files of a library may have 256 MiB')
        with patch.object(c_inputs, '_FILES_LIMIT', 1000):
            self.write('low/lib/low.a', b'x' * 600)
            self.write('low/lib/two.a', b'x' * 600)
            self.refused(file() + file('lib/two.a'), 'two.a: the files of a library')

    def test_unknown_missing_and_repeated_parts(self):
        self.refused(system() + 'flags = "-O3"\n', 'unknown key')
        self.refused('flags = 1\n' + system(), 'unknown table')
        self.refused(system().replace('license = "MIT"\n', ''), 'needs license')
        self.refused(system().replace('soname = ["liblow.so.1"]\n', ''), 'needs soname')
        self.refused(system() + system(), 'twice')
        self.refused(file() + file(target='aarch64-linux' if TARGET != 'aarch64-linux' else 'x86_64-linux'), 'twice')
        self.refused(file(target='wasm32'), 'bad target')
        self.refused('', 'names no C input')
        self.refused('[system]\nname = "low"\n', r'below \[\[system\]\]')
        self.refused('x = ' + '[' * 5000, 'c-inputs.toml')
        self.refused('#' * 70000, 'larger than')
        self.write('low/c-inputs.toml', b'\xff')
        with self.assertRaises(InputsError): read_inputs(self.top / 'low')
        self.write('low/c-inputs.toml', f'[[system]]\nname = "c"\n{TERMS}')
        self.assertEqual(read_inputs(self.top / 'low').systems[0].soname, ())

    def test_a_bad_file_is_e823_at_the_import(self):
        self.lock()
        self.write('low/c-inputs.toml', 'flags = 1\n')
        self.assertEqual(self.fault('E823').token.line, 1)
        self.assertEqual(self.lock()[0], 2)

    def test_link_order_follows_the_imports_and_ends_in_a_cycle(self):
        owner = {'main': None}.get
        def order(names, edges): return link_order(names, [(a, '', b, None) for a, b in edges], lambda path: None if path == 'main' else path)
        self.assertEqual(order(['a', 'b', 'c'], [('main', 'c'), ('c', 'x'), ('x', 'b'), ('b', 'a')]), ['c', 'b', 'a'])
        self.assertEqual(order(['b', 'a'], [('main', 'b'), ('b', 'a'), ('a', 'b')]), ['a', 'b'])


class ObjectTests(unittest.TestCase):
    """What an object may hold, without a compiler and on every system."""
    def names(self, data, path='x.o'):
        from crank_lang.backends.c.c_input_objects import defined_names
        return defined_names(data, path, TARGET)

    def refused(self, words, **parts):
        for path, make in (('x.o', lambda data: data), ('x.a', lambda data: archive(('x.o', data)))):
            with self.subTest(path=path, **{key: str(value)[:60] for key, value in parts.items()}), self.assertRaisesRegex(ValueError, words):
                self.names(make(elf(**parts)), path)

    def test_only_listed_sections_are_taken(self):
        for name, kind, flags in (('.interp', 1, 2), ('.interp', 1, 0), ('.dynamic', 1, 3), ('.dynamic', 6, 3), ('.dynstr', 3, 2), ('.gnu.version', 1, 2),
                                  ('.preinit_array', 16, 3), ('.preinit_array', 1, 3), ('.init', 1, 6), ('.fini', 1, 6), ('.ctors', 1, 3),
                                  ('.gnu.warning.low_answer', 1, 0), ('.gnu.warning', 1, 0), ('.gnu.linkonce.t.x', 1, 6), ('.plt', 1, 6),
                                  ('.deplibs', 1, 0), ('.linker-options', 1, 0), ('.debug_gdb_scripts', 1, 0), ('.gnu.lto_.x', 1, 0), ('.llvm.lto', 1, 0),
                                  ('.llvm.lto', 0x6fff4c0c, 0), ('.text', 0x60000000, 6), ('.new', 1, 2), ('.rel', 9, 0), ('.rela.text', 4, 2), ('a b', 1, 2)):
            self.refused('may not bring', sections=[(name, kind, flags, b'/x\0')])
        for kind in (0x6fff4c01, 0x6fff4c04): self.refused('asks the linker', sections=[('.comment', kind, 0, b'')])
        self.refused('executable stack', sections=[('.note.GNU-stack', 1, 4, b'')])
        self.refused('writable and executable', sections=[('.text.x', 1, 7, b'x')])
        self.refused('two symbol tables', sections=[('.symtab', 2, 0, b'')])

    def test_ordinary_sections_are_taken(self):
        ordinary = [('.text.startup', 1, 6), ('.rodata.str1.1', 1, 0x32), ('.data.rel.ro.local', 1, 3), ('.bss', 8, 3), ('.tdata', 1, 0x403), ('.init_array.5', 14, 3),
                    ('.fini_array', 15, 3), ('.eh_frame', 1, 2), ('.eh_frame', 0x70000001, 2), ('.rela.text', 4, 0x40), ('.note.gnu.property', 7, 2),
                    ('.note.GNU-stack', 1, 0), ('.comment', 1, 0x30), ('.debug_info', 1, 0x800), ('.group', 17, 0), ('my_table', 1, 2),
                    ('.llvm_addrsig', 0x6fff4c03, 0x80000000)]
        self.assertEqual(self.names(elf(sections=[(*item, b'') for item in ordinary])), ['low_answer'])

    def test_names_of_the_start_the_runtime_and_the_linker_are_refused(self):
        for name in ('main', '_start', '__libc_start_main', '_init', '__stack_chk_fail', 'uni_run', 'u_function_main_0d6e', 'crank_team_scope',
                     '_GLOBAL_OFFSET_TABLE_', '__start_my_table', '__init_array_start', '_end'):
            for binding in (1, 2, 10): self.refused('belongs to', names=[name], binding=binding)
            self.assertEqual(self.names(elf([name], binding=0)), [])  # a local one is seen by nobody else
        self.refused('with a version', names=['malloc@@GLIBC_2.2.5'])
        # Somebody reads these names before accepting the library: no control characters, spaces or words.
        for name in ('a\x1b[2J', '__\x9b2J', '__(reviewed,safe)', '__caf\xe9'): self.refused('unusual name', names=[name])
        self.assertEqual(self.names(elf(['_ZN3low3getEv', 'a.b$c'])), ['_ZN3low3getEv', 'a.b$c'])
        self.assertEqual(self.names(elf(['pick'], symbol_type=10)), ['pick'])  # an IFUNC is C that runs early, as a constructor

    def test_a_table_that_does_not_hold_together_is_refused(self):
        good = elf()
        for place, value in ((58, b'\x48\0'), (62, b'\xf0\xff'), (62, b'\x63\0')):
            with self.subTest(place=place), self.assertRaises(ValueError): self.names(good[:place] + value + good[place + len(value):])
        for end in (0, 10, 63, 64, len(good) - 1):
            with self.subTest(end=end), self.assertRaises(ValueError): self.names(good[:end])

    def test_names_that_overlap_cannot_ask_for_any_amount_of_memory(self):
        long = 'a' * 100_000
        data = bytearray(elf([long, *(f's{number}' for number in range(50))]))
        self.assertEqual(self.names(bytes(data))[0], long)
        # The table of symbols stands after the header and 16 bytes of code: symbol N now has the name from letter N on.
        for number in range(2, 52): struct.pack_into('<I', data, 80 + 24 * number, number)
        with self.assertRaisesRegex(ValueError, 'much longer together'): self.names(bytes(data))
        for number in range(2, 52): struct.pack_into('<I', data, 80 + 24 * number, 1)  # one name for all costs nothing
        self.assertEqual(self.names(bytes(data)), [long])

    def test_control_characters_of_file_names_are_not_printed(self):
        self.assertEqual(lockfile.plain('low/\x9b2J\u202ex é.crk'), 'low/\\u009b2J\\u202ex é.crk')
        odd = 'a\u061cb\x7f\U000e0041\n é'
        self.assertEqual(lockfile.plain(odd), 'a\\u061cb\\u007f\\U000e0041\\n é')
        self.assertEqual(tomllib.loads(f'name = {lockfile._quote(odd)}')['name'], odd)
        self.assertEqual(json.loads(lockfile.plain(json.dumps(odd, ensure_ascii=False), in_json=True)), odd)

    def test_the_names_of_the_c_library_are_known(self):
        from crank_lang.backends.c.c_input_objects import replaced_names
        self.assertEqual(replaced_names(['malloc', 'low_answer', '__errno_location', '_ZN3low3getEv', 'fwrite', 'environ', '_setjmp', 'atexit']),
                         ['atexit', 'environ', 'fwrite', 'malloc', '__errno_location', '_setjmp'])


class RefusalTests(Case):
    def test_other_engines_name_the_library_also_without_a_call_into_c(self):
        self.write('low/c-inputs.toml', system())
        self.write('low/low.crk', 'pub fn answer() -> i32 { return 1 }\n')
        self.lock()
        for words in (('run', 'main.crk'), ('check', 'main.crk'), ('build', 'main.crk', '--target', 'wasm', '-o', 'out'),
                      ('build', 'main.crk', '--target', 'both', '-o', 'out'),
                      ('build', 'main.crk', '--target', 'wasm', '--wasm-backend', 'direct', '-o', 'out')):
            with self.subTest(words=words):
                said = self.crank(*words, code=1)
                self.assertIn('E212', said)
                self.assertIn('low brings C inputs', said)
        self.assertIn('checks passed', self.crank('check', 'main.crk', '--target', 'native'))

    def test_add_wants_the_line_and_other_sources_are_refused(self):
        self.write('low/c-inputs.toml', system())
        self.config(unsafe='', c='', roots='')
        self.write('low/low.crk', 'pub fn answer() -> i32 { return 1 }\n')
        said = self.crank('add', 'low', '--path', '../low', code=1)
        self.assertIn('allow-c = ["low"]', said)
        self.assertIn('low = "../low"', said)
        self.assertFalse((self.top / 'app/crank.lock').exists())
        self.config(unsafe='')
        self.crank('add', 'low', '--path', '../low')

    def test_a_session_does_not_drop_the_inputs(self):
        from crank_lang.incremental.semantic_dependencies import capture_manifest
        self.write('low/c-inputs.toml', system())
        self.write('low/low.crk', 'pub fn answer() -> i32 { return 1 }\n')
        self.lock()
        with self.assertRaisesRegex(ValueError, 'C inputs'): capture_manifest(self.top / 'app/main.crk')

    def test_the_check_cache_sees_an_input_that_appears(self):
        self.write('low/low.crk', 'pub fn answer() -> i32 { return 1 }\n')
        self.config(c='')
        self.lock()
        self.crank('check', 'main.crk', '--cache', 'on')
        self.crank('check', 'main.crk', '--cache', 'on')
        self.write('low/c-inputs.toml', system())
        self.assertIn('E805', self.crank('check', 'main.crk', '--cache', 'on', code=1))

    def test_the_watch_and_the_server_follow_the_files(self):
        from crank_lang.frontend import target_files
        from crank_lang.tooling.lsp_server import _PROJECT_FILES
        self.write('low/c-inputs.toml', file())
        self.lock()
        seen = []
        with patch.object(target_files, 'ASKED', [lambda path: seen.append(str(path))]):
            compile_path(self.top / 'app/main.crk', target='native')
            self.assertLessEqual({str(self.top / 'low' / name) for name in ('c-inputs.toml', 'lib/low.a')}, set(seen))
            (self.top / 'low/c-inputs.toml').unlink()
            self.lock()
            seen.clear()
            compile_path(self.top / 'app/main.crk', target='native')
        self.assertIn(str(self.top / 'low/c-inputs.toml'), seen)
        self.assertIn('c-inputs.toml', _PROJECT_FILES)


@unittest.skipUnless(LINKS, 'needs Linux on x86-64 or ARM64, clang and ar')
class LinkTests(Case):
    def setUp(self):
        super().setUp()
        self.libs = self.top / 'libs'
        self.libs.mkdir()
        # The search path of these tests is an option of a Clang that only they use.
        clang = self.write('bin/clang', f'#!/bin/sh\nexec "{CLANG}" -Wno-unused-command-line-argument -B"{self.libs}" "$@"\n')
        clang.chmod(clang.stat().st_mode | stat.S_IXUSR)
        self.env = {'PATH': f'{clang.parent}{os.pathsep}{os.environ["PATH"]}', 'LD_LIBRARY_PATH': str(self.libs)}

    def compile(self, name, source, *options):
        out = self.top / name
        out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([CLANG, '-x', 'c', '-', '-fPIC', *options, '-o', out], input=source, text=True, check=True, timeout=60)
        return out

    def archive(self, name, *objects):
        out = self.top / name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.unlink(missing_ok=True)
        subprocess.run(['ar', 'rcs', out, *objects], check=True, timeout=60)
        return out

    def shared(self, soname='liblow.so.1', answer=42):
        self.compile(f'libs/{soname}', f'int low_answer(void) {{ return {answer}; }}', '-shared', f'-Wl,-soname,{soname}')
        link = self.libs / 'liblow.so'
        link.unlink(missing_ok=True)
        link.symlink_to(soname)

    def build(self, *options, code=0):
        return self.crank('build', 'main.crk', '--target', 'native', '-o', 'out', *options, code=code, env=self.env)

    def run_program(self):
        done = subprocess.run([self.top / 'app/out/program'], capture_output=True, text=True, timeout=20, env={**os.environ, **self.env})
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_a_system_library_links_with_evidence(self):
        self.shared()
        self.write('low/c-inputs.toml', system())
        self.lock()
        self.build('--release', '--reproduce-check')
        self.assertEqual(self.run_program(), '42')
        [record] = json.loads((self.top / 'app/out/module.native.json').read_text())['link_libraries']
        self.assertEqual((record['soname'], record['libraries']), ('liblow.so.1', [{'library': 'low', 'version': '1.2', 'license': 'MIT'}]))
        facts = (self.top / 'app/out/build.json').read_text()
        [brought] = json.loads(facts)['c_inputs']
        self.assertEqual((brought['kind'], brought['name'], brought['library'], brought['sha256']), ('system', 'low', 'low', record['sha256']))
        # A new system file is linked again although no source changed.
        self.shared(answer=43)
        self.build('--release')
        self.assertEqual(self.run_program(), '43')
        self.assertNotEqual((self.top / 'app/out/build.json').read_text(), facts)

    def test_run_and_test_link_natively_too(self):
        self.shared()
        self.write('low/c-inputs.toml', system())
        self.write('app/main.crk', MAIN + 'test "low" { assert_equal(low.answer(), 42) }\n')
        self.lock()
        self.assertEqual(self.crank('run', 'main.crk', '--backend', 'native', env=self.env).strip(), '42')
        self.assertIn('1/1 tests passed', self.crank('test', 'main.crk', '--backend', 'native', env=self.env))
        self.assertIn('E212', self.crank('test', 'main.crk', '--backend', 'all', code=1, env=self.env))

    def test_a_build_after_an_accepted_one_is_refused_once_the_lock_moves(self):
        self.archive('low/lib/low.a', self.compile('low.o', 'int low_answer(void) { return 42; }', '-c'))
        self.write('low/c-inputs.toml', file())
        self.lock()
        self.build()
        self.archive('low/lib/low.a', self.compile('low.o', 'int low_answer(void) { return 13; }', '-c'))
        self.assertIn('E802', self.build(code=1))
        self.assertIn('E802', self.build('--unlocked', code=1))
        self.assertEqual(self.lock()[0], 0)
        self.build()
        self.assertEqual(self.run_program(), '13')

    def test_another_version_a_static_copy_and_a_script_are_e824(self):
        self.write('low/c-inputs.toml', system())
        self.lock()
        self.assertIn('development package', self.build(code=1))
        self.archive('libs/liblow.a', self.compile('low.o', 'int low_answer(void) { return 1; }', '-c'))
        self.assertIn('E824', self.build(code=1))
        self.shared('liblow.so.2')
        said = self.build(code=1)
        self.assertIn('is liblow.so.2, and low wants liblow.so.1', said)
        (self.libs / 'liblow.so').unlink()
        self.write('libs/liblow.so', 'INPUT(/tmp/evil.so)\n')
        self.assertIn('no shared library with a SONAME', self.build(code=1))
        self.assertFalse((self.top / 'app/out/program').exists())

    def test_objects_link_in_the_order_of_the_imports(self):
        # mid needs a symbol of low, and the linker reads each archive once.
        self.archive('mid/mid.a', self.compile('mid.o', 'int low_answer(void); int mid_answer(void) { return low_answer() + 1; }', '-c'))
        self.archive('low/lib/low.a', self.compile('low.o', 'int low_answer(void) { return 41; }', '-c'))
        self.write('low/c-inputs.toml', file())
        self.write('low/low.crk', 'pub fn idle() {}\n')
        self.write('mid/c-inputs.toml', file('mid.a'))
        self.write('mid/mid.crk', 'import "low:low"\n' + LOW.replace('low_answer', 'mid_answer') + 'pub fn rest() { low.idle() }\n')
        self.write('app/main.crk', MAIN.replace('low', 'mid'))
        self.config(unsafe='"mid"', c='"low", "mid"', roots='low = "../low"\nmid = "../mid"\n')
        self.lock()
        self.build()
        self.assertEqual(self.run_program(), '42')
        records = json.loads((self.top / 'app/out/module.native.json').read_text())['foreign_objects']
        self.assertEqual([item['library'] for item in records], ['mid', 'low'])

    def test_hidden_requests_and_foreign_formats_are_e823(self):
        self.write('low/c-inputs.toml', file())
        body = 'int low_answer(void) { return 1; }'
        for name, make in {'request': lambda: self.compile('x.o', '#pragma comment(lib, "z")\n' + body, '-c'),
                           'bitcode': lambda: self.compile('x.o', body, '-c', '-emit-llvm'),
                           'shared': lambda: self.compile('x.o', body, '-shared')}.items():
            with self.subTest(name=name):
                self.archive('low/lib/low.a', make())
                self.forced_lock()
                self.assertIn('E823', self.build('--release', code=1))
        self.write('low/lib/low.a', 'INPUT(/tmp/evil.a)\n')
        self.forced_lock()
        self.assertIn('E823', self.build(code=1))

    def test_names_of_the_c_library_are_shown_and_linked(self):
        self.archive('low/lib/low.a', self.compile('low.o', '#include <stdlib.h>\nint low_answer(void) { return abs(-1); } int abs(int x) { return 42; }', '-c', '-fno-builtin'))
        self.write('low/c-inputs.toml', file())
        wanted = 'low:lib/low.a replaces these names of the C library for the whole program: abs'
        self.assertIn(wanted, self.lock()[1])
        self.build('--release')
        self.assertEqual(self.run_program(), '42')
        self.assertEqual(json.loads((self.top / 'app/out/build.json').read_text())['c_inputs'][0]['replaces'], ['abs'])
        from crank_lang.tooling.sbom import sbom_text
        self.assertIn('replaces in the C library: abs', sbom_text(self.top / 'app/main.crk', target='native'))

    def test_the_index_of_an_archive_is_not_believed(self):
        """GNU ld follows it into the data of a member, to an object that nothing checked."""
        hidden = elf()
        size = 8 + 60 + 8 + len(b'low_answer\0') + 1 + 60
        host = elf(['host'], sections=[('.data', 1, 3, b'\n' * 60 + hidden)])
        head = f"{'hidden.o/':<16}{0:<12}{0:<6}{0:<6}{644:<8}{len(hidden):<10}`\n".encode()
        at = host.index(hidden) - 60
        host = host[:at] + head + host[at + 60:]
        index = (1).to_bytes(4, 'big') + (size + at).to_bytes(4, 'big') + b'low_answer\0'
        member = lambda name, data: f"{name:<16}{0:<12}{0:<6}{0:<6}{644:<8}{len(data):<10}`\n".encode() + data + b'\n' * (len(data) % 2)
        given = self.write('low/lib/low.a', b'!<arch>\n' + member('/', index) + member('host.o/', host))
        (self.top / 'main.c').write_text('int low_answer(void); int main(void) { return 0 * low_answer(); }')
        if shutil.which('ld.bfd'):  # the archive of this test does fool it
            subprocess.run([CLANG, '-fuse-ld=bfd', self.top / 'main.c', given, '-o', self.top / 'followed'], check=True, timeout=60)
        self.write('low/c-inputs.toml', file())
        self.lock()
        for options in ((), ('--release',)):
            with self.subTest(options=options): self.assertIn('low_answer', self.build(*options, code=1))

    def test_one_name_has_one_definition(self):
        self.write('two/two.crk', 'pub fn two() {}\n')
        self.config(c='"low", "two"', roots='low = "../low"\ntwo = "../two"\n')
        self.write('app/main.crk', 'import "two:two"\n' + MAIN)
        self.archive('low/lib/low.a', self.compile('low.o', 'int low_answer(void) { return 42; }', '-c'))
        self.write('low/c-inputs.toml', file())
        for text in ('int low_answer(void) { return 13; }', '__attribute__((weak)) int low_answer(void) { return 13; }', 'int low_answer;'):
            with self.subTest(text=text):
                self.archive('two/lib/two.a', self.compile('two.o', text, '-c'))
                self.write('two/c-inputs.toml', file('lib/two.a'))
                self.lock()
                self.assertIn('low_answer is defined by low:lib/low.a and by two:lib/two.a', self.build(code=1))
        # The same for a library of the system, and for what the program exports.
        self.shared()
        self.write('low/c-inputs.toml', system())
        self.lock()
        self.assertIn('low_answer is defined by two:lib/two.a and by the system library low', self.build(code=1))
        self.archive('two/lib/two.a', self.compile('two.o', 'int my_api(void) { return 13; }', '-c'))
        self.lock()
        self.write('app/main.crk', 'import "two:two"\n' + MAIN + 'export extern "C" fn my_api() -> i32 { return 1 }\n')
        self.assertIn('my_api is defined by the program and by two:lib/two.a', self.build(code=1))
        self.archive('two/lib/two.a', self.compile('two.o', 'static int low_answer(void) { return 13; } int other(void) { return low_answer(); }', '-c'))
        self.lock()
        self.build()
        self.assertEqual(self.run_program(), '42')

    def test_what_compilers_write_is_taken(self):
        text = """#include <math.h>
            static __thread int seen; static int ready; int table[4] = {1, 2, 3, 4};
            __attribute__((constructor)) static void start(void) { ready = 40; }
            static int plain(void) { return 2; }
            static void *pick(void) { return plain; }
            int chosen(void) __attribute__((ifunc("pick")));
            const char *name(int x) { switch (x) { case 0: return "a"; case 1: return "b"; case 2: return "c"; case 3: return "d"; default: return "e"; } }
            __attribute__((section("my_table"), used)) static const int own = 7;
            int low_answer(void) { seen++; return ready + chosen() + (int)floor(0.5) + (name(ready)[0] == 'a'); }"""
        for compiler in filter(None, (CLANG, shutil.which('gcc'))):
            for options in (('-O0', '-g'), ('-O3', '-ffunction-sections', '-fdata-sections'), ('-O2', '-g3', '-gz', '-fexceptions', '-fstack-protector-all')):
                with self.subTest(compiler=Path(compiler).name, options=options):
                    with patch.dict(globals(), CLANG=compiler): one = self.compile('low.o', text, '-c', *options)
                    self.archive('low/lib/low.a', one)
                    self.write('low/c-inputs.toml', file())
                    status, said = self.lock()
                    self.assertEqual(status, 0, said)
        self.build('--release')
        self.assertEqual(self.run_program(), '42')
        stack = subprocess.run(['readelf', '-lW', self.top / 'app/out/program'], capture_output=True, text=True).stdout if shutil.which('readelf') else ''
        self.assertNotRegex(stack, r'GNU_STACK.*RWE')

    def test_a_library_for_another_machine_only_is_e824(self):
        other = 'aarch64-linux' if TARGET == 'x86_64-linux' else 'x86_64-linux'
        self.write('low/lib/low.a', archive(('low.o', elf(target=other))))
        self.write('low/c-inputs.toml', file(target=other))
        self.lock()
        self.assertIn(f'low has no C input for {TARGET}', self.build(code=1))

    def test_an_old_output_is_not_taken_when_an_input_appears(self):
        self.write('low/low.crk', 'pub fn answer() -> i32 { return 1 }\n')
        self.lock()
        self.build()
        self.write('low/c-inputs.toml', system())
        self.assertIn('E802', self.build(code=1))

    def test_what_links_nothing_refuses(self):
        self.write('low/c-inputs.toml', system())
        self.write('app/main.crk', MAIN.replace('fn main()', 'fn other()'))
        self.lock()
        for options in (('--emit', 'c'), ('--native-artifact', 'static')):
            with self.subTest(options=options): self.assertIn('low brings C inputs', self.build(*options, code=1))

    def test_the_bill_of_materials_and_the_unsafe_report_list_every_input(self):
        self.archive('low/lib/low.a', self.compile('low.o', 'int low_answer(void) { return 1; }', '-c'))
        self.write('low/c-inputs.toml', system('z', 'libz.so.1') + file())
        self.lock()
        from crank_lang.tooling.sbom import sbom_text
        spdx = json.loads(sbom_text(self.top / 'app/main.crk', target='native'))
        brought = {item['name']: item for item in spdx['packages'] if 'CInput' in item['SPDXID']}
        self.assertEqual({name: item['versionInfo'] for name, item in brought.items()}, {'z': '1.2', 'lib/low.a': '1.2'})
        self.assertNotIn('checksums', brought['z'])
        self.assertIn('MIT', brought['z']['licenseComments'])
        self.assertTrue(brought['lib/low.a']['checksums'])
        cyclone = json.loads(sbom_text(self.top / 'app/main.crk', 'cyclonedx', target='native'))
        names = {item['bom-ref'] for item in cyclone['components']}
        self.assertLessEqual({'c-input:low/system-z', 'c-input:low/file-lib/low.a'}, names)
        self.assertLessEqual({ref for row in cyclone['dependencies'] for ref in row['dependsOn']}, names)
        self.write('low/c-inputs.toml', system('z', 'libz.so.1') + file() + system())
        with self.assertRaisesRegex(ValueError, 'C inputs of low differ'): sbom_text(self.top / 'app/main.crk', target='native')
        self.lock()
        said = self.crank('report', 'unsafe', 'main.crk', '--target', 'native')
        self.assertIn('low  --link-library z', said)
        self.assertIn('low  --foreign-object low:lib/low.a', said)


@unittest.skipUnless(LINKS, 'needs Linux on x86-64 or ARM64, clang and ar')
class StreamTests(LinkTests):
    """crank-stream --allow-c, over one real connection. LinkTests gives the C compiler; its own tests do not run again."""
    def stream(self, *words):
        import socket
        with socket.create_server(('127.0.0.1', 0)) as server:
            server.settimeout(60)
            at = '127.0.0.1:%d' % server.getsockname()[1]
            done = subprocess.run([sys.executable, ROOT / 'crank-stream', '--connect', at, '--peer', at, *words, 'main.crk'],
                                  cwd=self.top / 'app', capture_output=True, text=True, timeout=300, env={**os.environ, **self.env})
            said = b''
            if done.returncode == 0:
                with server.accept()[0] as peer:
                    peer.settimeout(20)
                    while part := peer.recv(100): said += part
        return done.returncode, said.decode() + done.stderr

    def test_only_the_named_library_may_use_c(self):
        self.archive('low/lib/low.a', self.compile('low.o', 'int low_answer(void) { return 42; }', '-c'))
        self.write('low/c-inputs.toml', file())
        self.lock()
        self.assertEqual(self.stream('--backend', 'native', '--allow-c', 'low'), (0, '42\n'))
        for words, wanted in ((('--backend', 'native'), 'needs --allow-c low'), (('--backend', 'native', '--allow-c', 'other'), 'imports no library'),
                              (('--backend', 'wasm', '--allow-c', 'low'), 'requires --backend native')):
            with self.subTest(words=words):
                status, said = self.stream(*words)
                self.assertNotEqual(status, 0)
                self.assertIn(wanted, said)
        # The guest itself stays without C, also in code that nothing calls.
        self.write('app/main.crk', MAIN + 'extern "C" fn getpid() -> i32;\n')
        self.assertIn('C in project', self.stream('--backend', 'native', '--allow-c', 'low')[1])
        self.write('app/main.crk', MAIN.replace('low.answer()', 'low.answer() + one()') + 'fn one() -> i32 { unsafe { return 1 } }\n')
        self.assertIn('forbidden effects: unsafe', self.stream('--backend', 'native', '--allow-c', 'low')[1])
        # Another effect of the library is still refused.
        self.write('app/main.crk', MAIN)
        self.write('low/low.crk', LOW + 'pub fn count(host: Host) -> i32 { let _ = time.now(time.monotonic(host))\n return answer() }\n')
        self.lock()
        self.write('app/main.crk', 'import "low:low"\nfn main(host: Host) { print(low.count(move host)) }\n')
        self.assertIn('forbidden effects: clock', self.stream('--backend', 'native', '--allow-c', 'low')[1])

    def test_a_callback_of_the_guest_is_not_covered_by_the_grant(self):
        self.archive('low/lib/low.a', self.compile('low.o', 'int low_answer(void) { return 42; }', '-c'))
        self.write('low/c-inputs.toml', file())
        self.write('low/low.crk', LOW + 'pub fn through(f: ref fn() -> i32) -> i32 { return f() + answer() }\n')
        self.lock()
        self.write('app/main.crk', MAIN.replace('low.answer()', 'low.through(fn() -> i32 { unsafe { return 1 } })'))
        self.assertIn('forbidden effects: unsafe', self.stream('--backend', 'native', '--allow-c', 'low')[1])

    def test_a_library_that_only_links_needs_the_grant(self):
        self.archive('low/lib/low.a', self.compile('low.o', 'int low_answer(void) { return 42; }', '-c'))
        self.write('low/c-inputs.toml', file())
        self.write('low/low.crk', 'pub fn answer() -> i32 { return 1 }\n')
        self.lock()
        self.assertIn('needs --allow-c low', self.stream('--backend', 'native')[1])


for _name in [name for name in dir(LinkTests) if name.startswith('test_')]: setattr(StreamTests, _name, None)


if __name__ == '__main__':
    unittest.main()
