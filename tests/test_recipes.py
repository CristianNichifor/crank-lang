"""The recipes of docs/guides/calling-crank.md, built and run as written, and what --emit c promises."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = (ROOT / 'docs/guides/calling-crank.md').read_text()
COMPILERS = [compiler for compiler in ('gcc', 'clang') if shutil.which(compiler)]
GCC_13 = shutil.which('gcc') and int(subprocess.run(['gcc', '-dumpversion'], capture_output=True, text=True).stdout.split('.')[0]) >= 13


def section(title):
    """(files by name, shell commands) of one section of the page."""
    text = re.search(rf'^## {re.escape(title)}\n(.*?)(?=^## |\Z)', PAGE, re.M | re.S)[1]
    files = {name: body for name, body in re.findall(r'^\*\*`([^`]+)`\*\*\n\n```\w+[^\n]*\n(.*?)^```$', text, re.M | re.S)}
    return files, ''.join(re.findall(r'^```sh\n(.*?)^```$', text, re.M | re.S))


class Workspace(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'project'
        bin_folder = Path(temporary.name) / 'bin'
        bin_folder.mkdir()
        self.root.mkdir()
        crank = bin_folder / 'crank'
        crank.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "crank.py"}" "$@"\n')
        crank.chmod(0o755)
        self.path = bin_folder

    def write(self, files):
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)

    def shell(self, command, expected=0):
        result = subprocess.run(['bash', '-ec', f'export PATH="{self.path}:{Path(sys.executable).parent}:$PATH"\n{command}'],
                                cwd=self.root, capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout + result.stderr if expected else result.stdout


class RecipeTests(Workspace):
    def recipe(self, title, *tools):
        missing = [tool for tool in tools if not shutil.which(tool)]
        if missing: self.skipTest(f'{", ".join(missing)} not installed')
        files, commands = section(title)
        shared = section('make')[0] if title == 'CMake' else {}  # main.c
        self.write(section('The library')[0] | shared | files)
        self.assertEqual(self.shell(commands).splitlines()[-1], '11e60398')
        return commands

    def rebuilds(self, commands):
        """A module that checksum.crk starts to import is a dependency from then on."""
        # Apple's /usr/bin/make compares whole seconds. A script editing
        # inputs immediately after generation can fall in the same tick.
        def next_edit():
            if sys.platform == 'darwin':
                time.sleep(1.01)
        source = self.root / 'checksum.crk'
        next_edit()
        self.write({'prime.crk': 'pub const PRIME: u32 = 65521\n'})
        source.write_text('import prime.{PRIME}\n\n' + source.read_text().replace('65521', 'PRIME'))
        self.assertEqual(self.shell(commands).splitlines()[-1], '11e60398')
        next_edit()
        self.write({'prime.crk': 'pub const PRIME: u32 = 251\n'})
        self.assertNotEqual(self.shell(commands).splitlines()[-1], '11e60398')

    def test_make(self):
        commands = self.recipe('make', 'make', 'cc')
        self.assertIn('up to date', self.shell('make'))
        self.rebuilds(commands)

    def test_cxx23(self): self.recipe('C++23', 'clang++', 'cc')

    def test_cmake(self):
        self.rebuilds(self.recipe('CMake', 'cmake', 'cc', 'make'))

    def test_cargo(self):
        self.rebuilds(self.recipe('Cargo', 'cargo', 'cc', 'clang'))

    def test_zig(self):
        version = subprocess.run(['zig', 'version'], capture_output=True, text=True).stdout if shutil.which('zig') else ''
        if not version.startswith('0.17.'): self.skipTest('Zig 0.17 not installed')
        self.recipe('zig build', 'zig')

    def test_go(self): self.recipe('Go with cgo', 'go', 'cc')

    def test_python_wheel(self):
        if subprocess.run([sys.executable, '-m', 'pip', '--version'], capture_output=True).returncode: self.skipTest('pip not installed')
        self.recipe('Python wheel', 'cc')


class EmitCTests(Workspace):
    def test_release_emits_c_and_build_facts_without_a_c_compiler(self):
        self.write(section('The library')[0])
        self.shell(f'PATH="{self.path}:/nowhere"; crank build checksum.crk --emit c --release -o out')
        self.assertEqual(sorted(path.name for path in (self.root / 'out').iterdir()), ['build.json', 'module.c', 'module.d', 'module.h', 'module.hpp'])
        self.assertNotIn(str(self.root), (self.root / 'out/module.c').read_text())

    def test_the_dependency_file_survives_odd_names_and_names_the_config(self):
        self.write({'crank.toml': '[permissions]\nproject = []\n', 'a b/$x#.crk': 'export extern "C" fn one() -> i32 { return 1 }\n',
                    'Makefile': "out/module.c:\n\tcrank build 'a b/$$x#.crk' --emit c -o out\n-include out/module.d\n"})
        self.shell("crank build 'a b/$x#.crk' --emit c -o out")
        text = (self.root / 'out/module.d').read_text()
        self.assertTrue(text.startswith('out/module.c out/module.h:'), text)
        self.assertIn(str(self.root.resolve() / 'crank.toml'), text)
        self.assertIn('/a\\ b/$$x\\#.crk', text)
        if shutil.which('make'):
            self.assertIn('up to date', self.shell('make out/module.c'))
            # Some make versions compare only whole seconds. Give each
            # input a distinct timestamp in the past so each change alone
            # must trigger the rule, even on a fast builder.
            target = self.root / 'out/module.c'
            inputs = (self.root / 'a b/$x#.crk', self.root / 'crank.toml')
            stamp = int(target.stat().st_mtime)
            for changed in inputs:
                with self.subTest(changed=changed.name):
                    os.utime(target, (stamp - 4, stamp - 4))
                    for path in inputs:
                        when = stamp - 2 if path == changed else stamp - 6
                        os.utime(path, (when, when))
                    self.assertIn('crank build', self.shell('make out/module.c'))
                    self.assertIn('up to date', self.shell('make out/module.c'))

    def test_emitted_programs_compile_as_c11(self):
        for source in ('telemetry', 'format-float', 'numeric', 'packet-report'):
            self.shell(f'crank build {ROOT}/examples/{source}.crk --emit c --release -o {source}')
            for compiler in COMPILERS:
                if compiler == 'gcc' and not GCC_13: continue
                with self.subTest(source=source, compiler=compiler):
                    self.shell(f'{compiler} -std=c11 -O2 -Wall -Werror -Wno-unused {source}/module.c -lm -o {source}/{compiler}')

    def test_floats_are_not_fused_under_std_c11(self):
        cpu = Path('/proc/cpuinfo')
        if not cpu.is_file() or ' fma ' not in cpu.read_text(): self.skipTest('needs an x86-64 processor with FMA')
        self.write({'mul.crk': 'export extern "C" fn muladd(a: f64, b: f64, c: f64) -> f64 { return a * b + c }\n',
                    'main.c': '#include "out/module.h"\nint main(int n, char **v) { volatile double a = 1.1, p = a * a; (void)v; return muladd(a, a, -p) != 0; }\n'})
        self.shell('crank build mul.crk --emit c --release -o out')
        for compiler in COMPILERS: self.shell(f'{compiler} -std=c11 -O2 -mfma main.c out/module.c -o {compiler}-app && ./{compiler}-app')

    @unittest.skipUnless(COMPILERS, 'a C compiler required')
    def test_two_static_modules_link_into_one_program(self):
        if 'clang' not in COMPILERS: self.skipTest('clang not installed')
        for name, least in (('one', 5), ('two', 10)):
            self.write({f'{name}.crk': f'error Bad {{ Small = "under {least}" }}\n'
                                       f'export extern "C" fn {name}(x: i32) -> Bad!i32 {{ if x < {least} {{ fail Bad.Small }} return x * 2 }}\n'})
            self.shell(f'crank build {name}.crk --native-artifact static -o {name}')
        self.write({'main.c': '''#include "one/module.h"
#include "two/module.h"
#include <string.h>
int main(void) {
    int32_t a = 0, b = 0;
    return one(5, &a) || two(a, &b) || b != 20 || two(9, &b) != two_Bad_Small || one(4, &a) != one_Bad_Small
        || strcmp(one_Bad_message(1), "under 5") || strcmp(two_Bad_message(1), "under 10");
}
'''})
        for compiler in COMPILERS: self.shell(f'{compiler} main.c one/libmodule.a two/libmodule.a -o {compiler}-app && ./{compiler}-app')

    def test_an_import_is_left_to_the_build_that_links(self):
        self.write({'cube.crk': 'extern "C" fn square(x: i32) -> i32;\nexport extern "C" fn cube(x: i32) -> i32 { unsafe { return square(x) * x } }\n',
                    'main.c': 'int cube(int);\nint square(int x) { return x * x; }\nint main(void) { return cube(3) != 27; }\n'})
        self.shell('crank build cube.crk --emit c -o out; crank build cube.crk --native-artifact static -o static')
        for compiler in COMPILERS: self.shell(f'{compiler} main.c out/module.c -o a && ./a; {compiler} main.c static/libmodule.a -o b && ./b')

    def test_options_that_need_a_link_are_refused(self):
        self.write({'main.crk': 'fn main() {}\n', 'one.crk': 'export extern "C" fn one() -> i32 { return 1 }\n'})
        for options, message in (('one.crk --emit c --link-library c', 'links nothing'), ('one.crk --emit c --native-artifact shared', 'runs no C compiler'),
                                 ('one.crk --emit c --target wasm', '--emit c'), ('one.crk --native-artifact static --native-lto thin', '--native-lto none'),
                                 ('main.crk --native-artifact static', 'remove main')):
            with self.subTest(options=options):
                self.assertIn(message, self.shell(f'crank build {options} -o out', expected=1))
                self.assertFalse((self.root / 'out').exists())


if __name__ == '__main__':
    unittest.main()
