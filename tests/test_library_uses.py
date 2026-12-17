"""Host uses charged to the library that chose them (docs/design/enforced-effects-design.md, section 3)."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.modules import compile_path, source_libraries
from crank_lang.ir.ir import lower
from crank_lang.semantics.host_uses import compute_library_uses, display_chain

ROOT = Path(__file__).resolve().parents[1]
CODEC = '''import "base:mem"
pub error Error { include mem.Error }
pub fn each(data: []u8, step: ref fn(u8) -> i32) -> i32 {
    mut sum: i32 = 0
    for b in data { sum += step(b) }
    return sum
}
pub fn twice(data: []u8, step: ref fn(u8) -> i32) -> i32 { return each(data, step) + each(data, step) }
pub fn apply(step: fn(i32) -> i32, x: i32) -> i32 { return step(x) }
pub fn hold(f: own fn(i32) -> i32) -> i32 { return f(3) }
pub trait Show { fn show(self: Self) -> i32 }
pub fn shown(comptime T: Type, value: T) -> i32 where T: Show { return Show.show(value) }
pub fn relay(comptime T: Type, value: T) -> i32 where T: Show { return shown(T, value) }
pub fn swallow(comptime T: Type, value: T) {}
pub fn pass_on(comptime T: Type, value: T) { swallow(T, move value) }
pub fn loud(x: i32) -> i32 {
    print(x)
    return x
}
pub fn maker(space: mut Arena) -> Error!own fn(i32) -> i32 {
    return try closure_in(mut space, fn (x: i32) -> i32 {
        print(x)
        return x
    })
}
'''
HEAD = 'import "codec:codec"\nimport "base:cleanup"\n'


class LibraryUsesTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / 'codec').mkdir()
        (self.root / 'app').mkdir()
        (self.root / 'app/crank.toml').write_text('[collections]\ncodec = "../codec"\n')

    def uses(self, main, codec=CODEC, head=HEAD):
        (self.root / 'codec/codec.crk').write_text(codec)
        entry = self.root / 'app/main.crk'
        entry.write_text(head + main)
        from crank_lang.frontend.lockfile import lock_command
        self.assertEqual(lock_command(self.root / 'app', out=lambda line: None), 0)
        _, checker, diagnostics, _ = compile_path(entry)
        self.assertEqual(diagnostics, [])
        ir = lower(checker)
        libraries = source_libraries(checker)
        return {library: {use: display_chain(ir, libraries, chain) for use, (chain, _) in found.items()}
                for library, found in compute_library_uses(ir, libraries).items()}

    def test_a_ref_closure_counts_where_it_is_written(self):
        for callee in ('each', 'twice'):
            with self.subTest(callee=callee):
                uses = self.uses('fn main() { let n = codec.' + callee + '("ab", fn [](b: u8) -> i32 {\n'
                                 'print(b)\nreturn 1\n}) assert(n > 0) }')
                self.assertEqual(uses['codec'], {})
                self.assertEqual(set(uses['project']), {'output'})

    def test_a_named_function_counts_for_who_passes_it(self):
        main = 'fn show(b: u8) -> i32 {\nprint(b)\nreturn 1\n}\nfn main() { assert(codec.twice("ab", show) > 0) }'
        uses = self.uses(main)
        self.assertEqual((uses['codec'], set(uses['project'])), ({}, {'output'}))
        uses = self.uses('fn main() { assert(codec.apply(codec.loud, 2) > 0) }')
        self.assertEqual(uses['project'], {'output': ['main', 'codec.loud', 'print']})
        self.assertEqual(uses['codec'], {'output': ['codec.loud', 'print']})

    def test_a_library_that_supplies_its_own_closure_answers_for_it(self):
        codec = CODEC + 'pub fn noisy(data: []u8) -> i32 { return each(data, fn [](b: u8) -> i32 {\nprint(b)\nreturn 1\n}) }\n'
        uses = self.uses('fn main() { assert(codec.noisy("ab") > 0) }', codec)
        self.assertEqual((set(uses['codec']), set(uses['project'])), ({'output'}, {'output'}))

    def test_an_own_closure_counts_for_its_writer_and_who_names_the_maker(self):
        uses = self.uses('import "base:mem"\nerror Error { include mem.ArenaError, include codec.Error }\nfn main() -> Error!void {\nmut heap = system_allocator()\nmut space = try arena(mut heap, 64)\nlet f = try codec.maker(mut space)\nassert(f(1) == 1)\n}')
        self.assertEqual(uses['codec']['output'][-1], 'print')
        self.assertEqual(uses['project']['output'][:2], ['main', 'codec.maker'])
        uses = self.uses('import "base:mem"\nerror Error { include mem.ArenaError }\nfn main() -> Error!void {\nmut heap = system_allocator()\nmut space = try arena(mut heap, 64)\n'
                         'assert(codec.hold(try closure_in(mut space, fn (x: i32) -> i32 {\nprint(x)\nreturn x\n})) == 3)\n}')
        self.assertEqual((uses['codec'], set(uses['project'])), ({}, {'output'}))

    def test_an_owned_environment_counts_the_same(self):
        uses = self.uses('''import "base:mem"
error Error { include mem.ArenaError }
fn wrap(space: mut Arena, b: Buffer(u8)) -> Error!own fn([]u8) -> usize {
    return try closure_in(mut space, fn [move b](x: []u8) -> usize {
        print(x)
        return b.len
    })
}
fn main() -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let f = try wrap(mut space, try buffer(u8, mut heap, 1))
    assert(f("a") == 1)
}''')
        self.assertEqual((uses.get('codec', {}), set(uses['project'])), ({}, {'output'}))

    def test_a_trait_method_counts_for_who_chose_the_type(self):
        impl = 'type P { n: i32 }\nimpl codec.Show for P { fn show(self: P) -> i32 {\nprint(self.n)\nreturn 1\n} }\n'
        for callee in ('shown', 'relay'):
            with self.subTest(callee=callee):
                uses = self.uses(impl + 'fn main() { assert(codec.' + callee + '(P, P { n: 1 }) == 1) }')
                self.assertEqual((uses['codec'], set(uses['project'])), ({}, {'output'}))
        chosen = CODEC + ('pub type Q { n: i32 }\nimpl Show for Q { fn show(self: Q) -> i32 {\nprint(self.n)\nreturn 1\n} }\n'
                          'pub fn own() -> i32 { return relay(Q, Q { n: 1 }) }\n')
        self.assertEqual(set(self.uses('fn main() { assert(codec.own() == 1) }', chosen)['codec']), {'output'})
        # Both choose the same copy of relay, and each answers for its own choice.
        both = self.uses('fn main() { assert(codec.own() == codec.relay(codec.Q, codec.Q { n: 1 })) }', chosen)
        self.assertEqual((set(both['codec']), set(both['project'])), ({'output'}, {'output'}))

    def test_a_drop_body_counts_for_who_chose_the_type(self):
        noisy = 'type N { n: i32 }\nimpl cleanup.Cleanup for N { fn cleanup(self: mut Self) { print(self.n) } }\n'
        for callee in ('swallow', 'pass_on'):
            with self.subTest(callee=callee):
                uses = self.uses(noisy + 'fn main() { codec.' + callee + '(N, N { n: 1 }) }')
                self.assertEqual((uses['codec'], set(uses['project'])), ({}, {'output'}))
        codec = 'import "base:cleanup"\n' + CODEC + noisy.replace('type N', 'pub type N') + 'pub fn own() { swallow(N, N { n: 1 }) }\n'
        self.assertEqual(set(self.uses('fn main() { codec.own() }', codec)['codec']), {'output'})

    def test_tasks_and_unreached_code(self):
        uses = self.uses('''error Error { include task.Error }
fn main() -> Error!void {
    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
        let a = try spawn tasks, codec.loud(1)
    }
}''')
        self.assertEqual((set(uses['codec']), set(uses['project'])), ({'output'}, {'output'}))
        self.assertEqual(self.uses('fn main() { codec.swallow(i32, 1) }\ntest "t" { assert(codec.loud(1) == 1) }'),
                         {'codec': {'output': ['codec.loud', 'print']}, 'project': {}})

    def test_a_c_callback_counts_where_it_is_named_and_as_an_entry_point(self):
        head = 'import "codec:codec"\nimport "base:c"\nextern "C" fn run(f: CFn(fn(i32) -> i32)) -> i32;\n'
        callback = 'extern "C" fn on_item(x: i32) -> i32 { return codec.loud(x) }\n'
        uses = self.uses(callback + 'fn main() {\nmut n: i32 = 0\nunsafe { n = run(c.function_of(on_item)) }\nassert(n == 1)\n}', head=head)
        self.assertEqual(set(uses['project']), {'output', 'extern', 'unsafe'})
        self.assertEqual(uses['project']['output'], ['on_item', 'codec.loud', 'print'])
        self.assertEqual(set(uses['codec']), {'output'})
        named = self.uses(callback + 'fn pick() -> i32 {\nunsafe { return run(c.function_of(on_item)) }\n}\nfn main() { assert(pick() == 1) }', head=head)
        self.assertEqual(set(named['project']), {'output', 'extern', 'unsafe'})

    def test_the_report_of_the_command(self):
        self.uses('fn main() { assert(codec.loud(1) == 1) }')
        done = subprocess.run([sys.executable, ROOT / 'crank', 'effects', self.root / 'app/main.crk'],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)['libraries'],
                         {'codec': {'output': ['codec.loud', 'print']}, 'project': {'output': ['main', 'codec.loud', 'print']}})


if __name__ == '__main__':
    unittest.main()
