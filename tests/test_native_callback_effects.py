"""Conservative native callback proofs include implicit destruction edges."""
import copy
from pathlib import Path
import tempfile
import unittest
from crank_lang.frontend.frontend import Node, Ty
from tools.checks.conformance import checked
from crank_lang.semantics.native_callback_effects import (compute_native_callback_effects,
    analyze_native_callback_effects, verify_native_callback_effects, FIELD, FLAG)


class NativeCallbackEffectsTests(unittest.TestCase):
    def program(self, source):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'program.crk'
            path.write_text(source)
            return checked(path)

    def effects(self, source):
        return compute_native_callback_effects(self.program(source))

    def test_consumed_empty_owner_and_forwarding_conservatively_have_effects(self):
        summaries=self.effects('''fn consume(b:Buffer(u8)) {}
        fn forward(b:Buffer(u8))->Buffer(u8) {return move b}
        fn read(b:ref Buffer(u8))->usize {return b.len}
        fn mutate(b:mut Buffer(u8)) {}
        fn scalar(x:i32)->i32 {return x}
        ''')
        for name in ('consume','forward','mutate'):
            self.assertTrue(summaries[name]['may_callback'],name)
        for name in ('read','scalar'):
            self.assertFalse(summaries[name]['may_callback'],name)

    def test_owned_temporaries_discard_and_later_try_arguments_are_effectful(self):
        summaries=self.effects('''import "base:mem"
error Error { include mem.Error, No = "no" }
fn make()->Error!Buffer(u8) { mut heap = system_allocator() return try buffer(u8,mut heap,1)}
        fn failer()->Error!i32 {fail Error.No}
        fn consume(b:Buffer(u8), n:i32) {}
        fn run()->Error!void {consume(try make(),try failer()) return}
        fn ignored()->Error!void {try make() return}
        ''')
        for name in ('make','consume','run','ignored'):
            self.assertTrue(summaries[name]['may_callback'],name)
        self.assertFalse(summaries['failer']['may_callback'])

    def test_nested_record_fields_deferred_calls_and_recursive_propagation(self):
        summaries=self.effects('''import "base:mem"
error Error { include mem.Error }
type Box {bytes:Buffer(u8)}
        fn consume(b:Buffer(u8)) {}
        fn nested()->Error!Box { mut heap = system_allocator() return Box{bytes:try buffer(u8,mut heap,1)}}
        fn recur(n:i32)->Error!void {if n>0 {try other(n-1)} return}
        fn other(n:i32)->Error!void { mut heap = system_allocator() if n>0 {try recur(n-1)} let b=try buffer(u8,mut heap,1) consume(move b) return}
        fn borrowed(b:mut Buffer(u8)) {}
        fn defer_owned()->Error!void { mut heap = system_allocator() mut b=try buffer(u8,mut heap,1) defer borrowed(mut b) return}
        ''')
        for name in ('consume','nested','recur','other','defer_owned'):
            self.assertTrue(summaries[name]['may_callback'],name)

    def test_pure_recursive_and_readonly_projection_graph_remains_pure(self):
        summaries=self.effects('''type Box {bytes:Buffer(u8)}
        fn read(x:ref Box)->usize {return x.bytes.len}
        fn recurse(n:i32)->i32 {if n>0 {return recurse(n-1)} return 0}
        fn inspect(xs:[]Box)->usize {mut n:usize=0 for x in xs {n+=read(ref x)} return n}
        ''')
        self.assertTrue(all(not s['may_callback'] for s in summaries.values()))

    def test_future_nodes_intrinsics_and_foreign_calls_are_not_pure(self):
        ir=self.program('fn pure()->i32 {return 1}')
        fn=ir.functions['pure']
        unknown=Node('future_expression',fn.token,attrs={'resolved':Ty('i32')})
        fn.children.insert(0,unknown)
        self.assertTrue(compute_native_callback_effects(ir)['pure']['may_callback'])
        fn.children[0]=Node('call',fn.token,children=[Node('name',fn.token,'future_intrinsic')],attrs={'resolved':Ty('void')})
        self.assertTrue(compute_native_callback_effects(ir)['pure']['may_callback'])
        fn.children[0].children[0].value='foreign_fn'
        ir.foreign_functions['foreign_fn']=Node('fn',fn.token,attrs={'params':[],'return':Ty('void')})
        self.assertTrue(compute_native_callback_effects(ir)['pure']['may_callback'])

    def test_provider_free_ir_stays_unchanged_and_forged_evidence_rejected(self):
        ir=self.program('fn consume(b:Buffer(u8)) {} fn pure()->i32 {return 1}')
        before=copy.deepcopy(ir.dump())
        analyze_native_callback_effects(ir)
        self.assertEqual(ir.dump(),before)
        # The analysis uses presence, not descriptor code; descriptor validity
        # is independently checked by the main IR verifier.
        ir.native_providers={'fixture':object()}
        from crank_lang.semantics.arena_provenance import ArenaProvenance
        ArenaProvenance(ir).run()
        analyze_native_callback_effects(ir)
        verify_native_callback_effects(ir)
        self.assertTrue(ir.functions['consume'].attrs['allocator_effects'][FLAG])
        self.assertNotIn(FLAG,ir.functions['pure'].attrs['allocator_effects'])
        ir.functions['consume'].attrs[FIELD]['may_callback']=False
        with self.assertRaises(ValueError):verify_native_callback_effects(ir)
        analyze_native_callback_effects(ir)
        ir.functions['consume'].attrs['allocator_effects'].pop(FLAG)
        with self.assertRaises(ValueError):verify_native_callback_effects(ir)


if __name__ == '__main__':unittest.main()
