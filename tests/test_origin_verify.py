"""Corrupt lowered lifetime metadata without changing the source-level oracle."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.origin_verify import DescriptorDefinitions
from crank_lang.ir.indirect_verify import _receiver_roots
from crank_lang.ir.pass_verify import nodes, structural, verification
from crank_lang.semantics import origins


SOURCE = """import "core:host"
import "base:mem"

fn count(data: []u8) -> usize { return data.len }

type Writer { data: mut []u8 }

fn redirect(first: mut []u8, second: mut []u8) -> Writer {
    first = second
    return Writer { data: first }
}

fn choose(first: mut []u8, second: mut []u8, other: bool) -> Writer {
    if other { first = second }
    return Writer { data: first }
}

fn replaced(first: mut []u8, second: mut []u8, third: mut []u8, other: bool) -> Writer {
    if other {
        first = third
        return Writer { data: second }
    } else {
        first = second
    }
    return Writer { data: first }
}

fn rotate(first: mut []u8, second: mut []u8, third: mut []u8, turns: usize) -> Writer {
    for i in 0..turns {
        first = second
        second = third
        continue
    }
    return Writer { data: first }
}

fn escape(first: mut []u8, second: mut []u8, third: mut []u8, turns: usize) -> Writer {
    outer: for i in 0..turns {
        for j in 0..turns {
            first = second
            break outer
        }
        first = third
    }
    return Writer { data: first }
}

fn redirects(first: mut []u8, second: mut []u8, third: mut []u8, turns: usize, flag: bool) {
    let original = first[0..]
    print(original[0])
    if flag { first = second }
    let branch = first[0..]
    print(branch[0])
    for i in 0..turns {
        first = second
        second = third
        continue
    }
    let joined = first[0..]
    print(joined[0])
    first = third
    let final = first[0..]
    print(final[0])
    mut again = true
    while count(first) > 0 and again {
        again = false
        first = second
    }
}

fn local_redirect(data: mut []u8, flag: bool) -> mem.Error!void {
    mut heap = system_allocator()
    mut owner = try buffer.fill(mut heap, 5, 7 as u8)
    if flag { data = view(owner) }
    let derived = data[0..]
    print(derived[0])
}

fn use_writer() {
    mut first = [1]u8 { 0 }
    mut second = [1]u8 { 0 }
    mut writer = redirect(mut first, mut second)
    writer.data[0] = 9
    assert_equal(first[0], 0)
    assert_equal(second[0], 9)
}

type Segment { bytes: []u8, count: usize }
enum Token { Contents(Segment), Empty }
type Packet { token: Token }

fn pack(data: []u8, extra: []u8) -> Packet {
    let segment = Segment { bytes: data[0..], count: extra.len }
    return Packet { token: Token.Contents(segment) }
}

fn wrap(extra: []u8, data: []u8) -> mem.Error!Packet {
    return pack(data, extra)
}

fn aggregate_cleanup() -> mem.Error!void {
    mut heap = system_allocator()
    let owner = try buffer.fill(mut heap, 4, 17 as u8)
    let decoy = try buffer.fill(mut heap, 4, 29 as u8)
    let packet = try wrap(view(decoy), view(owner))
    match packet.token {
        Token.Contents(s) { assert_equal(s.bytes[0], 17) }
        Token.Empty { assert(false) }
    }
}

fn returned_cleanup() -> mem.Error!void {
    mut heap = system_allocator()
    let owner = try buffer.fill(mut heap, 4, 17 as u8)
    let decoy = try buffer.fill(mut heap, 4, 29 as u8)
    let bytes = relay(view(decoy), view(owner), 2)
    print(bytes[0])
}

fn relay(a: []u8, b: []u8, depth: i32) -> []u8 {
    let answer = pick(b, a, depth)
    return answer
}

fn pick(a: []u8, b: []u8, depth: i32) -> []u8 {
    if depth > 0 { return relay(b, a, depth - 1) }
    return a[0..]
}

type Entry { bytes: Buffer(u8) }
type Holder { item: Entry }

fn reborrow() -> mem.Error!void {
    mut heap = system_allocator()
    mut owner = Holder { item: Entry { bytes: try buffer.fill(mut heap, 4, 17 as u8) } }
    if true {
        let outer = mut owner
        let middle = mut outer.item
        let inner = mut middle.bytes
        let shared = ref inner
        let bytes = view(shared)
        print(bytes[0])
    }
    owner.item.bytes[0] = 8
}

fn view_cleanup() -> mem.Error!void {
    mut heap = system_allocator()
    let owner = try buffer.fill(mut heap, 4, 17 as u8)
    let decoy = try buffer.fill(mut heap, 4, 29 as u8)
    let bytes = view(owner)
    print(bytes[0])
    print(decoy[0])
}

fn task_cleanup(executor: task.Executor) -> Error!void {
    mut heap = system_allocator()
    let owner = try buffer.fill(mut heap, 4, 17 as u8)
    let bytes = view(owner)
    try task_scope group = task.scope(executor, task.Policy.join_all) {
        let handle = try spawn group, count(bytes)
        let result = try task.join(move handle)
        assert_equal(result, 4)
    }
}

error Error { include mem.Error, include task.Error }

fn main(system: host.Host) -> Error!void {
    use_writer()
    try aggregate_cleanup()
    try returned_cleanup()
    try reborrow()
    try view_cleanup()
    try task_cleanup(task.parallel(system))
}
"""


def let(function, name):
    return next(node for node in nodes(function.children) if node.kind == "bind" and node.value == name)


class OriginReplayTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "main.crk"
        source.write_text(SOURCE, encoding="utf-8")
        _, self.checker, diagnostics, _ = compile_path(source)
        self.assertEqual(diagnostics, [])

    def check_forgery(self, mutate, reason):
        analyze = origins.analyze_origins

        def corrupt(ir, **options):
            analyze(ir, **options)
            mutate(ir)

        with patch.object(origins, "analyze_origins", corrupt), verification("native"):
            with self.assertRaisesRegex(IRInvariantError, reason):
                lower(self.checker)

    def test_correct_origins_survive_cleanup_and_join(self):
        with verification("native"):
            ir = lower(self.checker)
        self.assertEqual(ir.functions["relay"].attrs["return_origins"], [1])
        self.assertEqual(ir.functions["pick"].attrs["return_origins"], [0])

    def test_redirected_writer_uses_the_replacement_parameter(self):
        with verification("native"):
            ir = lower(self.checker)
        self.assertEqual(ir.functions["redirect"].attrs["return_origins"], [1])

        def corrupt(ir):
            ir.functions["redirect"].attrs["return_origins"] = [0]

        self.check_forgery(corrupt, "function redirect: view result omits a backing parameter")

    def test_joined_redirects_cannot_lose_a_possible_backing(self):
        for name, expected in (("choose", [0, 1]), ("replaced", [1]), ("rotate", [0, 1, 2]), ("escape", [0, 1, 2])):
            with self.subTest(name=name), verification("native"):
                ir = lower(self.checker)
                self.assertEqual(ir.functions[name].attrs["return_origins"], expected)
                for missing in expected:
                    def corrupt(ir):
                        ir.functions[name].attrs["return_origins"] = [index for index in expected if index != missing]

                    self.check_forgery(corrupt, f"function {name}: view result omits a backing parameter")

    def test_loop_parameter_must_retain_later_iteration_origins(self):
        def corrupt(ir):
            first, _, third, _ = ir.functions["rotate"].attrs["params"]
            ir.binding_info[first.attrs["binding"]]["origins"].remove(third.attrs["binding"])

        self.check_forgery(corrupt, "redirect of 'first' omits backing storage 'third'")

    def test_nonreturning_redirects_snapshot_each_use(self):
        with verification("native"):
            ir = lower(self.checker)
        fn = ir.functions["redirects"]
        states = DescriptorDefinitions(fn)
        a, b, c, *_ = [p.attrs["binding"] for p in fn.attrs["params"]]
        condition = next(n for n in nodes(fn.children) if n.kind == "call" and n.children[0].value == "count")
        self.assertEqual(_receiver_roots(ir, condition.children[1], {}, states), {b, c})
        for name, roots in (("original", {a}), ("branch", {a, b}), ("joined", {a, b, c}), ("final", {c})):
            with self.subTest(name=name):
                node = let(fn, name)
                self.assertEqual(_receiver_roots(ir, node.children[0], {}, states), roots)
                self.assertEqual(ir.binding_info[node.attrs["binding"]]["origins"], roots)

                def corrupt(ir):
                    target = let(ir.functions["redirects"], name)
                    ir.binding_info[target.attrs["binding"]]["origins"].remove(max(roots))

                self.check_forgery(corrupt, f"binding '{name}' origin omits backing storage")

    def test_redirect_must_retain_local_storage(self):
        def corrupt(ir):
            fn = ir.functions["local_redirect"]
            data = fn.attrs["params"][0].attrs["binding"]
            ir.binding_info[data]["origins"].remove(let(fn, "owner").attrs["binding"])

        self.check_forgery(corrupt, "redirect of 'data' omits backing storage 'owner'")

    def test_reused_ir_retains_redirected_storage_across_binding(self):
        for offset in (0, 1):
            with self.subTest(offset=offset):
                ir = lower(self.checker)
                fn = ir.functions["local_redirect"]
                owner = let(fn, "owner").attrs["binding"]
                drop = next(n for n in nodes(fn.children) if n.kind == "drop" and n.attrs["binding"] == owner)
                fn.children.insert(fn.children.index(let(fn, "derived")) + offset, deepcopy(drop))
                with verification("native"), self.assertRaisesRegex(
                        IRInvariantError, "cleanup would destroy live backing storage 'owner'"):
                    structural(ir, "C backend reused IR")

    def test_nested_results_retain_only_the_actual_view(self):
        with verification("native"):
            ir = lower(self.checker)
        self.assertEqual(ir.functions["pack"].attrs["return_origins"], [0])
        self.assertEqual(ir.functions["wrap"].attrs["return_origins"], [1])

    def test_nested_result_rejects_lost_parameter_at_either_call_boundary(self):
        for name, stale in (("pack", [1]), ("wrap", [0])):
            with self.subTest(name=name):
                def corrupt(ir):
                    ir.functions[name].attrs["return_origins"] = stale

                self.check_forgery(corrupt, f"function {name}: view result omits a backing parameter")

    def test_nested_result_rejects_wrong_call_site_origin(self):
        def corrupt(ir):
            fn = ir.functions["aggregate_cleanup"]
            ir.binding_info[let(fn, "packet").attrs["binding"]]["origins"] = {let(fn, "decoy").attrs["binding"]}

        self.check_forgery(corrupt, "binding 'packet' origin omits backing storage 'owner'")

    def test_reused_ir_retains_nested_result_backing_until_last_use(self):
        ir = lower(self.checker)
        fn = ir.functions["aggregate_cleanup"]
        owner = let(fn, "owner").attrs["binding"]
        drop = next(node for node in nodes(fn.children) if node.kind == "drop" and node.attrs["binding"] == owner)
        fn.children.insert(fn.children.index(let(fn, "packet")) + 1, deepcopy(drop))
        with verification("native"):
            with self.assertRaisesRegex(IRInvariantError, "cleanup would destroy live backing storage 'owner'"):
                structural(ir, "C backend reused IR")

    def test_replayed_slice_result_rejects_stale_callee_and_caller(self):
        def corrupt(ir):
            ir.functions["relay"].attrs["return_origins"] = [0]
            fn = ir.functions["returned_cleanup"]
            ir.binding_info[let(fn, "bytes").attrs["binding"]]["origins"] = {let(fn, "decoy").attrs["binding"]}

        self.check_forgery(corrupt, r"origin replay.*function relay: slice result omits a backing parameter")

    def test_replayed_slice_result_rejects_wrong_call_site_origin(self):
        def corrupt(ir):
            fn = ir.functions["returned_cleanup"]
            ir.binding_info[let(fn, "bytes").attrs["binding"]]["origins"] = {let(fn, "decoy").attrs["binding"]}

        self.check_forgery(corrupt, r"origin replay.*binding 'bytes' origin omits backing storage 'owner'")

    def test_reused_ir_retains_the_actual_returned_slice_owner(self):
        ir = lower(self.checker)
        fn = ir.functions["returned_cleanup"]
        owner = let(fn, "owner").attrs["binding"]
        drop = next(node for node in nodes(fn.children) if node.kind == "drop" and node.attrs["binding"] == owner)
        fn.children.insert(fn.children.index(let(fn, "bytes")) + 1, deepcopy(drop))
        with verification("direct-wasm"):
            with self.assertRaisesRegex(IRInvariantError, r"cleanup would destroy live backing storage 'owner'"):
                structural(ir, "Direct Wasm reused IR")

    def test_reborrow_keeps_both_the_parent_and_ultimate_owner(self):
        for name, missing in (("inner", "middle"), ("inner", "owner"), ("middle", "owner"),
                              ("shared", "owner"), ("bytes", "owner")):
            with self.subTest(name=name, missing=missing):
                def corrupt(ir):
                    fn = ir.functions["reborrow"]
                    binding = let(fn, name).attrs["binding"]
                    ir.binding_info[binding]["origins"].remove(let(fn, missing).attrs["binding"])

                self.check_forgery(corrupt, f"binding '{name}' origin omits backing storage '{missing}'")

    def test_reused_ir_retains_reborrowed_storage_through_the_last_view_use(self):
        with verification("native"):
            ir = lower(self.checker)
        fn = ir.functions["reborrow"]
        owner = let(fn, "owner").attrs["binding"]
        drop = next(node for node in nodes(fn.children) if node.kind == "drop" and node.attrs["binding"] == owner)
        body = next(node for node in fn.children if node.kind == "if").attrs["body"]
        body.insert(body.index(let(fn, "bytes")) + 1, deepcopy(drop))
        with verification("direct-wasm"):
            with self.assertRaisesRegex(IRInvariantError, "cleanup would destroy live backing storage 'owner'"):
                structural(ir, "Direct Wasm reused IR")

    def test_wrong_live_view_origin_cannot_license_cleanup(self):
        def corrupt(ir):
            fn = ir.functions["view_cleanup"]
            view = let(fn, "bytes").attrs["binding"]
            wrong = let(fn, "decoy").attrs["binding"]
            ir.binding_info[view]["origins"] = {wrong}

        self.check_forgery(corrupt, r"origin replay.*binding 'bytes' origin omits backing storage 'owner'")

    def test_matching_but_stale_task_and_handle_metadata_are_rejected(self):
        def corrupt(ir):
            fn = ir.functions["task_cleanup"]
            handle = let(fn, "handle")
            stale = let(fn, "bytes").attrs["binding"]
            handle.children[0].attrs["task_holds"] = [stale]
            ir.binding_info[handle.attrs["binding"]]["origins"] = {stale}

        self.check_forgery(corrupt, r"origin replay.*task 'handle' loan omits backing storage 'owner'")

    def test_only_the_actual_join_releases_the_loan(self):
        ir = lower(self.checker)
        fn = ir.functions["task_cleanup"]
        owner = let(fn, "owner").attrs["binding"]
        drop = next(node for node in nodes(fn.children) if node.kind == "drop" and node.attrs["binding"] == owner)
        scope = next(node for node in fn.children if node.kind == "if" and node.attrs.get("task_join_all"))
        body = scope.attrs["body"]
        spawn = body.index(let(fn, "handle"))
        body.insert(spawn + 1, deepcopy(drop))
        with verification("direct-wasm"):
            with self.assertRaisesRegex(IRInvariantError, r"cleanup would invalidate outstanding loan of 'owner'"):
                structural(ir, "Direct Wasm reused IR")

    def test_a_join_after_a_forged_exit_cannot_release_an_outstanding_loan(self):
        ir = lower(self.checker)
        fn = ir.functions["task_cleanup"]
        scope = next(node for node in fn.children if node.kind == "if" and node.attrs.get("task_join_all"))
        body = scope.attrs["body"]
        spawn = let(fn, "handle")
        body.insert(body.index(spawn) + 1, Node("return", spawn.token))
        with verification("direct-wasm"):
            with self.assertRaisesRegex(IRInvariantError, r"scope exits before concrete join of 'handle'"):
                structural(ir, "Direct Wasm reused IR")

    def test_reused_ir_rejects_cleanup_that_strands_a_live_view(self):
        ir = lower(self.checker)
        fn = ir.functions["view_cleanup"]
        owner = let(fn, "owner").attrs["binding"]
        drop = next(node for node in fn.children if node.kind == "drop" and node.attrs["binding"] == owner)
        fn.children.insert(fn.children.index(let(fn, "bytes")) + 1, deepcopy(drop))
        with verification("native"):
            with self.assertRaisesRegex(IRInvariantError, r"cleanup would destroy live backing storage 'owner'"):
                structural(ir, "C backend reused IR")
