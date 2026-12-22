"""Malformed emission IR fails early; supported value/place forms remain valid."""
import copy
import unittest
from crank_lang.frontend.frontend import Node, Ty, compile_source
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError, verify_ir, addressable


class IRVerifyTests(unittest.TestCase):
    def compile(self, source):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [], [d.message for d in diagnostics])
        return lower(checker)

    def malformed(self, ir):
        with self.assertRaises(IRInvariantError) as caught: verify_ir(ir)
        error = caught.exception.diagnostic
        self.assertEqual(error.code, 'I001')
        self.assertGreater(error.token.line, 0)
        self.assertIn('Compiler IR invariant', error.message)

    def test_missing_and_nonconcrete_runtime_types(self):
        for ty in (None, Ty('T'), Ty('array', Ty('u8'), 'N'), Ty('Box', args=(Ty('i32'),))):
            with self.subTest(ty=ty):
                ir = self.compile('fn main()->i32 {return 1}')
                ir.functions['main'].attrs['return'] = ty
                self.malformed(ir)
        ir = self.compile('fn main()->i32 {return 1}')
        del ir.functions['main'].children[0].children[0].attrs['resolved']
        self.malformed(ir)

    def test_failure_precedence_within_one_function(self):
        # Native-authority checks report before signature, declaration and node
        # checks, even when their offending node follows the other failures.
        source = 'fn main()->i32 {\n let a: i32 = 1\n let b: i32 = a\n return b\n}'
        cases = (
            ({'visit', 'native'}, 'native authority must be directly constructed', 3),
            ({'declaration', 'native'}, 'native authority must be directly constructed', 3),
            ({'visit', 'declaration'}, 'declaration disagrees with binding metadata', 3),
            ({'visit'}, 'value has no resolved type', 2),
        )
        for mutations, message, line in cases:
            with self.subTest(mutations=sorted(mutations)):
                ir = self.compile(source)
                body = ir.functions['main'].children
                if 'visit' in mutations: del body[0].children[0].attrs['resolved']
                if 'declaration' in mutations: body[1].attrs['resolved'] = Ty('u64')
                if 'native' in mutations: body[1].attrs['resolved'] = Ty('NativeAllocator')
                with self.assertRaises(IRInvariantError) as caught: verify_ir(ir)
                self.assertIn(message, caught.exception.diagnostic.message)
                self.assertEqual(caught.exception.diagnostic.token.line, line)

    def test_dangling_cross_function_and_mismatched_binding_references(self):
        for mutation in ('dangling', 'foreign', 'type'):
            ir = self.compile('fn a(x:i32)->i32{return x} fn b(y:i32)->i32{return y}')
            ref = ir.functions['a'].children[0].children[0]
            if mutation == 'dangling': ref.attrs['binding'] = 9999
            elif mutation == 'foreign': ref.attrs['binding'] = ir.functions['b'].attrs['params'][0].attrs['binding']
            else: ref.attrs['resolved'] = Ty('u64')
            self.malformed(ir)

    def test_borrowed_parameters_never_acquire_owning_cleanup(self):
        for mode in ('ref', 'mut'):
            ir = self.compile('fn use(p:'+mode+' Buffer(u8))->usize{return p.len}')
            fn = ir.functions['use']; p = fn.attrs['params'][0]
            fn.children.insert(0, Node('drop', p.token, p.value, attrs={'binding':p.attrs['binding'],'type':p.attrs['type']}))
            self.malformed(ir)

    def test_owning_iterator_alias_never_acquires_cleanup(self):
        ir = self.compile('fn use(p:mut Buffer(Buffer(u8))){for mut child in p {assert_equal(child.len,0)}}')
        loop = ir.functions['use'].children[0]
        identity = loop.attrs['binding']
        loop.attrs['body'].append(Node('drop',loop.token,loop.value,attrs={'binding':identity,'type':ir.binding_info[identity]['type']}))
        self.malformed(ir)

    def test_computed_mutable_and_owner_ref_operands_are_rejected(self):
        ir = self.compile('fn change(n:mut i32){} fn main(){mut n=1 change(mut n)}')
        call = ir.functions['main'].children[1].children[0]
        call.children[1].children[0] = Node('literal', call.token, 1, attrs={'resolved':Ty('i32')})
        self.malformed(ir)
        ir = self.compile('import "base:mem"\n\nerror Error { include mem.Error }\n\nfn read(p:ref Buffer(u8))->usize{return p.len} fn run()->Error!usize { mut heap = system_allocator() let p=try buffer.fill(mut heap,1,1 as u8) return read(p)}')
        call = ir.functions['run'].children[-1].children[0]
        call.children[1] = Node('array', call.token, children=[], attrs={'resolved':Ty('buffer',Ty('u8'))})
        self.malformed(ir)

    def test_arity_and_mutable_call_recipe_match_resolved_signature(self):
        ir = self.compile('fn read(n:ref i32)->i32{return n} fn main()->i32{return read(1)}')
        ir.functions['main'].children[0].children[0].children.pop()
        self.malformed(ir)

    def test_synthetic_length_is_snapshot_real_record_field_is_place(self):
        ir = self.compile('''import "base:mem"

error Error { include mem.Error }

type Count{len:usize}
            fn read(n:ref usize)->usize{return n}
            fn generic(comptime T:Type,n:ref T)->T{return n}
            fn run()->Error!usize {
                mut heap = system_allocator()
                let a=[2]u8{1,2} let view=view(a) let p=try buffer.fill(mut heap,1,1 as u8)
                let c=Count{len:7}
                return read(a.len)+read(view.len)+read(p.len)+read(c.len)+generic(usize,3)
            }''')
        verify_ir(ir)
        ret = ir.functions['run'].children[-1]
        from crank_lang.frontend.frontend import expression_children
        members=[]
        def visit(n):
            if n.kind=='member': members.append(n)
            for c in expression_children(n): visit(c)
        visit(ret)
        self.assertEqual([addressable(m) for m in members], [False,False,False,True])

    def test_rooted_readonly_alias_void_results_and_type_operands_survive(self):
        self.compile('''import "base:mem"

error Error { include mem.ArenaError, include mem.Error, Expected = "expected" }

fn read(p:ref Buffer(u8))->usize{return p.len}
            fn run()->Error!usize {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64) let p=try buffer.reserve(u8,mut a,1)
                return read(p)
            }
            fn empty()->Error!void {fail Error.Expected}
            fn main(){empty() catch assert(true)}
        ''')


    def test_borrow_storage_type_mismatch_is_rejected(self):
        ir = self.compile('fn read(n:ref i32)->i32{return n} fn main()->i32{let n=1 return read(n)}')
        ir.functions['read'].attrs['params'][0].attrs['type'] = Ty('i64')
        identity = ir.functions['read'].attrs['params'][0].attrs['binding']
        ir.binding_info[identity]['type'] = Ty('i64')
        ir.functions['read'].children[0].children[0].attrs['resolved'] = Ty('i64')
        self.malformed(ir)

    def test_context_fields_mutable_aliases_and_lowered_enum_bindings(self):
        self.compile('''context Counter{value:mut i32}
            enum E{Value(i32),Empty}
            fn bump(n:mut i32){n+=1}
            fn use() using Counter {bump(mut context.value)}
            fn inspect(e:E)->i32 {match e {E.Value(n){return n} E.Empty{return 0}}}
            fn main(){mut n=1 if true {let alias=mut n bump(mut alias)}
                with Counter=Counter{value:0}{use()}
            }
        ''')

    def test_supplied_ir_is_verified_by_both_emitters(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        ir = self.compile('fn main()->i32{return 1}')
        ir.functions['main'].attrs['return'] = Ty('T')
        for emitter in (CBackend, DirectWasmBackend):
            with self.subTest(emitter=emitter.__name__):
                with self.assertRaises(IRInvariantError): emitter(copy.deepcopy(ir))

    def test_implicit_context_precedes_same_named_scalar_binding(self):
        ir = self.compile('''context C{value:mut i32}
            context D{value:mut i32}
            fn unused(context:i32){}
            fn use(context:i32)->i32 using C {
                with D=D{value:3}{context.value+=1}
                return context.value
            }
        ''')
        fn = ir.functions['use']
        reference = fn.children[-1].children[0].children[0]
        self.assertEqual(reference.value,'context')
        self.assertNotIn('binding',reference.attrs)
        reference.attrs['binding'] = fn.attrs['params'][0].attrs['binding']
        self.malformed(ir)
        _,_,_,diagnostics = compile_source('fn bad(context:i32)->i32{return context}')
        self.assertEqual(diagnostics[0].code,'E140')

    def test_implicit_context_type_must_match_nearest_capability(self):
        ir = self.compile('context C{n:mut i32} context D{n:mut i32} fn use()->i32 using C{return context.n}')
        ir.functions['use'].children[0].children[0].children[0].attrs['resolved']=Ty('D')
        self.malformed(ir)


class PassVerificationTests(unittest.TestCase):
    def checked(self, source):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        return checker

    def stage_error(self, operation, stage, text):
        from crank_lang.ir.pass_verify import verification

        with verification("direct-wasm"), self.assertRaises(IRInvariantError) as caught:
            operation()
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic.code, "I001")
        self.assertIn(stage, diagnostic.message)
        self.assertIn(text, diagnostic.message)
        self.assertGreater(diagnostic.token.line, 0)
        return diagnostic

    def test_bad_specialization_is_reported_before_allocator_lowering(self):
        from unittest.mock import patch
        from crank_lang.frontend.frontend import Checker

        checker = self.checked("fn id(x: i32) -> i32 { return x }\nfn main() -> i32 { return id(2) }")
        original = Checker.check

        def corrupt(compiler):
            errors = original(compiler)
            call = compiler.functions["main"].children[0].children[0]
            call.children[1].attrs["resolved"] = Ty("bool")
            return errors

        with patch.object(Checker, "check", corrupt), patch("crank_lang.ir.allocator_lowering.lower_allocators") as later:
            diagnostic = self.stage_error(lambda: lower(checker), "concrete specialization",
                                          "concrete operand for id has type bool, expected i32")
        self.assertEqual(diagnostic.token.line, 2)
        later.assert_not_called()

    def test_bad_reused_ir_is_checked_on_backend_entry(self):
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        ir = lower(self.checked("fn main() -> i32 { return 1 }"))
        del ir.functions["main"].children[0].children[0].attrs["resolved"]
        self.stage_error(lambda: DirectWasmBackend(ir), "Direct Wasm reused IR", "function main")

    def test_missing_automatic_cleanup_is_reported_at_insertion(self):
        from pathlib import Path
        from unittest.mock import patch
        from crank_lang.semantics import liveness
        from crank_lang.frontend.modules import compile_path

        _, program, diagnostics, _ = compile_path(Path(__file__).resolve().parents[1] / "examples/direct-ownership.crk")
        self.assertEqual(diagnostics, [])
        original = liveness.insert_last_use_drops

        def omit(ir, *, record=None):
            original(ir, record=record)
            for fn in ir.functions.values():
                for index, node in enumerate(fn.children):
                    if node.kind == "drop" and node.attrs.get("automatic"):
                        del fn.children[index]
                        return
            self.fail("fixture must insert a last-use drop")

        with patch.object(liveness, "insert_last_use_drops", omit):
            self.stage_error(lambda: lower(program), "drop insertion", "missing, duplicate or reordered")

    def test_forged_slab_proof_is_replayed_without_mutating_the_ir(self):
        from pathlib import Path
        from crank_lang.ir.pass_verify import nodes, slab_proofs
        from tools.checks.conformance import checked

        ir = checked(Path(__file__).resolve().parents[1] / "tests/pass/str-elements.crk")
        fn, node = next((name, node) for name, fn in ir.functions.items() for node in nodes(fn.children)
                        if node.attrs.get("proof") == "slab-brand")
        before = ir.dump()
        slab_proofs(ir)
        self.assertEqual(ir.dump(), before)
        source = node.children[1].children[0]
        source.attrs["binding"] = -100
        self.stage_error(lambda: slab_proofs(ir), "slab-brand proof", f"function {fn}")
        self.assertEqual(node.attrs["proof"], "slab-brand")

    def test_deleted_join_is_reported_at_task_lowering(self):
        from pathlib import Path
        from unittest.mock import patch
        from crank_lang.frontend.modules import compile_path
        from crank_lang.ir import enum_lowering
        from crank_lang.ir.pass_verify import nodes

        source = Path(__file__).resolve().parents[1] / "tests/pass/task-arena-owners.crk"
        _, checker, diagnostics, _ = compile_path(source)
        self.assertEqual(diagnostics, [])
        original = enum_lowering.lower_matches

        def omit_join(ir, checker):
            original(ir, checker)
            for fn in ir.functions.values():
                for node in nodes(fn.children):
                    if "task_join" in node.attrs:
                        del node.attrs["task_join"]
                        node.value = "ref"
                        return
            self.fail("fixture must have a concrete task join")

        with patch.object(enum_lowering, "lower_matches", omit_join):
            self.stage_error(lambda: lower(checker), "task binding", "missing or duplicate join")

    def test_pruning_rejects_missing_task_entry(self):
        from dataclasses import replace
        from crank_lang.ir.pass_verify import pruned_functions

        ir = lower(self.checked("fn main() -> i32 { return 1 }"))
        corrupted = replace(ir, task_functions={"lost_task"})
        self.stage_error(lambda: pruned_functions(ir, corrupted, "task pruning", target="direct-wasm"),
                         "task pruning", "task table names a missing definition")

    def test_bad_wasm_rewrite_stops_before_publishing(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from crank_lang.backends.direct_wasm import direct_wasm
        from crank_lang.backends.direct_wasm.wasm_binary import local_get

        checker = self.checked("fn main() -> i32 { return 1 }")
        with TemporaryDirectory() as temp:
            output = Path(temp) / "output"
            with patch.object(direct_wasm, "fold_offsets", return_value=local_get(127)), \
                    patch.object(direct_wasm, "forward_frame_cells") as later:
                self.stage_error(lambda: direct_wasm.build(checker, output), "Wasm fold_offsets",
                                 "Wasm local 127 is outside")
            later.assert_not_called()
            self.assertFalse(output.exists())

    def test_proof_replay_preserves_fresh_and_previously_lowered_programs(self):
        from pathlib import Path

        from crank_lang.backends.c.backend import CBackend
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        from crank_lang.ir.pass_verify import verification
        from tools.checks.conformance import checked

        root = Path(__file__).parent
        for fixture in ("pass/scoped-alias.crk", "pass/dyn-view.crk", "pass/range-loops.crk",
                        "pass/normalized-guards.crk", "fixtures/guarded-subslices.crk"):
            for target, backend in (("native", CBackend), ("direct-wasm", DirectWasmBackend)):
                with self.subTest(fixture=fixture, target=target):
                    path = root / fixture
                    expected = backend(checked(path)).generate()
                    reused = checked(path)
                    with verification(target):
                        self.assertEqual(backend(reused).generate(), expected)
                        self.assertEqual(backend(checked(path)).generate(), expected)

    def test_cli_build_emits_identical_artifacts_with_verification(self):
        from pathlib import Path
        import subprocess
        import sys
        from tempfile import TemporaryDirectory

        root = Path(__file__).resolve().parents[1]
        source = root / "examples/function-values.crk"
        with TemporaryDirectory() as temp:
            for target in (("--emit", "c"), ("--target", "wasm", "--wasm-backend", "direct", "--dwarf")):
                with self.subTest(target=target):
                    output = Path(temp) / "output"
                    command = [sys.executable, root / "crank", "build", source, "-o", output, *target]
                    for flags in ([], ["--verify-ir"]):
                        run = subprocess.run(command + flags, capture_output=True, text=True, timeout=30)
                        self.assertEqual(run.returncode, 0, run.stderr)
                        files = {path.name: path.read_bytes() for path in output.iterdir() if path.is_file()}
                        if flags:
                            self.assertEqual(files, baseline)
                        else:
                            baseline = files


class ExitCleanupVerificationTests(unittest.TestCase):
    SOURCE = """import "base:cleanup"

error Bad { Stop = "stop" }
type Item { value: i32 }
impl cleanup.Cleanup for Item { fn cleanup(self: mut Item) { print(self.value) } }

fn maybe(value: i32) -> Bad!i32 {
    if value < 0 { fail Bad.Stop }
    return value
}

fn consume(item: Item, value: i32) -> i32 { return item.value + value }

fn work(value: i32, early: bool) -> Bad!i32 {
    let outer = Item { value: 1 }
    defer print(10)
    if early {
        let inner = Item { value: 2 }
        defer print(20)
        return inner.value + outer.value
    }
    let result = consume(Item { value: 4 }, try maybe(value))
    print(outer.value)
    return result
}

fn main() {
    print(work(5, true) catch 90)
    print(work(-1, false) catch 91)
    print(work(5, false) catch 92)
}
"""

    def setUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "main.crk"
        self.source.write_text(self.SOURCE)

    def build(self, backend, output):
        from crank_lang.backends.c.backend import build as build_c
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_wasm
        from crank_lang.frontend.modules import compile_path

        _, checker, diagnostics, _ = compile_path(self.source)
        self.assertEqual(diagnostics, [])
        if backend == "direct-wasm":
            build_wasm(checker, output, trap_reports=True, line_table=True)
        else:
            build_c(checker, output, target="native", emit="c")

    def test_typed_error_edge_rejects_duplicate_cleanup(self):
        from unittest.mock import patch
        from crank_lang.backends.shared.backend_cleanup import CleanupScheduler
        from crank_lang.ir.pass_verify import verification

        unwind = CleanupScheduler.unwind

        def duplicate(scheduler, depth, pending_first=False):
            for index, action in enumerate(unwind(scheduler, depth, pending_first)):
                yield action
                if pending_first and index == 0:
                    yield action

        for backend in ("native", "direct-wasm"):
            with self.subTest(backend=backend), verification(backend):
                output = self.root / backend
                with patch.object(CleanupScheduler, "unwind", duplicate):
                    with self.assertRaises(IRInvariantError) as caught:
                        self.build(backend, output)
                error = caught.exception.diagnostic
                self.assertIn(f"exit cleanup [{backend}], function work", error.message)
                self.assertIn("typed-error propagation: unexpected cleanup", error.message)
                self.assertIn("try maybe(value)", self.SOURCE.splitlines()[error.token.line - 1])
                self.assertFalse(output.exists())

    def test_early_return_rejects_missing_cleanup(self):
        from unittest.mock import patch
        from crank_lang.backends.shared.backend_cleanup import CleanupScheduler, Deferred
        from crank_lang.ir.pass_verify import verification

        unwind = CleanupScheduler.unwind

        def omit(scheduler, depth, pending_first=False):
            for action in unwind(scheduler, depth, pending_first):
                if depth == 0 and not pending_first and isinstance(action, Deferred):
                    continue
                yield action

        for backend in ("native", "direct-wasm"):
            with self.subTest(backend=backend), verification(backend):
                output = self.root / backend
                with patch.object(CleanupScheduler, "unwind", omit):
                    with self.assertRaises(IRInvariantError) as caught:
                        self.build(backend, output)
                error = caught.exception.diagnostic
                self.assertIn(f"exit cleanup [{backend}], function work", error.message)
                self.assertIn("return: unexpected cleanup", error.message)
                self.assertIn("return inner.value", self.SOURCE.splitlines()[error.token.line - 1])
                self.assertFalse(output.exists())

    def test_c_return_plan_cannot_skip_cleanup_entirely(self):
        from unittest.mock import patch
        from crank_lang.backends.c import backend
        from crank_lang.backends.shared.backend_sequence import StepKind
        from crank_lang.ir.pass_verify import verification

        plan = backend.plan_return

        def omit(source, target):
            return tuple(step for step in plan(source, target) if step.kind != StepKind.CLEANUP_ALL)

        output = self.root / "skipped"
        with verification("native"), patch.object(backend, "plan_return", omit):
            with self.assertRaisesRegex(IRInvariantError, "return: expected one cleanup"):
                self.build("native", output)
        self.assertFalse(output.exists())

    def test_verified_early_return_and_failure_cleanup_agree_across_engines(self):
        from shutil import which
        from crank_lang.ir.pass_verify import verification
        from tools.checks.fuzz_differential import execute

        if not (which("clang") and which("node")):
            self.skipTest("requires Clang and Node")
        with verification("both"):
            results = execute(self.SOURCE, self.root / "engines")
        # Early return, typed failure with a pending argument, normal success.
        expected = ["20", "2", "10", "1", "3", "4", "10", "1", "91", "4", "1", "1", "10", "9"]
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        for backend, result in results.items():
            with self.subTest(backend=backend):
                self.assertEqual(result["status"], "exit:0")
                self.assertEqual(result["output"].decode().split(), expected)

    def test_valid_cleanup_emits_identical_c_and_wasm(self):
        from crank_lang.ir.pass_verify import verification

        for backend in ("native", "direct-wasm"):
            with self.subTest(backend=backend):
                output = self.root / backend
                self.build(backend, output)
                before = {path.name: path.read_bytes() for path in output.iterdir() if path.is_file()}
                with verification(backend):
                    self.build(backend, output)
                self.assertEqual({path.name: path.read_bytes() for path in output.iterdir() if path.is_file()}, before)


class OwnershipReplayTests(unittest.TestCase):
    SOURCE = """import "base:mem"

error Error { include mem.Error }

fn discard(data: Buffer(u8)) { assert(data.len == 1) }

fn work(take: bool) -> Error!void {
    mut heap = system_allocator()
    let data = try buffer.fill(mut heap, 1, 0 as u8)
    print(data.len)
    if take { discard(move data) }
}

fn borrow_then_read() -> Error!void {
    mut heap = system_allocator()
    let owner = try buffer.fill(mut heap, 1, 0 as u8)
    let bytes = view(owner)
    print(bytes[0])
}

fn main() -> Error!void { try work(true) try borrow_then_read() }
"""

    def setUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from crank_lang.frontend.modules import compile_path

        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "main.crk"
        self.source.write_text(self.SOURCE)
        _, self.checker, diagnostics, _ = compile_path(self.source)
        self.assertEqual(diagnostics, [])

    def check_corruption(self, mutate, reason, *, function="work"):
        from unittest.mock import patch
        from crank_lang.ir.pass_verify import verification
        from crank_lang.semantics import liveness

        analyze = liveness.analyze_liveness

        def corrupt(ir, **options):
            analyze(ir, **options)
            mutate(ir.functions[function].children)

        with patch.object(liveness, "analyze_liveness", corrupt), verification("native"):
            with self.assertRaisesRegex(IRInvariantError, reason) as caught:
                lower(self.checker)
        self.assertEqual(caught.exception.diagnostic.code, "I001")
        self.assertIn(f"function {function}", caught.exception.diagnostic.message)
        return caught.exception.diagnostic.token

    def test_move_on_one_predecessor_invalidates_a_joined_use(self):
        def corrupt(body):
            index = next(i for i, node in enumerate(body) if node.kind == "expr")
            use = body.pop(index)
            branch = next(i for i, node in enumerate(body) if node.kind == "if")
            body.insert(branch + 1, use)

        token = self.check_corruption(corrupt, r"bound ownership replay.*'data' used after a move")
        self.assertEqual(token.line, 10)

    def test_missing_liveness_cannot_authorize_an_early_drop(self):
        def corrupt(body):
            next(node for node in body if node.kind == "bind" and node.value == "data").attrs["live_after"] = []

        token = self.check_corruption(corrupt, r"drop insertion.*automatic cleanup would destroy live binding 'data'")
        self.assertEqual(token.line, 9)

    def test_move_cannot_invalidate_a_deferred_borrow(self):
        def corrupt(body):
            next(node for node in body if node.kind == "expr").kind = "defer"

        token = self.check_corruption(corrupt, r"bound ownership replay.*move invalidates a deferred use of 'data'")
        self.assertEqual(token.line, 11)

    def test_live_view_keeps_its_owner_even_with_forged_liveness(self):
        def corrupt(body):
            next(node for node in body if node.kind == "bind" and node.value == "bytes").attrs["live_after"] = []

        self.check_corruption(corrupt, r"drop insertion.*automatic cleanup would destroy live binding 'owner'",
                              function="borrow_then_read")

    def test_move_replay_on_reused_ir_rejects_an_extra_move(self):
        import copy
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        from crank_lang.ir.pass_verify import verification

        ir = lower(self.checker)
        arm = next(node for node in ir.functions["work"].children if node.kind == "if").attrs["body"]
        arm.insert(1, copy.deepcopy(arm[0]))
        with verification("direct-wasm"):
            with self.assertRaisesRegex(IRInvariantError, r"Direct Wasm input ownership replay.*'data' used after a move"):
                DirectWasmBackend(ir)

    def test_verifier_accepts_nested_error_arguments(self):
        from pathlib import Path
        from crank_lang.frontend.modules import compile_path
        from crank_lang.ir.pass_verify import verification

        path = Path(__file__).resolve().parents[1] / "tests/pass/error-adaptation.crk"
        _, checker, diagnostics, _ = compile_path(path)
        self.assertEqual(diagnostics, [])
        with verification("native"):
            lower(checker)

    def test_release_artifacts_match_with_ownership_replay(self):
        import subprocess
        import sys

        from pathlib import Path
        crank = Path(__file__).resolve().parents[1] / "crank"
        for options in (("--emit", "c"), ("--target", "wasm", "--wasm-backend", "direct")):
            with self.subTest(options=options):
                output = self.root / ("native" if options[0] == "--emit" else "wasm")
                command = [sys.executable, crank, "build", self.source, "-o", output, "--release", *options]
                result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                before = {path.name: path.read_bytes() for path in output.iterdir() if path.is_file()}
                result = subprocess.run(command + ["--verify-ir"], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual({path.name: path.read_bytes() for path in output.iterdir() if path.is_file()}, before)
