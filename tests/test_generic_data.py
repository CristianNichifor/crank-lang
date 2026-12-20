"""Contract checks for explicit nominal specialization of records and enums."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from native_exports import native_calls
from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault, Ty, compile_source
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
from crank_lang.semantics.ownership import owns
from crank_lang.interpreter.runtime import Interpreter
try:
    import test_direct_wasm as scalar
except ModuleNotFoundError:  # imported as tests.test_generic_data
    from tests import test_direct_wasm as scalar


ROOT = Path(__file__).resolve().parents[1]
BOX = 'type Box(comptime T: Type) { value:T }\n'
CHOICE = 'enum Choice(comptime T: Type) { None, Value(T), Last }\n'


class GenericDataTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    execute = scalar.DirectWasmTests.execute

    def test_a_chain_of_records_may_be_deeper_than_the_host_stack(self):
        for leaf in ("u64", "[]u8"):
            chain = "\n".join(f"type R{i} {{ x: {leaf if i == 1499 else f'R{i + 1}'} }}" for i in range(1500))
            _, _, checker, diagnostics = compile_source(chain + "\nfn f(a: R0) {}\nfn main() {}\n")
            self.assertEqual(diagnostics, [])
            lines = []
            Interpreter(lower(checker), lines.append).run()
            self.assertEqual(lines, [])

    def diagnostic(self, source):
        _, _, checker, diagnostics = compile_source(source)
        if diagnostics:
            return diagnostics[0]
        with self.assertRaises(Fault, msg=source) as err:
            lower(checker)
        return err.exception.diagnostic

    def test_examples_have_exact_output_including_plain_type_names(self):
        for relative, expected in [
            ('examples/generic-data.crk', ['Choice(Box(i32)).Value(Box(i32) {value: 7})',
                                           'borrowed sum 15', 'consumed bytes 3']),
            ('tests/pass/generic-data-values.crk', ['Pair(str, Plain) {first: ok, last: Plain {first: 3}}',
                                                    'Message(i32).Idle', 'Plain {first: 5}']),
            ('tests/pass/print-enum-names.crk', ['Level.Info Broken.Empty', '[Level.Debug, Level.Info]',
                                                 'Shape(i32).Dot Shape(i32).Size(3)',
                                                 'Shape(i32).At(Point {x: 1}) Shape(i32).Rect(Rect(i32) {w: 2, h: 4})',
                                                 'Entry {level: Level.Debug, shape: Shape(Level).Size(Level.Info)}']),
        ]:
            with self.subTest(path=relative):
                _, checker, ds, _ = compile_path(ROOT / relative)
                self.assertEqual(ds, [])
                ir = lower(checker)
                lines = []
                vm = Interpreter(ir, lines.append)
                vm.run()
                self.assertEqual((lines, vm.live), (expected, 0))
                for test in ir.tests:
                    vm.test(test)
                    self.assertEqual(vm.live, 0)
                with tempfile.TemporaryDirectory() as temp:
                    out = Path(temp)
                    build_direct(ir, out / 'direct')
                    commands = [[scalar.NODE, ROOT / 'runtime/js/wasm-call.mjs', out / 'direct', '__run']]
                    if scalar.CLANG:
                        build(ir, out / 'clang', target='both')
                        commands += [[out / 'clang' / host_target().program_name],
                                     [scalar.NODE, ROOT / 'runtime/js/wasm-call.mjs', out / 'clang', '__run']]
                    for cmd in commands:
                        run = subprocess.run(cmd, capture_output=True, timeout=15)
                        self.assertEqual(run.returncode, 0, run.stderr)
                        self.assertEqual(run.stdout, ('\n'.join(expected) + '\n').encode())

    def test_instantiation_reuses_field_types_and_keeps_variant_order(self):
        ir = lower(self.checked(BOX + CHOICE + """
            type Family(comptime A:Type, comptime B:Type) {
                head:Box(A), mirror:Box(B), status:Error!Choice(Box(A))
            }
            error Error { Failed }
            fn plain(v:Family(i32,i32)) -> i32 { return v.head.value }
            fn owned(v:Family(i32,Buffer(u8))) -> usize { return v.mirror.value.len }
            fn repeat(v:Choice(Box(i32))) -> i32 {
                match v {
                    Choice(Box(i32)).Last {return 3}
                    Choice(Box(i32)).None {return 1}
                    Choice(Box(i32)).Value(x) {return x.value}
                }
            }
        """))
        instances = {name: decl for name, decl in ir.records.items() if 'display_name' in decl.attrs}
        self.assertEqual(len(instances), 5)
        plain_ty = ir.functions['plain'].attrs['params'][0].attrs['type']
        owner_ty = ir.functions['owned'].attrs['params'][0].attrs['type']
        plain, owner = instances[plain_ty.name], instances[owner_ty.name]
        self.assertFalse(owns(plain_ty, ir.records))
        self.assertTrue(owns(owner_ty, ir.records))
        plain_fields = [f.attrs['type'] for f in plain.children]
        self.assertEqual(plain_fields[0], plain_fields[1])
        self.assertEqual(owner.children[0].attrs['type'], plain_fields[0])
        choice_ty = ir.functions['repeat'].attrs['params'][0].attrs['type']
        self.assertEqual((plain_fields[2].name, plain_fields[2].elem), ('error', choice_ty))
        self.assertEqual([v.value for v in instances[choice_ty.name].children], ['None', 'Value', 'Last'])
        self.assertEqual(instances[choice_ty.name].children[1].attrs['type'], plain_fields[0])
        self.assertEqual(instances[choice_ty.name].attrs['display_name'], 'Choice(Box(i32))')

    def test_owner_reserve_push_rollback_and_subsequent_reuse(self):
        _, checker, ds, _ = compile_path(ROOT / 'tests/pass/generic-data-ownership.crk')
        self.assertEqual(ds, [])
        ir = lower(checker)
        vm = Interpreter(ir)
        for _ in range(3):
            vm.test(ir.tests[0])
            self.assertEqual(vm.live, 0)
        vectors = [(3, 3, 123), (4, 3, 204), (2, 3, 62), (1, 0, 21), (0, 3, 0)] * 3
        cases = [('check', [str(n), str(cap)]) for n, cap, _ in vectors]
        expected = [{'value': str(v)} for _, _, v in vectors]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            build_direct(ir, path)
            self.assertEqual(self.execute(path, cases), expected)
            if scalar.CLANG:
                build(ir, path, target='wasm', optimize=True)
                self.assertEqual(self.execute(path, cases), expected)

    def test_malformed_and_nonconcrete_applications(self):
        for usage, code in [
            ('fn f(a:Box){}', 'E130'), ('fn f(a:Box(i32,u8)){}', 'E130'),
            ('fn f(a:Box()){}', 'E002'), ('fn f(a:Box(7)){}', 'E002'),
            ('type Bad(comptime N:usize){n:N}', 'E130'),
            ('type Bad(comptime A:Type,comptime A:Type){x:A}', 'E104'),
            ('type Bad(A:Type){x:A}', 'E002'),
            ('type Plain{x:u8} fn f(a:Box(Plain(i32))){}', 'E130'),
            ('fn f(comptime N:usize,a:Box(N)){}', 'E130'),
            ('fn f(){let x=Box {value:1}}', 'E130'),
            ('fn f(){let x=Box(i32).Value(1)}', 'E190'),
            ('fn f(a:Box(i32))->Box(u32){return a}', 'E103'),
            ('fn f(a:Choice(i32)){match a { Choice(u8).None {} }}', 'E190'),
            ('fn f(a:Choice(i32)){match a { Choice(i32).None {} }}', 'E192'),
            ('fn f(a:Box(Buffer(u8))){let owner=a}', 'E160'),
            ('fn f(a:Box(Buffer(u8)))->[]u8{return view(a.value)}', 'E171'),
        ]:
            with self.subTest(usage=usage):
                self.assertEqual(self.diagnostic(BOX + CHOICE + usage).code, code)
        self.assertEqual(self.diagnostic(BOX + 'fn f(a:Box([][]u8)){}').code, 'E120')
        for arg in ('Error!i32', '[2]u8', 'void', 'Type', 'IO', 'Cap', 'unknown', 'Box'):
            with self.subTest(arg=arg):
                self.assertEqual(self.diagnostic(BOX + 'context Cap {v:bool} error Error {Failed} fn f(a:Box(' +
                                                 arg + ')){}').code, 'E130')

    def test_storable_type_rules_apply_after_substitution_and_through_buffer(self):
        for source, code in [
            ('type Pool(comptime T:Type){rows:Buffer(T)} fn f(x:Pool([]u8)){}', 'E122'),
            ('type Shell(comptime T:Type){} fn f(x:Shell(Buffer([]u8))){}', 'E120'),
            ('enum Bad(comptime T:Type){V([2][]T)}', 'E120'),
            ('fn f(x:Buffer(i32(bool))){}', 'E130'),
            ('type A { x:i32 } fn f(x:Buffer(A(i32))){}', 'E130'),
        ]:
            with self.subTest(source=source):
                self.assertEqual(self.diagnostic(source).code, code)

    def test_unused_cycles_have_repeatable_source_locations(self):
        for defs in [
            'type Loop(comptime T:Type){x:Loop(T)}',
            'type A(comptime T:Type){x:B(T)}\nenum B(comptime T:Type){V(A(T))}',
            'type Expand(comptime T:Type){x:Expand(Box(T))}',
            'type Indirect(comptime T:Type){x:Plain}\ntype Plain{field:Indirect(i32)}',
        ]:
            with self.subTest(defs=defs):
                source = BOX + defs + '\nfn main() {}'
                errors = [self.diagnostic(source) for _ in range(2)]
                locations = [(d.code, d.message, d.token.line, d.token.col) for d in errors]
                self.assertEqual(locations[0], locations[1])
                self.assertEqual(locations[0][0], 'E121')
                self.assertIn(errors[0].token.line, (2, 3))

    def test_unique_instances_and_repeated_cache_hits(self):
        def unit(count):
            lines = [BOX]
            for i in range(count):
                lines.append(f'type Item{i} {{}}')
                lines.append(f'fn first{i}(v:Box(Item{i})) {{}}')
                lines.append(f'fn again{i}(v:Box(Item{i})) {{}}')
            return '\n'.join(lines)
        checker = self.checked(unit(300))
        self.assertEqual(sum('display_name' in r.attrs for r in checker.records.values()), 300)

    def load_modules(self, directory, sources):
        for name, contents in sources.items():
            (directory / (name + '.crk')).write_text(contents)
        try:
            _, checker, diagnostics, _ = compile_path(directory / 'main.crk')
            return checker, diagnostics
        except Fault as e:
            return None, [e.diagnostic]

    def test_module_identity_and_diamond_reuse(self):
        modules = {
            'shared': 'pub ' + BOX,
            'left': '''import shared.{Box}
                type Mark { id:i32 }
                type Wrapper(comptime T:Type){field:T}
                export fn shared_left()->Box(i32){return Box(i32){value:12}}
                export fn left()->Wrapper(Box(Mark)){
                    return Wrapper(Box(Mark)){field:Box(Mark){value:Mark{id:31}}}
                }
            ''',
            'right': '''import shared.{Box}
                type Mark { id:i32 }
                type Wrapper(comptime T:Type){field:T}
                export fn shared_right(x:Box(i32))->i32{return x.value}
                export fn right()->Wrapper(Box(Mark)){
                    return Wrapper(Box(Mark)){field:Box(Mark){value:Mark{id:42}}}
                }
                export fn accept(x:Wrapper(Box(Mark)))->i32{return x.field.value.id}
            ''',
            'main': '''import left.{shared_left,left}
                import right.{shared_right,right,accept}
                export extern "C" fn result()->i32 {
                    return shared_right(shared_left()) + left().field.value.id + accept(right())
                }
                fn main(){}
            ''',
        }
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            checker, ds = self.load_modules(path, modules)
            self.assertEqual(ds, [])
            ir = lower(checker)
            by_display = {}
            for ty, record in ir.records.items():
                if 'display_name' in record.attrs:
                    by_display.setdefault(record.attrs['display_name'], []).append(ty)
            self.assertEqual({name: len(keys) for name, keys in by_display.items()},
                             {'Box(i32)': 1, 'Box(Mark)': 2, 'Wrapper(Box(Mark))': 2})
            vm = Interpreter(ir)
            self.assertEqual(vm.invoke(ir.functions[ir.exports['result']]), 85)
            build_direct(ir, path / 'direct')
            self.assertEqual(self.execute(path / 'direct', [('result', [])]), [{'value': '85'}])
            if scalar.CLANG:
                build(ir, path / 'clang', target='both')
                self.assertEqual(self.execute(path / 'clang', [('result', [])]), [{'value': '85'}])
                self.assertEqual(native_calls(path / 'clang', [('result', [])]), [85])
            _, ds = self.load_modules(path, {'main': modules['main'].replace('accept(right())',
                                                                            'accept(left())')})
            self.assertEqual([d.code for d in ds], ['E103'])

    def test_private_templates_and_generated_looking_source_names(self):
        library = 'type Hidden(comptime T:Type){ x:T } export fn ok()->i32{return Hidden(i32){x:7}.x}'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            # Forged module-private spellings are reserved since the privacy slice (E207).
            for name, codes in (('Hidden', ('E102', 'E130', 'E204')), ('m1__Hidden', ('E207',))):
                with self.subTest(name=name):
                    _, ds = self.load_modules(path, {'lib': library, 'main':
                        'import lib.{ok}\nfn sneaky(x:' + name + '(i32))->i32{return x.x}'})
                    self.assertTrue(ds)
                    self.assertIn(ds[0].code, codes)
                    self.assertEqual((Path(ds[0].token.file).name, ds[0].token.line), ('main.crk', 2))
            _, ds = self.load_modules(path, {'lib': library, 'main': '''import lib.{ok}
                type m1__Hidden(comptime A:Type){y:A}
                export extern "C" fn answer()->i32{return ok()}
            '''})
            self.assertEqual([d.code for d in ds][:1], ['E207'])
            # A still-legal look-alike of the template spelling does not collide.
            checker, ds = self.load_modules(path, {'lib': library, 'main': '''import lib.{ok}
                type T { id:i32 }
                type template_1_Hidden(comptime A:Type){y:A}
                fn keep(x:template_1_Hidden(T)) -> i32 { return x.y.id }
                export extern "C" fn answer()->i32{return ok()}
            '''})
            self.assertEqual(ds, [])
            ir = lower(checker)
            self.assertEqual(Interpreter(ir).invoke(ir.functions[ir.exports['answer']]), 7)
            self.assertEqual({r.attrs['display_name'] for r in ir.records.values() if 'display_name' in r.attrs},
                             {'Hidden(i32)', 'template_1_Hidden(T)'})

    def test_template_fields_and_arguments_resolve_in_the_source_module(self):
        cases = [
            ('pub type Wrapped(comptime A:Type){x:Secret(A)}',
             'type Secret(comptime A:Type){y:A}'),
            ('pub type Wrapped(comptime A:Type){x:Secret}', 'type Secret{y:i32}'),
            ('pub type Wrapped(comptime A:Type){x:A}\nfn hidden(v:Wrapped(Secret)){}',
             'type Secret{y:i32}'),
            ('pub type Wrapped(comptime A:Type){x:A}\n'
             'fn bad(){let b=Wrapped(Secret){x:Secret{y:4}}}', 'type Secret{y:i32}'),
            ('pub enum Wrapped(comptime A:Type){Empty,Data(A)}\n'
             'fn bad(){let x=Wrapped(Secret).Empty}', 'type Secret{y:i32}'),
            ('pub enum Wrapped(comptime A:Type){Empty}\n'
             'fn bad(e:Wrapped(Secret)){match e { Wrapped(Secret).Empty {} }}', 'type Secret{y:i32}'),
            ('import "base:mem"\npub error Error { include mem.Error }\npub type Wrapped(comptime A:Type){x:A}\n'
             'fn bad()->Error!void { mut heap = system_allocator() let rows=try buffer.reserve(Wrapped(Secret),mut heap,1) return}',
             'type Secret{bytes:Buffer(u8)}'),
        ]
        for lib, secret in cases:
            with self.subTest(lib=lib), tempfile.TemporaryDirectory() as temp:
                path = Path(temp)
                main = 'import lib.{Wrapped}\n' + secret + '\nfn f(v:Wrapped(i32)){}'
                _, ds = self.load_modules(path, {'lib': lib, 'main': main})
                self.assertTrue(ds, 'private entry declaration was silently imported')
                self.assertEqual(Path(ds[0].token.file).name, 'lib.crk')
                self.assertIn(ds[0].code, ('E102', 'E130', 'E204'))
                # Supply the dependency from an explicit import, exposing it in
                # lib's exported wrapper. The identically spelled entry type is separate.
                checker, ds = self.load_modules(path, {'dep': 'pub ' + secret,
                    'lib': 'import dep.{Secret}\n' + lib, 'main': main})
                self.assertEqual(ds, [])
                lower(checker)

    def test_storage_and_display_limits_are_independent_of_instance_count(self):
        def nested(depth):
            ty = 'Box(' * depth + 'i32' + ')' * depth
            return BOX + 'fn accept(v:' + ty + ') {}'

        self.checked(nested(64))
        too_deep = self.diagnostic(nested(65))
        self.assertEqual(too_deep.code, 'E183')
        self.assertIn('64', too_deep.message)
        for length in (4096, 4097):
            with self.subTest(length=length):
                name = 'D' * (length - len('(i32)'))
                # A phantom type parameter contributes to display spelling even
                # though the representation has no payload.
                source = f'type {name}(comptime T:Type) {{}} fn accept(v:{name}(i32)) {{}}'
                if length == 4096:
                    checker = self.checked(source)
                    self.assertIn(name + '(i32)', [r.attrs.get('display_name') for r in checker.records.values()])
                else:
                    error = self.diagnostic(source)
                    self.assertEqual(error.code, 'E183')
                    self.assertIn('4096', error.message)

    def test_specialized_storage_limit_checks_nested_branches_and_record_initializers(self):
        # Box(i32) consumes one level. Wrapping R62 in an array uses
        # exactly 64 levels, while wrapping R63 requires 65.
        declarations = BOX + "type R1 { value: Box(i32) }\n"
        declarations += "".join(f"type R{i} {{ value: R{i - 1} }}\n" for i in range(2, 64))
        declarations += "type Wrapper { size: usize }\n"
        cases = (
            ("if false {} else { let nested: [1]T = [1]T { x } }", "nested"),
            ("match true { true { let nested: [1]T = [1]T { x } } false {} }", "nested"),
            ("let wrapper = Wrapper { size: ([1]T { x }).len }", "["),
        )
        for body, token in cases:
            with self.subTest(body=body):
                generic = declarations + f"fn wrap(comptime T: Type, x: T) {{ {body} }}\n"
                lower(self.checked(generic + "fn use(x: R62) { wrap(R62, x) }"))
                checker = self.checked(generic + "fn use(x: R63) { wrap(R63, x) }")
                with self.assertRaises(Fault) as caught:
                    lower(checker)
                diagnostic = caught.exception.diagnostic
                self.assertEqual((diagnostic.code, diagnostic.token.text), ("E183", token))
                self.assertEqual(diagnostic.message, "Generic data storage exceeds 64 nested levels")

    def test_pure_nominal_payload_preserves_slice_parameter_origin_and_scalar_abi(self):
        from crank_lang.backends.shared.resource_profile import verify_freestanding_wasm
        source = """
            type Block(comptime T:Type){ data:[2]T }
            enum Choice(comptime T:Type){ Value(T) }
            fn payload(words:[]Choice(Block(u8))) -> []u8 {
                match borrow words[0] { Choice(Block(u8)).Value(block) { return block.data } }
            }
            export extern "C" fn sample(x:u8)->u8 {
                let b=Block(u8){data:[2]u8{3,x}}
                let words=[1]Choice(Block(u8)){Choice(Block(u8)).Value(b)}
                return payload(words)[1]
            }
        """
        checker = self.checked(source)
        ir = lower(checker)
        self.assertEqual(ir.functions['payload'].attrs['return_origins'], [0])
        calls = [('sample', ['255']), ('sample', ['0'])]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            _, manifest = build_direct(ir, path, profile='freestanding')
            self.assertEqual(manifest['sample']['params'], ['u8'])
            self.assertEqual(manifest['sample']['return'], 'u8')
            self.assertEqual(verify_freestanding_wasm((path / 'module.wasm').read_bytes()),
                             {'imports': 0, 'memory_grow': 0})
            self.assertEqual(self.execute(path, calls), [{'value': '255'}, {'value': '0'}])
            if scalar.CLANG:
                _, other = build(ir, path, target='wasm', profile='freestanding')
                self.assertEqual(other, manifest)
                self.assertEqual(self.execute(path, calls), [{'value': '255'}, {'value': '0'}])
