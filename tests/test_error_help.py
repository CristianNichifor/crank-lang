"""The diagnostics about error enums: the names a reader can write, and help that leads to a program that compiles."""
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.frontend.modules import compile_path

OWN = 'error Error { Own = "own" }\n'
MAIN = 'fn main(host: Host) { }\n'
# An expression that fails, the enum it fails with as the reader writes it, and
# what the function around it needs.
FAILING = {
    'buffer': ('try buffer(u8, mut s, 3)', 'mem.Error', ''),
    'arena': ('try arena(mut s, 64)', 'mem.ArenaError', ''),
    'checked': ('try int.checked_add(1, 2)', 'number.Error', ''),
    'input': ('try io.read_all(mut s)', 'io.Error', 'using IO'),
    'arguments': ('try os.args(host, mut s)', 'host.Error', ''),
    'library': ('try map.new(i32, mut s, 2)', 'map.Error', ''),
    'task': ('try task.check(task.never_cancelled())', 'task.Error', ''),
}


class ErrorHelp(unittest.TestCase):
    def check(self, source, **modules):
        """The first diagnostic of a program, or None."""
        with tempfile.TemporaryDirectory() as directory:
            for name, text in modules.items(): (Path(directory) / f'{name}.crk').write_text(text)
            path = Path(directory) / 'main.crk'
            path.write_text(source)
            try: diagnostics = compile_path(path)[2]
            except Fault as fault: return fault.diagnostic
        return next(iter(diagnostics), None)

    def accepted(self, source, **modules):
        found = self.check(source, **modules)
        self.assertIsNone(found, found and (found.code, found.message, found.hint, source))

    def rejected(self, source, code, message, **modules):
        found = self.check(source, **modules)
        self.assertIsNotNone(found, source)
        self.assertEqual((found.code, found.message), (code, message))
        self.assertNotRegex(f'{found.message} {found.hint}', r'\bm\d+__')
        return found.hint

    def test_the_layout_of_a_call_does_not_matter(self):
        bodies = {
            'checked': 'fn main() { let n = int\n        .checked_add(1, 2) catch 0\n    print(n)\n}\n',
            'checked after a comment': 'fn main() { let n = int.checked_add // the sum\n        (1, 2) catch 0\n    print(n)\n}\n',
            'buffer': 'fn main() { mut heap = system_allocator() let b = buffer // three bytes\n        (u8, mut heap, 3) catch |_e| { return }\n    print(b.len)\n}\n',
            'task': 'fn main() { let c = task // none\n        .never_cancelled()\n    task.check(c) catch |_e| { return }\n    print(3)\n}\n',
        }
        from crank_lang.tooling.source_formatter import format_source
        for name, source in bodies.items():
            for text in dict.fromkeys((source, format_source(source))):
                with self.subTest(name=name, text=text):
                    self.accepted(text)
                    diagnostics = compile_source(text)[3]
                    self.assertEqual(diagnostics, [])

    def test_the_include_and_the_handler_of_a_try_compile(self):
        for name, (call, enum, using) in FAILING.items():
            head = {'library': 'import "core:map"\n', 'input': 'import "core:io"\n'}.get(name, '')
            body = lambda call: (f'fn f(host: ref Host) -> Error!void {using} {{\n    mut s = system_allocator()\n'
                                 f'    {"mut" if name == "arena" else "let"} x = {call}\n}}\n' if 'mut s' in call else
                                 f'fn f() -> Error!void {using} {{\n    {"" if name == "task" else "let x = "}{call}\n}}\n')
            with self.subTest(name=name):
                hint = self.rejected(head + OWN + body(call) + MAIN, 'E311', f'try would change the error type from {enum} to Error')
                line = re.search(r'import "[^"]+"( as \w+)?', hint)
                include = re.search(r'include [\w.]+', hint)[0]
                self.accepted((line[0] + '\n' if line else '') + head + OWN.replace('Own', f'{include}, Own') + body(call) + MAIN)
                if name == 'arena':  # catch takes no arena
                    self.assertIn('open it in a function of its own that fails with mem.ArenaError', hint)
                    self.accepted('import "base:mem"\n' + OWN + 'fn inner() -> mem.ArenaError!void { mut heap = system_allocator() mut x = try arena(mut heap, 64) }\n'
                                  'fn f() -> Error!void { inner() catch |_e| { fail Error.Own } }\n' + MAIN)
                    continue
                catch = re.search(r'catch \|(\w+)\|', hint)[0]
                handled = body(call.removeprefix('try ') + f' {catch} {{ fail Error.Own }}')
                self.accepted(head + OWN + (handled if '|_e|' in catch else handled.replace('{ fail', '{ print(error_message(e)) fail')) + MAIN)

    def test_an_include_that_cannot_compile_is_not_proposed(self):
        call = 'fn f() -> Error!void { mut heap = system_allocator() let b = try buffer(u8, mut heap, 3) }\n' + MAIN
        hint = self.rejected('error Error { OutOfMemory }\n' + call, 'E311', 'try would change the error type from mem.Error to Error')
        self.assertIn('both declare OutOfMemory', hint)
        self.assertNotIn('add include', hint)
        # The enum of another file: its author adds an include, not this reader.
        hint = self.rejected('import errors.{Error}\n' + call, 'E311', 'try would change the error type from mem.Error to Error',
                             errors='pub error Error { Own }\n')
        self.assertNotIn('add include', hint)

    def test_an_imported_enum_has_the_name_the_reader_gave_it(self):
        call = 'fn f() -> Error!i32 { mut heap = system_allocator() mut m = try table.new(i32, mut heap, 2) return 1 }\n' + MAIN
        hint = self.rejected('import "core:map" as table\n' + OWN + call, 'E311', 'try would change the error type from table.Error to Error')
        self.assertIn('include table.Error', hint)

    def test_a_clash_names_both_enums(self):
        library = 'pub error ReadError { Empty }\n'
        source = 'import parse.{ReadError}\nerror Error { include ReadError, %s }\n' + MAIN
        hint = self.rejected(source % 'Empty', 'E310', 'Variant Empty of Error clashes with ReadError.Empty', parse=library)
        self.assertIn('Rename a variant of your own', hint)
        self.accepted(source % 'Blank', parse=library)

    def test_enums_that_include_each_other(self):
        hint = self.rejected('error A { include B, X }\nerror B { include A, Y }\n' + MAIN, 'E310', 'Error enums include each other: A -> B -> A')
        self.assertEqual(hint, 'Remove one of these includes.')
        self.accepted('error A { include B, X }\nerror B { Y }\n' + MAIN)

    def test_a_namespace_that_a_local_shadows(self):
        source = '%s\nerror Error { include %s.Error }\nfn main(host: Host) -> Error!void {\n    mut s = system_allocator()\n    let t = try os.args(ref host, mut s)\n    print(t.len)\n}\n'
        hint = self.rejected(source % ('import "core:host"', 'host'), 'E293', 'Local name host shadows an imported namespace')
        line = re.search(r'import .*', hint)[0]
        self.accepted(source % (line, line.rsplit(' ', 1)[1]))

    def test_a_namespace_without_its_import(self):
        for namespace, enum in (('mem', 'Error'), ('io', 'Error'), ('map', 'Error'), ('c', 'Error')):
            source = f'fn f() -> {namespace}.{enum}!i32 {{ return 1 }}\n' + MAIN
            with self.subTest(namespace=namespace):
                hint = self.rejected(source, 'E294', f'Unknown namespace {namespace}')
                self.accepted(re.search(r'import "[^"]+"', hint)[0] + '\n' + source)

    def test_an_error_where_its_text_is_expected(self):
        for wrong, right in (
                ('fn s(e: Error) -> str { return e }', 'fn s(e: Error) -> str { return error_message(e) }'),
                ('fn s(e: Error) -> bool { return e == "own" }', 'fn s(e: Error) -> bool { return error_message(e) == "own" }')):
            with self.subTest(wrong=wrong):
                found = self.check(OWN + wrong + '\n' + MAIN)
                self.assertEqual((found.code, found.hint), ('E103', 'Write error_message(e) for the text of an error value e.'))
                self.accepted(OWN + right + '\n' + MAIN)

    def test_an_error_value_where_another_enum_is_expected(self):
        """No help for a value of an error enum sends the reader to 'as', which converts numbers only."""
        enums = 'error Narrow { A }\nerror Wide { include Narrow, C }\nerror Other { B }\nfn take(e: Wide) { print(error_name(e)) }\n'
        on = ('fail, try and return try pass Narrow on as Wide. Elsewhere its type stays: '
              'take Narrow here, or call a function that fails with Wide.')
        match = 'One error enum does not convert to another: match on the value and name the variant of {} to use.'
        for body, hint in (('fn f(why: Narrow) { take(why) }', on),
                           ('fn f(why: Narrow) { let x: Wide = why print(error_name(x)) }', on),
                           ('fn f(why: Narrow) -> Wide { return why }', on),
                           ('fn f(why: Other) { take(why) }', match.format('Wide')),
                           ('fn f(why: Wide) -> Narrow { return why }', match.format('Narrow')),
                           ('fn f(why: Narrow) -> i32 { return why }', ''),
                           ('fn f() { take(3) }', '')):
            with self.subTest(body=body):
                found = self.check(enums + body + '\n' + MAIN)
                self.assertEqual((found.code, found.hint or ''), ('E103', hint))
        # What the help names compiles.
        self.accepted(enums + 'fn n() -> Narrow!void { fail Narrow.A }\nfn a() -> Wide!void { return try n() }\n'
                      'fn b() -> Wide!void { n() catch |why| { fail why } }\n'
                      'fn c() { a() catch |why| { take(why) } b() catch |why| { take(why) } }\n' + MAIN)

    def test_an_error_that_is_returned(self):
        source = OWN + 'fn f() -> Error!i32 { return Error.Own }\n' + MAIN
        hint = self.rejected(source, 'E103', 'Expected i32, found Error')
        self.assertEqual(hint, 'Write fail in place of return to leave with an error.')
        self.accepted(source.replace('return', 'fail'))

    def test_fail_without_a_value(self):
        source = OWN + 'fn f() -> Error!i32 { fail }\n' + MAIN
        self.assertEqual(self.rejected(source, 'E002', 'fail needs the error to fail with on the same line'), 'Write fail Error.Variant.')
        self.accepted(source.replace('fail }', 'fail Error.Own }'))

    def test_a_type_that_is_no_error_enum(self):
        rest = 'fn f() -> Error!i32 { return 1 }\n' + MAIN
        hint = self.rejected('enum Error { Bad, Worse }\n' + rest, 'E313', 'Error is not an error enum')
        self.assertIn('Write error Error { ... } in place of enum Error { ... }', hint)
        self.accepted('error Error { Bad, Worse }\n' + rest)
        self.assertIn('is a record type', self.rejected('type Error { n: i32 }\n' + rest, 'E313', 'Error is not an error enum'))


if __name__ == '__main__':
    unittest.main()
