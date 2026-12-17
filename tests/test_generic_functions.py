"""Contract regressions for explicit function specialization over nominal data."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault, Node, Ty, compile_source
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter


BOX = 'type Box(comptime U:Type) { value:U }\n'
REPLY = 'enum Reply(comptime U:Type) { Empty, Value(U) }\n'
IDENTITY = 'fn keep(comptime T:Type, x:T)->T { return x }\n'
ROOT = Path(__file__).resolve().parents[1]


class GenericFunctionTests(unittest.TestCase):
    def checked(self, source):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [], [d.message for d in diagnostics])
        return checker

    def diagnostic(self, source):
        _, _, checker, ds = compile_source(source)
        if ds:
            return ds[0]
        with self.assertRaises(Fault, msg=source) as err:
            lower(checker)
        return err.exception.diagnostic

    def modules(self, directory, sources):
        for name, source in sources.items():
            (directory / (name + '.crk')).write_text(source)
        _, checker, diagnostics, _ = compile_path(directory / 'main.crk')
        self.assertEqual(diagnostics, [], [d.message for d in diagnostics])
        return lower(checker)

    def test_unused_definitions_validate_known_shape_and_constraints(self):
        for body, codes in [
            ('fn f(comptime T:Type,x:Box(T))->i32{return x.missing}', ('E107',)),
            ('fn f(comptime T:Type,x:T)->Box(T){return Box(T){other:x}}', ('E103',)),
            ('fn f(comptime T:Type,x:Reply(T)){match x {Reply(T).Empty {}}}', ('E192',)),
            ('fn f(comptime T:Type,x:Reply(T)){match x {Reply(T).Wrong {} Reply(T).Empty {}}}', ('E190',)),
            ('fn f(comptime T:Type,x:Box(T,T)){}', ('E130',)),
            ('fn f(comptime T:Type,x:Box(Unknown)){}', ('E102','E130')),
            ('fn need(comptime T:Type,comptime N:usize,x:Box(T)) where N<=8 {}\n'
             'fn f(comptime A:Type,comptime M:usize,x:Box(A)){need(A,M,x)}', ('E182',)),
        ]:
            with self.subTest(body=body):
                _, _, _, ds = compile_source(BOX + REPLY + body)
                self.assertTrue(ds)
                self.assertIn(ds[0].code, codes)

    def test_concrete_checks_preserve_move_buffer_operator_and_origin_rules(self):
        for definitions, invocation, codes in [
            (IDENTITY, 'fn f(x:Buffer(u8)) { let y=keep(Buffer(u8),move x) }', ('E160',)),
            ('fn rem(comptime T:Type,x:T,y:T)->T{return x%y}',
             'fn f(){let x=rem(f64,3.0,2.0)}', ('E103',)),
            ('import "base:mem"\nerror Error { include mem.Error }\nfn fill(comptime T:Type,x:T)->Error!void{ mut heap = system_allocator() let b=try buffer.fill(mut heap,1,x) return}',
             'fn f()->Error!void{try fill([]u8,view("invalid")) return}', ('E122',)),
            ('type Bin(comptime A:Type){items:[2]A}\n'
             'fn bad_view(comptime T:Type,b:Bin(T))->[]T{return b.items}',
             'fn f()->[]i32{return bad_view(i32,Bin(i32){items:[2]i32{1,2}})}', ('E171',)),
        ]:
            with self.subTest(invocation=invocation):
                self.assertIn(self.diagnostic(definitions + '\n' + invocation).code, codes)

    def test_nested_instantiation_retains_nominal_identity_and_erases_type_arguments(self):
        source = BOX + '''
            fn keep_box(comptime T:Type,b:Box(T),n:i32)->Box(T) {
                if n == 0 {return b}
                return keep_box(T,b,n-1)
            }
            export extern "C" fn sample()->i32 {
                let plain=Box(i32){value:7}
                let deep=Box(Box(i32)){value:plain}
                let one=keep_box(i32,plain,2)
                let two=keep_box(Box(i32),deep,1)
                return one.value + two.value.value
            }
        '''
        ir = lower(self.checked(source))
        sample = ir.functions[ir.exports['sample']]
        self.assertEqual(Interpreter(ir).invoke(sample), 14)
        instances = [fn for fn in ir.functions.values() if fn is not sample]
        self.assertEqual(len(instances), 2)
        self.assertEqual(len({fn.attrs['return'] for fn in instances}), 2)
        for fn in instances:
            self.assertEqual(len(fn.attrs['params']), 2)
            self.assertFalse(any(p.attrs['comptime'] for p in fn.attrs['params']))
            recursive = fn.children[-1].children[0]
            target, args = ir.call_parts(recursive)
            self.assertIs(ir.functions[target], fn)
            self.assertEqual(len(args), 2)
        names = sorted(r.attrs['display_name'] for r in ir.records.values() if 'display_name' in r.attrs)
        self.assertEqual(names, ['Box(Box(i32))', 'Box(i32)'])

    def test_no_aliasing_private_type_arguments_through_shared_import(self):
        modules = {
            'shared': 'pub ' + BOX + 'export ' + IDENTITY,
            'left': '''import shared.{Box,keep}
                type Mark { number:i32 }
                export fn read()->i32 {
                    let v=Box(Mark){value:Mark{number:31}}
                    return keep(Box(Mark),v).value.number
                }''',
            'right': '''import shared.{Box,keep}
                type Mark { flag:bool }
                export fn yes()->bool {
                    let v=Box(Mark){value:Mark{flag:true}}
                    return keep(Box(Mark),v).value.flag
                }''',
            'main': '''import left.{read}
import right.{yes}
type Mark { unrelated:str }
export extern "C" fn sample()->i32 { if yes() {return read()} return 0 }''',
        }
        with tempfile.TemporaryDirectory() as temp:
            ir = self.modules(Path(temp), modules)
        self.assertEqual(Interpreter(ir).invoke(ir.functions[ir.exports['sample']]), 31)
        keys = {key for key, r in ir.records.items() if r.attrs.get('display_name') == 'Box(Mark)'}
        self.assertEqual(len(keys), 2)
        results = [fn.attrs['return'].name for fn in ir.functions.values()]
        for key in keys:
            self.assertEqual(results.count(key), 1)

    def test_module_cannot_capture_callers_private_type_in_type_operand(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder/'library.crk').write_text('fn token(comptime T:Type)->i32{return 1}\n'
                                             'export fn f(comptime U:Type)->i32{return token(Secret)}')
            (folder/'main.crk').write_text('import library.{f}\ntype Secret {v:i32}\nfn main(){f(i32)}')
            try:
                _, _, diagnostics, _ = compile_path(folder/'main.crk')
            except Fault as e:
                diagnostics = [e.diagnostic]
            self.assertTrue(diagnostics)
            self.assertIn(diagnostics[0].code, ('E102','E130','E204'))
            self.assertEqual(Path(diagnostics[0].token.file).name, 'library.crk')

    def test_repeated_uses_share_one_copy_of_function_and_data(self):
        def unit(count):
            lines = [BOX, 'fn touch(comptime T:Type,x:Box(T)){}']
            for i in range(count):
                lines.append(f'type Item{i} {{}}')
                lines.append(f'fn use{i}(x:Box(Item{i})){{touch(Item{i},x) touch(Item{i},x)}}')
            return '\n'.join(lines)
        ir = lower(self.checked(unit(300)))
        self.assertEqual(len(ir.functions), 600)
        self.assertEqual(sum('display_name' in r.attrs for r in ir.records.values()), 300)

    def test_unused_symbolic_data_consume_no_concrete_instances(self):
        definitions = '\n'.join(f'fn unused{i}(comptime T:Type, x:Box(T)){{}}' for i in range(257))
        ir = lower(self.checked(BOX + definitions + '\nfn main(){}'))
        self.assertEqual(set(ir.functions), {'main'})
        self.assertFalse(any('display_name' in r.attrs for r in ir.records.values()))

    def test_forwarded_parameter_order_is_scoped_to_each_function(self):
        source = '''
            type Pair(comptime A:Type,comptime B:Type){first:A,second:B}
            enum Flag { No, Yes }
            impl Equal for Flag from fields
            fn flip(comptime A:Type,comptime B:Type,p:Pair(A,B))->Pair(B,A){
                return Pair(B,A){first:p.second,second:p.first}
            }
            fn forward(comptime B:Type,comptime A:Type,p:Pair(B,A))->Pair(A,B){
                return flip(B,A,p)
            }
            export extern "C" fn sample()->bool {
                let p=Pair(str,Flag){first:"a",second:Flag.Yes}
                let q=forward(str,Flag,p)
                return q.first == Flag.Yes and q.second == "a"
            }
        '''
        ir = lower(self.checked(source))
        self.assertIs(Interpreter(ir).invoke(ir.functions[ir.exports['sample']]), True)

    def test_function_calls_require_explicit_admitted_type_operands(self):
        source = BOX + 'context Cap {n:i32}\nfn token(comptime T:Type)->i32{return 1}\n'
        for arg in ('Cap', 'void', 'Type', 'IO', 'Box', 'Box(i32,u8)', '7'):
            with self.subTest(arg=arg):
                self.assertIn(self.diagnostic(source + f'fn main(){{token({arg})}}').code,
                              ('E102','E108','E130'))
        self.assertEqual(self.diagnostic(IDENTITY + 'fn main(){keep(7)}').code,'E360')

    def test_fixed_buffer_owner_rejections_require_concrete_specialization(self):
        for body in (
            'import "base:mem"\nfn bad(x:Owner)->mem.Error!void { mut heap=system_allocator() let b=try fixed_buffers.filled(Owner,mut heap, 2,move x) return}',
            'fn bad(b:mut fixed_buffers.FixedBuffer(Owner))->fixed_buffers.Error!Owner {return fixed_buffers.get(Owner,mut b,0)}',
        ):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / 'main.crk'
                path.write_text('import "core:fixed_buffers"\ntype Owner {data:Buffer(u8)}\n' + body)
                _, checker, diagnostics, _ = compile_path(path)
                self.assertEqual(diagnostics, [])
                with self.assertRaises(Fault) as err:
                    lower(checker)
                self.assertEqual(err.exception.diagnostic.code, 'E122')

    def test_base_and_specialization_share_data_instances(self):
        base = BOX + '\n'.join(f'type Item{i} {{}} fn use{i}(x:Box(Item{i})){{}}'
                               for i in range(255))
        body = 'fn make(comptime T:Type, x:T){let b=Box(T){value:x}}'
        src = base + '\n' + body + '\nfn main(){make(Item0,Item0{}) make(bool,true)}'
        ir = lower(self.checked(src))
        self.assertEqual(sum('display_name' in r.attrs for r in ir.records.values()), 256)
        ir = lower(self.checked(src + '\nfn extra(){make(i32,1) make(bool,false)}'))
        self.assertEqual(sum('display_name' in r.attrs for r in ir.records.values()), 257)

    def test_runtime_ir_contains_only_concrete_types_and_function_operands(self):
        ir = lower(self.checked(BOX + REPLY + """
            fn reply(comptime T:Type,x:T)->Reply(Box(T)){return Reply(Box(T)).Value(Box(T){value:x})}
            fn use(comptime U:Type,x:U)->U{
                let r=reply(U,x)
                match r {Reply(Box(U)).Empty{return x} Reply(Box(U)).Value(b){return b.value}}
            }
            fn main(){use(str,"x")}
        """))
        def inspect(value):
            if isinstance(value, Node):
                self.assertFalse(value.attrs.get('comptime'))
                self.assertFalse(value.attrs.get('type_params'))
                if value.kind == 'call':
                    name, args = ir.call_parts(value)
                    if name in ir.functions:
                        self.assertEqual(len(args), len(ir.functions[name].attrs['params']))
                inspect(value.attrs)
                inspect(value.children)
            elif isinstance(value, Ty):
                self.assertFalse(value.args)
                self.assertNotIn(value.name, ('T','U','Type','Box','Reply'))
                inspect(value.elem)
            elif isinstance(value, dict):
                for item in value.values():
                    inspect(item)
            elif isinstance(value, (tuple,list)):
                for item in value:
                    inspect(item)
        inspect(ir.program)

    def test_expanding_specializations_stop_with_repeatable_diagnostic(self):
        src = BOX + '''
            fn expand(comptime T:Type,x:T){expand(Box(T),Box(T){value:x})}
            fn main(){expand(i32,1)}
        '''
        first = self.diagnostic(src)
        second = self.diagnostic(src)
        self.assertEqual(first.code,'E183')
        self.assertEqual((first.code, first.token.line, first.token.col),
                         (second.code, second.token.line, second.token.col))

    def test_ownership_fixture_on_repeated_interpreter_calls(self):
        _, checker, ds, _ = compile_path(ROOT/'tests/pass/generic-function-specialization.crk')
        self.assertEqual(ds, [], [d.message for d in ds])
        ir = lower(checker)
        vm = Interpreter(ir)
        for _ in range(2):
            for case in ir.tests:
                vm.test(case)
                self.assertEqual(vm.live, 0)
