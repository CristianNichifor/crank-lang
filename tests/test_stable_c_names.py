"""The C names and units of a program follow its modules, not the order in which they are met."""
from getpass import getuser
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.modules import compile_path
from tools.checks.conformance import checked

SHAPES = '''import "base:iter"
pub type Pair(comptime T: Type) { a: T, b: T }
pub type Size { width: i32, height: u64 }
pub trait Area { fn area(self: ref Self) -> i32 }
impl Area for Size { fn area(self: ref Size) -> i32 { return self.width * 2 } }
pub const SIZES: [2]Size = [2]Size { Size { width: 4, height: 1 }, Size { width: 5, height: 2 } }
pub type Three(comptime T: Type) { items: [3]T }
impl(comptime T: Type) iter.MutableIterable for Three(T) {
    fn start(self: ref Three(T)) -> usize { return 0 }
    fn has_item(self: ref Three(T), cursor: usize) -> bool { return cursor < 3 }
    fn item(self: mut Three(T), cursor: usize) -> mut T { return mut self.items[cursor] }
    fn advance(self: ref Three(T), cursor: usize) -> usize { return cursor + 1 }
}
pub fn first(comptime T: Type, pair: Pair(T)) -> T { return pair.a }
pub fn each(n: i32, f: ref fn(i32) -> i32) -> i32 { return f(n) + f(n + 1) }
fn tag() -> i32 { return 1 }
pub fn shape(n: i32) -> i32 { return n + tag() }
'''
OTHER = '''import util.{shape}
pub fn size(n: i32) -> i32 { return shape(n) + tag() }
fn tag() -> i32 { return 20 }
'''
# Equal module names in two folders and in two collections, and one name in each of them.
PROGRAM = {
    'app/one/util.crk': 'pub fn shape(n: i32) -> i32 { return n + tag() }\nfn tag() -> i32 { return 300 }\n',
    'app/one/other.crk': OTHER,
    'app/two/util.crk': SHAPES,
    'left/util.crk': 'pub fn shape(n: i32) -> i32 { return n + tag() }\nfn tag() -> i32 { return 4000 }\n',
    'right/util.crk': 'pub fn shape(n: i32) -> i32 { return n + tag() }\nfn tag() -> i32 { return 50000 }\n',
    'app/crank.toml': '[collections]\nleft = "../left"\nright = "../right"\n',
    'app/main.crk': '''import "base:mem"
import "left:util" as left
import "right:util" as right
import one.other.{size}
import two.util.{Pair, Size, Area, SIZES, Three, first, each}
import two.local.{twice}

error Error { include mem.ArenaError }

export extern "C" fn exported(n: i32) -> i32 { return twice(n) }

fn main() -> Error!void {
    mut heap = system_allocator()
    print(size(0), left.shape(0), right.shape(0))
    print(first(i32, Pair(i32) { a: 1, b: 2 }), first(u8, Pair(u8) { a: 3, b: 4 }), SIZES[1].width, Area.area(SIZES[0]))
    let k: i32 = 5
    print(each(1, fn [copy k](x) { return x * k }), each(1, fn [copy k](x) { return x - k }), twice(1))
    mut space = try arena(mut heap, 512)
    let add: own fn(i32) -> i32 = try closure_in(mut space, fn [copy k](x) { return x + k })
    mut three = Three(i32) { items: [3]i32 { 1, 2, 3 } }
    for mut x in three { x = x * 10 }
    print(add(1), three.items[2])
}
''',
    'app/two/local.crk': '''import util.{Size, each, first, Pair}
pub fn twice(n: i32) -> i32 {
    let size = Size { width: 1, height: 2 }
    return each(n, fn (x) { return x * 2 }) + first(i32, Pair(i32) { a: size.width, b: 2 })
}
''',
}
OUTPUT = '320 4000 50000\n1 3 5 8\n15 -7 7\n6 30\n'


def write(folder, files):
    for name, text in files.items():
        path = Path(folder, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    # A program below a crank.toml reads its named roots only under a crank.lock (E802).
    from crank_lang.frontend.lockfile import lock_command
    for config in Path(folder).rglob('crank.toml'): assert lock_command(config.parent, out=lambda line: None) == 0


def emitted(folder):
    """The backend after it wrote the C of app/main.crk, that C, and the text of each unit by file name."""
    folder = Path(folder).resolve()
    backend = CBackend(checked(folder / 'app/main.crk'))
    source = backend.generate()[0]
    units = {Path(name).relative_to(folder).as_posix() if Path(name).is_relative_to(folder) else Path(name).name: text
             for name, text in backend.native_modules.items()}
    return backend, source, units | {'entry': backend.native_entry, 'header': backend.native_header}


def changed(before, after):
    return {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}


class StableNames(unittest.TestCase):
    def edited(self, edit):
        """The units that differ after edit, a dict of new file texts."""
        with tempfile.TemporaryDirectory() as folder:
            write(folder, PROGRAM)
            before = emitted(folder)[2]
            write(folder, edit)
            return changed(before, emitted(folder)[2])

    def test_a_new_import_changes_only_the_unit_of_its_importer(self):
        main = PROGRAM['app/main.crk']
        new = '''pub type New { q: u8, w: []u8 }
fn tag() -> u8 { return 1 }
pub fn added(w: []u8) -> New { return New { q: tag(), w: w } }
'''
        edit = {'app/added.crk': new,
                'app/main.crk': 'import added.{added}\n' + main.replace('    let k: i32 = 5', '    print(added("ab").w.len)\n    let k: i32 = 5')}
        self.assertEqual(self.edited(edit), {'app/added.crk', 'app/main.crk'})

    def test_a_new_function_changes_only_its_unit(self):
        edit = {'app/two/util.crk': 'fn early(n: i32) -> i32 { return n - 1 }\n' + SHAPES.replace('n + tag()', 'early(n) + tag()')}
        self.assertEqual(self.edited(edit), {'app/two/util.crk'})

    def test_the_order_of_imports_changes_no_unit(self):
        lines = PROGRAM['app/main.crk'].split('\n')
        self.assertEqual(self.edited({'app/main.crk': '\n'.join([*reversed(lines[:6]), *lines[6:]])}), set())

    def test_modules_of_one_name_keep_their_folders_without_a_collection(self):
        # No import of a collection: all names come from the entry's folder.
        files = {f'app/{folder}/util.crk': f'pub fn {folder}() -> i32 {{ return tag() }}\nfn tag() -> i32 {{ return {value} }}\n'
                 for folder, value in (('one', 1), ('two', 2))}
        files['app/one/near.crk'] = 'import util.{one}\npub fn near() -> i32 { return one() }\n'
        imports = ['import one.near.{near}\n', 'import one.util.{one}\n', 'import two.util.{two}\n']
        with tempfile.TemporaryDirectory() as folder:
            made = []
            for lines in (imports, imports[::-1]):
                write(folder, files | {'app/main.crk': ''.join(lines) + 'fn main() { print(near(), one(), two()) }\n'})
                made.append(emitted(folder)[2])
                names = compile_path(Path(folder, 'app/main.crk'))[0].attrs['module_names']
                self.assertEqual(sorted(names), ['', 'one/near', 'one/util', 'two/util'])
            self.assertEqual(changed(*made), set())

    def test_a_new_instance_changes_the_units_that_use_and_hold_it_and_no_name(self):
        edit = {'app/main.crk': PROGRAM['app/main.crk'].replace('print(first(i32,', 'print(first(u16, Pair(u16) { a: 9, b: 9 }), first(i32,')}
        self.assertEqual(self.edited(edit), {'app/two/util.crk', 'app/main.crk'})
        with tempfile.TemporaryDirectory() as folder:
            write(folder, PROGRAM)
            before = set(emitted(folder)[0].function_symbols.values())
            write(folder, edit)
            self.assertLess(before, set(emitted(folder)[0].function_symbols.values()))

    def test_two_folders_give_the_same_c(self):
        results = []
        for prefix in ('first', 'second-and-longer'):
            with tempfile.TemporaryDirectory(prefix=prefix) as folder:
                write(folder, PROGRAM)
                backend, source, units = emitted(folder)
                results.append((source, units))
                part = Path(folder).name
                names = ' '.join([*backend.function_symbols.values(), *(name for name, _ in backend.types.values()),
                                  *backend.table_names.values()])
                self.assertNotIn(part, source)
                self.assertNotIn(getuser(), names)
                self.assertIn('uni_table_SIZES_', names)
        self.assertEqual(*results)

    def test_names_are_distinct_and_the_program_runs(self):
        with tempfile.TemporaryDirectory() as folder:
            write(folder, PROGRAM)
            backend, source, units = emitted(folder)
            names = backend.function_symbols
            self.assertEqual(len(set(names.values())), len(names))
            self.assertEqual(len({name for name, _ in backend.types.values()}), len(backend.types))
            for readable in ('one_util_tag', 'two_util_tag', 'one_other_tag', 'left_util_tag', 'right_util_tag',
                             'two_util_first', 'two_util_each_of', 'closure_1_in_main', 'closure_in_1_of_main'):
                self.assertTrue(any(readable in name for name in names.values()), (readable, sorted(names.values())))
            self.assertFalse([name for name in names.values() if re.search(r'm\d+__|__ct_\d|closure\d', name)])
            self.assertRegex(source, r'(?m)^int32_t exported\(int32_t ')
            out = Path(folder, 'out')
            build(checked(Path(folder, 'app/main.crk')), out, target='native', native_artifact='exe')
            run = subprocess.run([out / host_target().program_name], capture_output=True, text=True, timeout=60)
            self.assertEqual((run.stdout, run.returncode), (OUTPUT, 0))

    def test_every_unit_holds_the_same_layout_of_a_shared_type(self):
        files = {
            'shapes.crk': '''pub type Inner { a: u8, b: u64, c: u16 }
pub type Outer { first: Inner, rows: [2]Inner, last: bool }
pub enum Link { End, Next { id: Id(Node) } }
pub type Node { value: i32, next: Link }
pub fn outer(n: u64) -> Outer {
    let inner = Inner { a: 1, b: n, c: 3 }
    return Outer { first: inner, rows: [2]Inner { inner, Inner { a: 4, b: n + 1, c: 6 } }, last: true }
}
''',
            'left.crk': '''import "base:mem"
import shapes.{Outer, Node, Link, outer}
pub fn left(n: u64) -> Outer { mut o = outer(n) o.rows[1].b += 10 return o }
pub fn add(nodes: mut Slab(Node), value: i32, next: Link) -> mem.SlabError!Id(Node) {
    return try slab_push(mut nodes, Node { value: value, next: next })
}
''',
            'right.crk': '''import shapes.{Outer, Inner, Node, Link}
pub fn right(o: Outer) -> u64 { let row: Inner = o.rows[1] return row.b + o.first.b }
pub fn sum(nodes: ref Slab(Node), id: Id(Node)) -> i32 {
    let node = nodes[id]
    match node.next {
        Link.Next(next) { return node.value + sum(nodes, next.id) }
        Link.End { return node.value }
    }
}
''',
            'app/main.crk': '''import "base:mem"
import shapes.{Node, Link}
import project.left.{left, add}
import project.right.{right, sum}
error Error { include mem.Error, include mem.SlabError }
fn main() -> Error!void {
    mut heap = system_allocator()
    mut nodes = try slab_reserve(Node, mut heap, 2)
    let last = try add(mut nodes, 1, Link.End)
    let first = try add(mut nodes, 20, Link.Next { id: last })
    print(right(left(5)), sum(nodes, first))
}
''',
        }
        files = {('app/' + name if '/' not in name else name): text.replace('project.', '') for name, text in files.items()}
        with tempfile.TemporaryDirectory() as folder:
            write(folder, files)
            backend, source, units = emitted(folder)
            definitions = {}
            for name, text in units.items():
                placed = {}
                for line, declared in re.findall(r'(?m)^(typedef .*?(uni_type_\w+);)$', text):
                    self.assertNotIn(declared, placed, name)
                    self.assertLessEqual(set(re.findall(r'uni_type_\w+', line)) - {declared}, placed.keys(), name)
                    self.assertIn(f'_Static_assert(sizeof({declared}) == ', text)
                    placed[declared] = line
                    definitions.setdefault(declared, {})[name] = line
            for copies in definitions.values(): self.assertEqual(len(set(copies.values())), 1, copies)
            outer = next(name for ty, (name, _) in backend.types.items() if str(ty).endswith('Outer'))
            self.assertEqual(definitions[outer].keys(), {'app/shapes.crk', 'app/left.crk', 'app/right.crk', 'app/main.crk'})
            self.assertNotIn('uni_type_', units['header'])
            for optimize in (False, True):
                out = Path(folder, f'out-{optimize}')
                build(checked(Path(folder, 'app/main.crk')), out, target='native', optimize=optimize, native_artifact='exe')
                run = subprocess.run([out / host_target().program_name], capture_output=True, text=True, timeout=60)
                self.assertEqual((run.stdout, run.returncode), ('21 21\n', 0))

    def test_a_new_import_compiles_two_objects(self):
        main = PROGRAM['app/main.crk']
        with tempfile.TemporaryDirectory() as folder:
            write(folder, PROGRAM)
            out = Path(folder, 'out')
            def compiled():
                build(checked(Path(folder, 'app/main.crk')), out, target='native', native_artifact='exe')
                return sorted(Path(unit['module'].removeprefix('module:')).name
                              for unit in json.loads((out / '.native-cache/build.json').read_text())['units'] if not unit['reused'])
            self.assertGreater(len(compiled()), 6)
            self.assertEqual(compiled(), [])
            write(folder, {'app/added.crk': 'pub type New { q: u8, w: []u8 }\npub fn added(w: []u8) -> New { return New { q: 1, w: w } }\n',
                           'app/main.crk': 'import added.{added}\n' + main.replace('    let k: i32 = 5', '    print(added("ab").w.len)\n    let k: i32 = 5')})
            self.assertEqual(compiled(), ['added.crk', 'main.crk'])


if __name__ == '__main__':
    unittest.main()
