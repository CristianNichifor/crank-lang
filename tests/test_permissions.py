"""The [permissions] table: E410, E414 and what a changed table invalidates."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.semantics import host_uses

ROOT = Path(__file__).resolve().parents[1]
DROP = 'import "base:cleanup"\n'
NOISY = 'pub type N { n: i32 }\nimpl cleanup.Cleanup for N { fn cleanup(self: mut Self) { print(self.n) } }\n'
SHOW = ('pub trait Show { fn show(self: Self) -> i32 }\n'
        'pub fn shown(comptime T: Type, value: T) -> i32 where T: Show { return Show.show(value) }\n')
EACH = 'pub fn each(x: i32, step: ref fn(i32) -> i32) -> i32 { return step(x) }\n'
LOUD = '(x: i32) -> i32 {\nprint(x)\nreturn x\n}'
CALL = 'fn main() { lib.act() }\n'

IDLE = 'pub fn idle() {}\n'
# One per name: (lib, main, the library that uses it). A library module has no os.args, os.env or time.cancel_after.
NAMES = {
    'files': ('import "core:dir"\nimport "core:fs"\nimport "core:host"\npub fn act(files: ref host.DirectoryAccess) -> fs.Error!void {\ntry dir.sync(files)\n}\n',
              'import "core:fs"\nfn main(host: Host) -> fs.Error!void {\ntry lib.act(host.files)\n}\n', 'lib'),
    # What is opened is closed by the project, so the library uses nothing else.
    'anywhere': ('import "core:dir"\nimport "core:fs"\nimport "core:host"\npub fn act(anywhere: ref host.AnywhereAccess) -> fs.Error!host.DirectoryAccess {\nreturn dir.open_path(anywhere, "/etc")\n}\n',
                 'import "core:dir"\nimport "core:fs"\nfn main(host: Host) -> fs.Error!void {\nlet root = try lib.act(host.anywhere)\ndir.discard(move root)\n}\n', 'lib'),
    'process': ('import "core:byte_builder"\nimport "core:host"\nimport "core:process"\npub fn act(access: ref host.ProcessAccess) -> process.Error!i32 {\nmut heap = system_allocator()\n'
                'let command = try process.command(mut heap, "true")\nmut a = try byte_builder.new(mut heap)\nmut b = try byte_builder.new(mut heap)\nreturn try process.run(access, command, mut a, mut b)\n}\n',
                'import "core:process"\nfn main(host: Host) -> process.Error!void {\nlet status = try lib.act(host.process)\n}\n', 'lib'),
    'network': ('import "core:host"\nimport "core:net"\npub fn act(system: host.Host) -> net.Error!void {\n'
                'let conn = try net.take(move system)\ntry net.close(move conn)\n}\n',
                'import "core:net"\nfn main(system: Host) -> net.Error!void { try lib.act(move system) }\n', 'lib'),
    # A library that may dial does not accept: listen stands beside network.
    'listen': ('import "core:host"\nimport "core:listener"\npub fn act(system: host.Host) -> listener.Error!void {\n'
               'let door = try listener.open(move system)\nlistener.close(move door)\n}\n',
               'import "core:listener"\nfn main(system: Host) -> listener.Error!void { try lib.act(move system) }\n', 'lib'),
    'random': ('import "core:random"\nimport "core:host"\npub fn act(access: ref host.RandomAccess) -> random.Error!void {\nmut data = [1]u8 { 0 }\ntry random.fill(access, mut data[0..1])\n}\n',
               'import "core:random"\nfn main(host: Host) -> random.Error!void {\nlet access = random.access(ref host)\ntry lib.act(ref access)\n}\n', 'lib'),
    'input': ('import "core:io"\npub error Error { include io.Error }\npub fn act() -> Error!void using IO {\nmut heap = system_allocator()\nlet t = try io.read_all(mut heap)\n}\n',
              'error Error { include lib.Error }\nfn main(host: Host) -> Error!void {\nwith IO = stdio(host) { try lib.act() }\n}\n', 'lib'),
    'output': ('pub fn act() { print(1) }\n', CALL, 'lib'),
    'args': (IDLE, 'import "base:mem"\nimport "core:host" as core_host\nerror Error { include core_host.Error, include mem.ArenaError }\nfn main(host: Host) -> Error!void {\nmut heap = system_allocator()\nmut space = try arena(mut heap, 4096)\nlet t = try os.args(host, mut space)\n}\n', 'project'),
    'env': (IDLE, 'import "base:mem"\nimport "core:host" as core_host\nerror Error { include core_host.Error, include mem.ArenaError }\nfn main(host: Host) -> Error!void {\nmut heap = system_allocator()\nmut space = try arena(mut heap, 4096)\nlet t = try os.env(host, mut space, "A")\n}\n', 'project'),
    'clock': (IDLE, 'error Error { include task.Error }\nfn act(clock: time.Clock) -> Error!void {\ntry task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {\n'
                    'time.cancel_after(tasks, clock, time.from_nanos(1000))\n}\n}\nfn main(host: Host) -> Error!void { try act(time.monotonic(host)) }\n', 'project'),
    'threads': (IDLE, 'error Error { include task.Error }\nfn act(executor: task.Executor) -> Error!void {\ntry task_scope tasks = task.scope(executor, task.Policy.fail_fast) {}\n}\n'
                      'fn main(host: Host) -> Error!void { try act(task.parallel(host)) }\n', 'project'),
    'extern': ('extern "C" fn c_work() -> i32;\npub fn act() {\nunsafe { c_work() }\n}\n', CALL, 'lib'),
    'unsafe': ('import "base:ptr"\npub fn act() {\nlet x: i32 = 1\nunsafe { assert(ptr.read(ptr.of(ref x)) == 1) }\n}\n', CALL, 'lib'),
}
# One per row of section 3: (lib, main, the library that is refused, the one that needs no permission).
ROWS = {
    'ref fn closure': (EACH, 'fn main() { assert(lib.each(1, fn []' + LOUD + ') == 1) }', 'project', 'lib'),
    'plain fn value': ('pub fn apply(f: fn(i32) -> i32) -> i32 { return f(1) }\n',
                       'fn loud' + LOUD + '\nfn main() { assert(lib.apply(loud) == 1) }', 'project', 'lib'),
    'own fn of a library': ('import "base:mem"\npub error Error { include mem.Error }\npub fn make(space: mut Arena) -> Error!own fn(i32) -> i32 {\nreturn try closure_in(mut space, fn ' + LOUD + ')\n}\n',
                            'import "base:mem"\nerror Error { include lib.Error, include mem.ArenaError }\nfn main() -> Error!void {\nmut heap = system_allocator()\nmut space = try arena(mut heap, 64)\nlet f = try lib.make(mut space)\nassert(f(1) == 1)\n}', 'lib', None),
    'own fn seen by who names its maker': (
        'import "base:mem"\npub error Error { include mem.Error }\npub fn make(space: mut Arena) -> Error!own fn(i32) -> i32 {\nreturn try closure_in(mut space, fn ' + LOUD + ')\n}\n',
        'import "base:mem"\nerror Error { include lib.Error, include mem.ArenaError }\nfn main() -> Error!void {\nmut heap = system_allocator()\nmut space = try arena(mut heap, 64)\nlet f = try lib.make(mut space)\nassert(f(1) == 1)\n}', 'project', None),
    'trait call on a type parameter': (SHOW, 'type P { n: i32 }\nimpl lib.Show for P { fn show(self: P) -> i32 {\nprint(self.n)\nreturn 1\n} }\n'
                                       'fn main() { assert(lib.shown(P, P { n: 1 }) == 1) }', 'project', 'lib'),
    'trait call on a concrete type': (SHOW + 'pub type Q { n: i32 }\nimpl Show for Q { fn show(self: Q) -> i32 {\nprint(self.n)\nreturn 1\n} }\n'
                                      'pub fn act() -> i32 { return Show.show(Q { n: 1 }) }\n', 'fn main() { assert(lib.act() == 1) }', 'lib', None),
    'generic code': ('pub fn act(comptime T: Type, value: T) { print("used") }\n', 'fn main() { lib.act(i32, 1) }', 'lib', None),
    'Cleanup': (DROP + NOISY + 'pub fn act() {\nlet n = N { n: 1 }\nassert(n.n == 1)\n}\n', CALL, 'lib', None),
    'Cleanup of a type parameter': ('pub fn swallow(comptime T: Type, value: T) {}\n',
                                 DROP + NOISY + 'fn main() { lib.swallow(N, N { n: 1 }) }', 'project', 'lib'),
    'task': ('pub error Error { include task.Error }\npub fn work' + LOUD + '\npub fn act() -> Error!void {\ntry task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {\n'
             'let a = try spawn tasks, work(1)\n}\n}\n', 'error Error { include lib.Error }\nfn main() -> Error!void { try lib.act() }', 'lib', None),
    'token in a record': ('import "core:dir"\n'
                          'import "core:fs"\n'
                          'import "core:host"\n'
                          'pub type Config { anywhere: host.AnywhereAccess }\n'
                          'pub fn act(config: ref Config) -> fs.Error!void {\n'
                          'let root = try dir.open_path(config.anywhere, "x")\n'
                          'dir.discard(move root)\n'
                          '}\n',
                          'import "core:fs"\n'
                          'import "core:host" as core_host\n'
                          'fn main(host: Host) -> fs.Error!void {\n'
                          'let config = lib.Config { anywhere: core_host.take_anywhere(move host) }\n'
                          'try lib.act(ref config)\n'
                          '}', 'lib', None),
}


class PermissionsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / 'lib').mkdir()
        (self.root / 'app').mkdir()
        self.entry = self.root / 'app/main.crk'

    def table(self, text):
        (self.root / 'app/crank.toml').write_text('[collections]\nlib = "../lib"\n' + text)
        self.pin()

    def pin(self):
        """Write crank.lock for what is on disk now: a build reads lib only under it (E802)."""
        from crank_lang.frontend.lockfile import lock_command
        if not (self.root / 'app/crank.toml').is_file(): return
        try: lock_command(self.root / 'app', out=lambda line: None)
        except Fault: pass

    def limit(self, **lists):
        # [package] stands last, so the lines of [permissions] keep their numbers. lib may hold unsafe and extern (E805).
        self.table('[permissions]\n' + ''.join(f'{name} = {json.dumps(list(items))}\n' for name, items in lists.items())
                   + '[package]\nallow-unsafe = ["lib"]\n')

    def program(self, lib, main):
        (self.root / 'lib/lib.crk').write_text(lib)
        self.entry.write_text('import "lib:lib"\n' + main)
        self.pin()

    def checker(self):
        _, checker, diagnostics, _ = compile_path(self.entry)
        self.assertEqual([d.message for d in diagnostics], [])
        return checker

    def fault(self, use=lower):
        with self.assertRaises(Fault) as caught: use(self.checker())
        return caught.exception.diagnostic

    def test_every_name_is_refused_and_allowed(self):
        known = host_uses.NAMES
        self.assertEqual(set(NAMES), set(known))
        for name, (lib, main, refused) in NAMES.items():
            with self.subTest(name=name):
                self.program(lib, main)
                self.limit(**{'project': known, 'lib': known, refused: [other for other in known if other != name]})
                # C runs on the native target only.
                found = [self.fault(use) for use in ((lower, CBackend) if name == 'extern' else (lower, CBackend, DirectWasmBackend))]
                self.assertEqual(found[0].code, 'E410')
                self.assertIn(f'{refused} uses {name}, which its permissions do not allow; call chain: ', found[0].message)
                self.assertEqual(Path(found[0].token.file), self.root / ('lib/lib.crk' if refused == 'lib' else 'app/main.crk'))
                self.assertEqual({d.render('', 'x') for d in found}, {found[0].render('', 'x')})
                self.limit(project=known, lib=known if refused == 'lib' else [])
                lower(self.checker())

    def test_every_row_of_the_rules(self):
        for row, (lib, main, refused, free) in ROWS.items():
            with self.subTest(row=row):
                self.program(lib, main)
                # What the token opens is closed with files.
                use, also = ('anywhere', ['files']) if row == 'token in a record' else ('output', [])
                lists = {'project': [use, *also], 'lib': [use, *also], refused: also}
                self.limit(**lists)
                found, *others = [self.fault(use_) for use_ in (lower, CBackend, DirectWasmBackend)]
                self.assertEqual(found.code, 'E410')
                self.assertIn(f'{refused} uses {use},', found.message)
                self.assertEqual({d.render('', 'x') for d in others}, {found.render('', 'x')})
                lists[refused] = [use, *also]
                if free: lists[free] = []
                self.limit(**lists)
                lower(self.checker())

    def test_a_c_callback_counts_where_it_is_named(self):
        self.program('import "base:c"\nextern "C" fn run(f: CFn(fn(i32) -> i32)) -> i32;\nextern "C" fn on_item' + LOUD +
                     '\npub fn act() {\nunsafe { run(c.function_of(on_item)) }\n}\n', CALL)
        self.limit(project=['output', 'extern', 'unsafe'], lib=['extern', 'unsafe'])
        self.assertIn('lib uses output,', self.fault().message)

    def test_a_missing_line_is_an_empty_list_and_unused_code_is_free(self):
        self.program('pub fn act() { print(1) }\npub fn idle() {}\n', CALL)
        self.limit(project=['output'])
        found = self.fault()
        self.assertIn('lib uses output', found.message)
        self.assertIn('lib has no line in [permissions]', found.hint)
        self.entry.write_text('import "lib:lib"\nfn main() { lib.idle() }\n')
        lower(self.checker())

    def test_local_simd_needs_no_host_access_but_its_operand_can(self):
        source = """import "base:simd"
pub fn act() {
    let a = simd.splat(u8, 32, 1)
    let b = simd.from_array(simd.to_array(a))
    let c = simd.replace(b, 31, 2)
    assert(a == b and a != c)
    assert(simd.extract(simd.wrapping_add(a, b), 31) == 2)
}
"""
        self.program(source, CALL)
        self.limit(project=[], lib=[])
        lower(self.checker())
        with patch.object(host_uses, "_LOCAL_SIMD", host_uses._LOCAL_SIMD - {"replace"}):
            self.assertIn("does not know", self.fault().message)
        loud = "fn loud() -> u8 { print(2) return 2 }\n"
        self.program(source.replace("31, 2)", "31, loud())") + loud, CALL)
        denied = self.fault()
        self.assertEqual(denied.code, "E410")
        self.assertIn("lib uses output", denied.message)
        self.limit(project=["output"], lib=["output"])
        lower(self.checker())

    def test_what_the_check_does_not_know_is_refused(self):
        self.program('pub fn act() { assert(live_allocations() == 0) }\n', CALL)
        self.limit(project=host_uses.NAMES, lib=host_uses.NAMES)
        lower(self.checker())
        with patch.object(host_uses, '_KNOWN_INTRINSICS', host_uses._KNOWN_INTRINSICS - {'live_allocations'}):
            self.assertIn('does not know', self.fault().message)
        with patch.object(host_uses, '_KNOWN_NODES', host_uses._KNOWN_NODES - {'binary'}):
            self.assertIn('does not know', self.fault().message)

    def test_own_closures_keep_the_table(self):
        self.program('pub fn idle() {}\n', 'import "base:mem"\nerror Error { include mem.ArenaError }\nfn main() -> Error!void {\nmut heap = system_allocator()\nmut space = try arena(mut heap, 64)\nlet f = try closure_in(mut space, fn ' + LOUD +
                     ')\nassert(f(1) == 1)\n}')
        self.limit(project=[])
        self.assertEqual(self.fault().code, 'E410')

    def own(self, main, **files):
        """Write app/main.crk and the named files, and compile: the E410 or E414 found, or None."""
        for name, text in files.items():
            path = self.root / (name.replace('__', '/') + '.crk')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.entry.write_text(main)
        self.pin()
        try: lower(self.checker())
        except Fault as fault: return fault.diagnostic
        return None

    def collections(self, *roots, **lists):
        """crank.toml with the collections of (name, directory) and one line per library."""
        (self.root / 'app/crank.toml').write_text('[collections]\n' + ''.join(f'{name} = "{folder}"\n' for name, folder in roots) +
                                                  '[permissions]\n' + ''.join(f'{name} = {json.dumps(items)}\n' for name, items in lists.items()))
        self.pin()

    def symlink(self, path, target):
        try:
            path.symlink_to(Path(target), target_is_directory=(path.parent / target).is_dir())
        except OSError as error:
            if getattr(error, 'winerror', None) == 1314:
                self.skipTest("Windows requires the symbolic link privilege")
            raise

    def test_the_import_decides_who_owns_a_module(self):
        loud = 'pub fn act() { print(1) }\n'
        # In every case lib holds the print; the same table with "output" for lib is accepted.
        for case, folder, main, files, link in (
                ('linked module', '../lib', 'import "lib:far"\nfn main() { far.act() }\n', {'impl__far': loud}, ('lib/far.crk', '../impl/far.crk')),
                ('linked folder', '../lib', 'import "lib:sub/far"\nfn main() { far.act() }\n', {'impl__far': loud}, ('lib/sub', '../impl')),
                ('linked root', '../again', 'import "lib:far"\nfn main() { far.act() }\n', {'impl__far': loud}, ('again', 'impl')),
                ('beside a linked module', '../lib', 'import "lib:far"\nfn main() { far.go() }\n',
                 {'impl__far': 'import near.{act}\npub fn go() { act() }\n', 'impl__near': loud}, ('lib/far.crk', '../impl/far.crk')),
                ('root is the project', '.', 'import "lib:far"\nfn main() { far.act() }\n', {'app__far': loud}, None),
                ('root holds the project', '..', 'import "lib:other/far"\nfn main() { far.act() }\n', {'other__far': loud}, None),
                ('root holds the project, file of the project', '..', 'import "lib:app/far"\nfn main() { far.act() }\n', {'app__far': loud}, None),
                ('root in the project', 'deps', 'import "lib:far"\nfn main() { far.act() }\n', {'app__deps__far': loud}, None)):
            with self.subTest(case=case):
                for path in ('impl', 'other', 'app/deps'): (self.root / path).mkdir(exist_ok=True)
                for path in ('lib/far.crk', 'lib/sub', 'again'): (self.root / path).unlink(missing_ok=True)
                if link:
                    path = self.root / link[0]
                    self.symlink(path, link[1])
                self.collections(('lib', folder), project=['output'], lib=[])
                found = self.own(main, **files)
                self.assertEqual(found.code, 'E410')
                self.assertIn('lib uses output', found.message)
                self.collections(('lib', folder), project=['output'], lib=['output'])
                self.assertIsNone(self.own(main, **files))

    def test_a_module_without_a_certain_owner_is_refused(self):
        loud = 'pub fn act() { print(1) }\n'
        both = 'fn main() { far.act() }\n'
        for name in ('aaa', 'zed'):
            for case, roots, main, files in (
                    ('two names', [(name, '.')], 'import "project:far"\nimport "{0}:far" as again\n' + both, {'app__far': loud}),
                    ('two names, other order', [(name, '.')], 'import "{0}:far" as again\nimport "project:far"\n' + both, {'app__far': loud}),
                    ('library file as project', [(name, 'deps')], 'import "project:deps/far"\n' + both, {'app__deps__far': loud}),
                    ('library file beside', [(name, 'deps')], 'import deps.far.{act}\nfn main() { act() }\n', {'app__deps__far': loud}),
                    ('library in a library', [(name, '../out'), ('mid', '../out/in')], 'import "{0}:in/far"\n' + both, {'out__in__far': loud}),
                    ('through another library', [(name, 'deps')], 'import "{0}:near"\nfn main() { near.go() }\n',
                     {'app__deps__near': 'import "project:deps/far"\npub fn go() { far.act() }\n', 'app__deps__far': loud})):
                with self.subTest(name=name, case=case):
                    for path in ('app/deps', 'out/in'): (self.root / path).mkdir(parents=True, exist_ok=True)
                    self.collections(*roots, **{'project': ['output'], **{root: ['output'] for root, _ in roots}})
                    self.entry.write_text(main.replace('{0}', name))
                    found = self.own(self.entry.read_text(), **files)
                    self.assertEqual(found.code, 'E414')
                    self.assertIn('No library owns this module for certain', found.message)
                    (self.root / 'app/crank.toml').write_text('[collections]\n' + ''.join(f'{root} = "{folder}"\n' for root, folder in roots))
                    self.assertIsNone(self.own(self.entry.read_text(), **files))

    def test_an_entry_file_of_a_library_is_the_library(self):
        self.collections(('lib', 'deps'), project=['output'], lib=[])
        (self.root / 'app/deps').mkdir()
        self.entry = self.root / 'app/deps/main.crk'
        self.assertIn('lib uses output', self.own('fn main() { print(1) }\n').message)

    def test_a_clock_read_inside_a_library(self):
        # A library cannot spell time.now; it reads the clock where it asks a token with a deadline.
        self.program('pub error Error { include task.Error }\npub fn act(cancel: task.Cancel) -> Error!void { try task.check(cancel) }\n',
                     'error Error { include lib.Error }\nfn main(host: Host) -> Error!void {\nlet clock = time.monotonic(host)\n'
                     'try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {\n'
                     'time.cancel_after(tasks, clock, time.from_nanos(1000000000))\nlet cancel = task.cancel_token(tasks)\n'
                     'let a = try spawn tasks, lib.act(cancel)\n}\n}\n')
        self.limit(project=['clock'], lib=[])
        self.assertIn('lib uses clock', self.fault().message)
        self.limit(project=['clock'], lib=['clock'])
        lower(self.checker())

    def test_names_read_like_the_source(self):
        found = host_uses.readable('Source__core_host.File__fill')
        self.assertEqual(found, 'Source.fill of core_host.File')
        self.assertEqual(host_uses.readable('m3__Source__m2__File__fill'), 'Source.fill of File')

    @unittest.skipUnless(shutil.which('clang'), 'clang required')
    def test_pooled_tasks_are_checked(self):
        lib, main, *_ = ROWS['task']
        self.program(lib, main)
        def build():
            return subprocess.run([sys.executable, ROOT / 'crank', 'build', '--target', 'native', '--threads', '4', '-o', self.root / 'out', self.entry],
                                  capture_output=True, text=True, timeout=120)
        self.limit(project=['output'], lib=[])
        done = build()
        self.assertEqual(done.returncode, 1)
        self.assertIn('lib uses output', done.stdout + done.stderr)
        self.limit(project=['output'], lib=['output'])
        done = build()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_unknown_tables(self):
        self.program('pub fn act() {}\n', CALL)
        for text, part in (('[permission]\nlib = []\n', 'Write [permissions].'), ('[Permissions]\nlib = []\n', 'Write [permissions].'),
                           ('[permisions]\n', 'Write [permissions].'), ('[Collection]\n', 'Write [collections].'),
                           ('[unrecognized]\nentry = "x"\n', 'The tables are [collections], [package], [workspace], [build], [target], [budgets], [resolution] and [permissions].')):
            with self.subTest(text=text):
                self.table('\n' + text)
                with self.assertRaises(Fault) as caught: compile_path(self.entry)
                found = caught.exception.diagnostic
                self.assertEqual((found.code, found.hint), ('E414', part))
                self.assertEqual((found.token.file, found.token.line), (str(self.root / 'app/crank.toml'), 4))

    def test_a_config_that_cannot_be_read_is_not_passed_over(self):
        config, parked = self.root / 'app/crank.toml', self.root / 'parked'
        table = '[permissions]\nproject = []\n'
        def dangling(): self.symlink(config, 'nowhere')
        def unreadable():
            config.write_text(table)
            config.chmod(0)
        def above(): (self.root / 'CRANK.toml').write_text(table)
        cases = [('dangling', dangling, config), ('directory', config.mkdir, config),
                 ('case', lambda: (self.root / 'app/Crank.toml').write_text(table), self.root / 'app/Crank.toml'),
                 ('case above', above, self.root / 'CRANK.toml')]
        if hasattr(os, "geteuid") and os.geteuid(): cases.append(('unreadable', unreadable, config))
        for case, make, path in cases:
            for source in ('fn main() { print(1) }\n', 'import "project:other"\nfn main() { print(1) }\n'):
                with self.subTest(case=case, source=source):
                    (self.root / 'app/other.crk').write_text('pub fn act() {}\n')
                    self.entry.write_text(source)
                    make()
                    with self.assertRaises(Fault) as caught: compile_path(self.entry)
                    self.assertEqual(caught.exception.diagnostic.code, 'E414')
                    self.assertIn(str(path), caught.exception.diagnostic.message)
                    self.assertIn('E414', caught.exception.diagnostic.render(source, 'main.crk'))
                    path.rename(parked)
                    compile_path(self.entry)
                    if parked.is_dir(): parked.rmdir()
                    else: parked.unlink()

    def test_linked_permissions_are_enforced(self):
        self.entry.write_text('fn main() { print(1) }\n')
        table = '[permissions]\nproject = []\n'
        self.symlink(self.root / 'app/crank.toml', '../real.toml')
        (self.root / 'real.toml').write_text(table)
        self.assertTrue((self.root / "app/crank.toml").samefile(self.root / "real.toml"))
        self.assertEqual(self.fault().code, 'E410')

    def test_bad_tables(self):
        self.program('pub fn act() {}\n', CALL)
        escaped = chr(92) + 'u0073'
        for text, part in (('[permissions]\nlib = ["dns"]\n', "unknown permission 'dns'"),
                           ('[permissions]\nother = []\n', 'unknown library other'),
                           ('[permissions]\ncore = []\n', 'takes no permissions'),
                           ('[permissions]\nlib = ["files", "files"]\n', 'listed twice'),
                           ('[permissions]\nlib = []\nlib = []\n', 'crank.toml'),
                           ('[permissions]\nlib = []\n[permissions]\n', 'crank.toml'),
                           ('[collections]\n', 'crank.toml'),
                           ('[permissions]\nlib = "files"\n', 'must be a list'),
                           ('[[permissions]]\nlib = []\n', 'must map'),
                           ('[permissions]\nlib = [\n', 'crank.toml'),
                           ('["permi' + escaped + 'sions"]\nlib = ["dns"]\n', 'unknown permission')):
            with self.subTest(text=text):
                self.table(text)
                with self.assertRaises(Fault) as caught: compile_path(self.entry)
                self.assertEqual(caught.exception.diagnostic.code, 'E414')
                self.assertIn(part, caught.exception.diagnostic.message)
                self.assertEqual(caught.exception.diagnostic.token.file, str(self.root / 'app/crank.toml'))
                self.assertIn('E414', caught.exception.diagnostic.render('', 'x'))

    def test_the_output_bytes_do_not_depend_on_the_table(self):
        self.program(EACH, 'fn main() { assert(lib.each(1, fn []' + LOUD + ') == 1) }')
        def generated(): return [backend(self.checker()).generate() for backend in (CBackend, DirectWasmBackend)]
        self.table('')
        free = generated()
        self.limit(project=['output'], lib=[])
        self.assertEqual(generated(), free)

    @unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'clang and Node required')
    def test_the_command_reports_the_same_on_four_backends(self):
        self.program('pub fn act() { print(1) }\n', CALL + 'test "t" { print(2) }\n')
        self.limit(project=['output'], lib=[])
        def crank(*arguments):
            return subprocess.run([sys.executable, ROOT / 'crank', *arguments], capture_output=True, text=True, timeout=120)
        out = str(self.root / 'out')
        runs = [crank('run', self.entry), crank('build', '-o', out, '--target', 'native', self.entry),
                crank('build', '-o', out, '--target', 'wasm', self.entry),
                crank('build', '-o', out, '--target', 'wasm', '--wasm-backend', 'direct', self.entry)]
        texts = [[line for line in (done.stdout + done.stderr).splitlines() if 'E410' in line or 'help' in line] for done in runs]
        self.assertEqual([done.returncode for done in runs], [1] * 4)
        self.assertEqual(len(texts[0]), 2, runs[0].stdout + runs[0].stderr)
        self.assertEqual(texts, [texts[0]] * 4)
        self.limit(project=[], lib=['output'])
        self.assertEqual(crank('run', self.entry).returncode, 1)
        self.assertEqual(crank('test', self.entry).returncode, 0)

    def test_the_effects_report_marks_what_the_table_refuses(self):
        self.program('pub fn act() { print(1) }\n', CALL)
        def report():
            done = subprocess.run([sys.executable, ROOT / 'crank', 'effects', self.entry], capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)
        self.table('')
        free = report()
        self.assertNotIn('refused', free)
        self.limit(project=[], lib=[])
        limited = report()
        refused = limited.pop('refused')
        self.assertEqual(limited, free)
        self.assertEqual({name: list(uses) for name, uses in refused.items()}, {'lib': ['output'], 'project': ['output']})
        self.assertIn('Add "output" there', refused['lib']['output'])
        self.limit(project=['output'], lib=['output'])
        self.assertEqual(report()['refused'], {'lib': {}, 'project': {}})

    def test_an_edited_table_invalidates_the_sessions(self):
        self.program('pub fn act() { print(1) }\n', CALL)
        for source, session, call in (('crank_lang.incremental.semantic_session', 'SemanticSession', 'compile'),
                                      ('crank_lang.incremental.incremental_functions', 'FunctionReuseSession', 'compile'),
                                      ('crank_lang.backends.c.emitted_c', 'CEmissionSession', 'emit')):
            with self.subTest(session=session):
                self.table('')
                script = self.root / 'client.py'
                imported = f'from {source} import {session}\n'
                script.write_text('from pathlib import Path\nfrom crank_lang.frontend.frontend import Fault\n' + imported + textwrap.dedent(f'''
                    root = Path({str(self.root)!r})
                    config, entry = root / 'app/crank.toml', root / 'app/main.crk'
                    base = config.read_text()
                    session = {session}()
                    def code(table):
                        config.write_text(base + table)
                        try: session.{call}(entry)
                        except Fault as fault: return fault.diagnostic.code
                        return None
                    steps = [('', None), ('', None),
                             ('[permissions]\\nproject = ["output"]\\nlib = []\\n', 'E410'),
                             ('[permissions]\\nproject = ["output"]\\nlib = ["output"]\\n', None),
                             ('[permissions]\\nproject = ["output"]\\nlib = ["output"]\\n', None),
                             ('[permissions]\\nproject = ["output"]\\n', 'E410'),
                             ('[permissions]\\nnope = []\\n', 'E414'), ('', None)]
                    found = [code(table) for table, _ in steps]
                    assert found == [expected for _, expected in steps], found
                '''))
                done = subprocess.run([sys.executable, '-I', '-S', ROOT / 'crank_lang/incremental/compiler_bootstrap.py', script],
                                      capture_output=True, text=True, timeout=90)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_the_language_server_sees_an_edited_table(self):
        from crank_lang.tooling.lsp_server import Server, uri_from_path
        self.program('pub fn act() { print(1) }\n', CALL)
        self.table('')
        output = io.BytesIO()
        server = Server(output)
        def codes():
            text = output.getvalue().decode()
            output.seek(0)
            output.truncate()
            return {item['code'] for part in text.split('Content-Length: ')[1:]
                    for item in json.loads(part.split('\r\n\r\n', 1)[1])['params']['diagnostics']}
        server.handle({'method': 'textDocument/didOpen', 'params': {
            'textDocument': {'uri': uri_from_path(self.entry), 'text': self.entry.read_text()}}})
        self.assertEqual(codes(), set())
        changed = {'changes': [{'uri': uri_from_path(self.root / 'app/crank.toml'), 'type': 2}]}
        for text, expected in (('[permissions]\nproject = ["output"]\n', {'E410'}), ('[permissions]\nnope = []\n', {'E414'}), ('', set())):
            self.table(text)
            server.handle({'method': 'workspace/didChangeWatchedFiles', 'params': changed})
            self.assertEqual(codes(), expected)


if __name__ == '__main__':
    unittest.main()
