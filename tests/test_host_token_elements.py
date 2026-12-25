"""E144: no element storage holds a host token, whichever type wraps it (SPEC.md, "Host capability tokens").

Elements of an array cannot be consumed, so a token among them could never be closed. The mark `@@` in a
program stands before the exact place of the error."""
import tempfile
import unittest
from pathlib import Path

from crank_lang.frontend.frontend import Fault
from tools.checks.conformance import checked

HOST = 'import "core:host"\n'
OPTION = HOST + 'import "core:option"\n'
CLEANUP = 'import "base:cleanup"\n'
CHOICE = HOST + 'enum Choice { None, Some(host.Stream) }\n'
MAIN = '\nfn main() {}\n'
SHARED = HOST + 'pub type Holder { stream: host.Stream }\npub enum Choice { None, Some(host.Stream) }\n'
STORED = {
    'array field': 'import "core:net"\ntype S { @@a: [2]net.GrantedConnection }',
    'array of Host': 'type S { @@a: [2]Host }',
    'array of IO': HOST + 'type S { @@a: [2]IO }',
    'token that tasks may share': HOST + 'type S { @@a: [2]host.DirectoryAccess }',
    'empty array': HOST + 'type S { @@a: [0]host.Stream }',
    'nested array': HOST + 'type S { @@a: [2][3]host.Stream }',
    'array of buffers': HOST + 'type S { @@a: [2]Buffer(host.Stream) }',
    'array of error unions': HOST + 'error E { A }\ntype S { @@a: [2]E!host.Stream }',
    'buffer of arrays': HOST + 'type S { @@a: Buffer([2]host.Stream) }',
    'parameter': HOST + 'fn f(@@a: [2]host.Stream) {}',
    'ref parameter': HOST + 'fn f(@@a: ref [2]host.Stream) {}',
    'result': HOST + '@@fn f() -> [2]host.Stream { return f() }',
    'literal': HOST + 'fn f(a: host.Stream) { let x = @@[1]host.Stream { move a } }',
    'context': HOST + 'context C { @@a: [2]host.Stream }',
    'record': HOST + 'type R { s: host.Stream }\ntype S { @@a: [2]R }',
    'record of a record': HOST + 'type S { @@a: [2]Q }\ntype Q { r: R }\ntype R { s: host.Stream }',
    'enum': CHOICE + 'type S { @@a: [2]Choice }',
    'enum in a record in an enum': CHOICE + 'type R { c: Choice }\nenum Q { A, B(R) }\ntype S { @@a: [2]Q }',
    'buffer of enums': CHOICE + 'type S { @@a: Buffer(Choice) }',
    'enum payload': HOST + 'enum E { None, @@Some([2]host.Stream) }',
    'named payload field': HOST + 'enum E { None, Some { @@a: [2]host.Stream } }',
    'array of options': OPTION + 'type S { @@a: [2]option.Option(host.Stream) }',
    'array of a generic record': HOST + 'type G(comptime T: Type) { x: T }\ntype S { @@a: [2]G(host.Stream) }',
    'array in a generic record': HOST + 'type G(comptime T: Type) { @@x: [2]T }\ntype S { a: G(host.Stream) }',
    'array in a generic enum': HOST + 'enum G(comptime T: Type) { None, @@Some([2]T) }\nfn f(a: G(host.Stream)) {}',
    'list of enums': CHOICE + 'import "core:owned_list"\ntype S { @@a: owned_list.List(Choice) }',
    'map of enums': CHOICE + 'import "core:map"\ntype S { @@a: map.Map(Choice) }',
    'alias of a token': HOST + 'type Alias = host.Stream\ntype S { @@a: [2]Alias }',
    'alias of an array': HOST + 'type Alias = [2]host.Stream\ntype S { @@a: Alias }',
    'array of a distinct enum': CHOICE + 'distinct type D = Choice\ntype S { @@a: [2]D }',
    'function value parameter': HOST + 'fn f(@@k: ref fn([2]host.Stream) -> bool) {}',
    'environment of a closure': CHOICE + 'import "base:mem"\nfn f(space: mut Arena, c: Choice) -> mem.Error!void {\n'
                                '    let g = try @@closure_in(mut space, fn [copy c](x: i32) -> bool { return true })\n    let ok = g(1)\n}',
    'user type that must be consumed': CLEANUP + HOST + 'type F { s: host.Stream }\nimpl cleanup.MustConsume for F {}\ntype S { @@a: [2]F }',
    'imported record': 'import shared.{Holder}\ntype S { @@a: [2]Holder }',
    'imported enum': 'import shared.{Choice}\nfn f(@@a: [2]Choice) {}',
}
# Reached only in a copy of a generic function, so main must call it.
COPIES = {
    'array literal': HOST + 'fn g(comptime T: Type, a: T) { let x = @@[1]T { move a } }\n'
                     'fn main(system: Host) { g(host.take_stdin(move system)) }\n',
    'buffer of enums': CHOICE + 'import "base:mem"\nfn g(comptime T: Type, a: T, space: mut Allocator) -> mem.Error!void {\n'
                       '    mut @@x = try buffer.reserve(T, mut space, 1)\n    try buffer.push(mut x, move a)\n}\n'
                       'fn main(system: Host) {\n    mut heap = system_allocator()\n'
                       '    g(Choice.Some(host.take_stdin(move system)), mut heap) catch { return }\n}\n',
}
ACCEPTED = {
    'record fields': HOST + 'type S { a: host.Stream, b: host.Stream }',
    'enum payload': CHOICE,
    'option': OPTION + 'type S { a: option.Option(host.Stream) }',
    'error union': HOST + 'error E { A }\nfn f(a: host.Stream) -> E!host.Stream { return move a }',
    # SPEC.md lets a value that must be consumed move into a container.
    'array of a user type that must be consumed': CLEANUP + 'type F { b: Buffer(u8) }\nimpl cleanup.MustConsume for F {}\ntype S { a: [2]F }',
    'buffer of a user type that must be consumed': CLEANUP + 'type F { b: Buffer(u8) }\nimpl cleanup.MustConsume for F {}\ntype S { a: Buffer(F) }',
    'generic function without a token': 'fn g(comptime T: Type, a: T) { let x = [1]T { move a } }\nfn f(a: u8) { g(a) }',
}


class HostTokenElements(unittest.TestCase):
    def check(self, source):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'shared.crk').write_text(SHARED, encoding='utf-8')
            path = Path(folder, 'program.crk')
            path.write_text(source, encoding='utf-8')
            return checked(path)

    def test_every_wrapper_is_refused_at_its_place(self):
        for name, marked in {**{name: text + MAIN for name, text in STORED.items()}, **COPIES}.items():
            with self.subTest(name=name):
                before, after = marked.split('@@')
                with self.assertRaises(Fault) as caught:
                    self.check(before + after)
                found = caught.exception.diagnostic
                self.assertEqual((found.code, found.token.line, found.token.col),
                                 ('E144', before.count('\n') + 1, len(before) - before.rfind('\n')))

    def test_tokens_outside_of_elements_stay_accepted(self):
        for name, source in ACCEPTED.items():
            with self.subTest(name=name):
                self.check(source + MAIN)


if __name__ == '__main__':
    unittest.main()
