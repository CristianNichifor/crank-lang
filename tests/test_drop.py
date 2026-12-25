"""Cleanup (cleanup slices S2 frontend and S3): E330, E332 and E333 are frontend checks."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.frontend.frontend import Fault

ROOT = Path(__file__).resolve().parents[1]
IMPL = "impl cleanup.Cleanup for Handle { fn cleanup(self: mut Handle) { print(self.fd) } }\n"


def fault(path):
    from tools.checks.conformance import checked
    try: checked(path)
    except Fault as error: return error.diagnostic.code
    return None


class DropTests(unittest.TestCase):
    def test_reject_fixtures_use_the_cleanup_code_block(self):
        fixtures = sorted((ROOT / "tests/reject").glob("drop-*.crk"))
        self.assertGreaterEqual(len(fixtures), 3)
        for path in fixtures:
            with self.subTest(fixture=path.name):
                expected = path.read_text().splitlines()[0].removeprefix("// expect: ").strip()
                # E172: drop-capability-guard.crk is refused for its field, before any cleanup rule applies.
                self.assertIn(expected, {"E172", "E330", "E332", "E333"})
                self.assertEqual(fault(path), expected)

    def test_without_the_impl_the_move_fixtures_are_accepted(self):
        for name in ("drop-conditional-move", "drop-partial-move"):
            with self.subTest(fixture=name), tempfile.TemporaryDirectory() as folder:
                source = (ROOT / "tests/reject" / f"{name}.crk").read_text()
                self.assertIn(IMPL, source)
                plain = Path(folder) / "main.crk"
                plain.write_text(source.replace(IMPL, "").replace('import "base:cleanup"\n', ""))
                self.assertIsNone(fault(plain))

    def test_impl_outside_the_type_module_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "handle.crk").write_text("module handle\npub type Handle { fd: i32 }\n")
            main = Path(folder) / "main.crk"
            main.write_text('import "base:cleanup"\n' "import handle.{Handle}\n" + IMPL +
                            "fn main() { let h = Handle { fd: 3 }\n print(h.fd) }\n")
            self.assertEqual(fault(main), "E330")

    def test_a_user_trait_spelled_drop_is_not_the_cleanup_trait(self):
        """Identity is the declaring module (base.cleanup), never the name."""
        with tempfile.TemporaryDirectory() as folder:
            main = Path(folder) / "main.crk"
            main.write_text("trait Cleanup { fn cleanup(self: mut Self) }\ntype Handle { fd: i32 }\n" + IMPL.replace("cleanup.Cleanup", "Cleanup") +
                            "fn take(h: Handle) { print(h.fd) }\n"
                            "fn main() { let h = Handle { fd: 3 }\n if h.fd > 1 { take(move h) }\n mut g = Handle { fd: 4 }\n Cleanup.cleanup(mut g) }\n")
            self.assertIsNone(fault(main))

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_user_trait_spelled_drop_agrees_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        source = ("trait Cleanup { fn cleanup(self: mut Self) }\ntype Handle { fd: i32 }\n" + IMPL.replace("cleanup.Cleanup", "Cleanup") +
                  "fn main() { mut g = Handle { fd: 4 }\n Cleanup.cleanup(mut g)\n print(1) }\n")
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute(source, folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["output"].decode().split(), ["4", "1"])


class UnusedDropWarningTests(unittest.TestCase):
    def test_w330_names_only_the_binding_never_used_after_its_initialiser(self):
        source = ('import "base:cleanup"\n' "type Handle { fd: i32 }\n" + IMPL +
                  "fn main() {\n  let a = Handle { fd: 1 }\n  let b = Handle { fd: 2 }\n  defer print(b.fd)\n"
                  "  let c = Handle { fd: 3 }\n  print(c.fd)\n}\n")
        import subprocess
        with tempfile.TemporaryDirectory() as folder:
            main = Path(folder) / "main.crk"
            main.write_text(source)
            run = subprocess.run([sys.executable, str(ROOT / "crank.py"), "run", str(main)], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stderr.count("W330"), 1, run.stderr)
        self.assertIn("warning[W330]: 'a'", run.stderr)
        self.assertIn("defer", run.stderr)
        self.assertEqual(run.stdout.split(), ["1", "3", "3", "2", "2"])

    def test_w330_of_a_match_does_not_show_the_name_that_the_compiler_gave(self):
        from crank_lang.frontend.frontend import compile_source
        from crank_lang.ir.ir import lower
        checker, faults = compile_source('import "base:cleanup"\ntype Handle { fd: i32 }\n' + IMPL +
                                         'fn make() -> Handle { return Handle { fd: 1 } }\nfn main() { match make() { _ { print(2) } } }\n')[2:]
        self.assertEqual(faults, [])
        lower(checker)
        warnings = [fault for fault in checker.warnings if fault.code == "W330"]
        self.assertEqual([fault.message for fault in warnings], ["This value has a Cleanup impl and is never used, so it is destroyed at once"])


PRELUDE = ('import "base:cleanup"\n' "import \"base:mem\"\nerror Error { include mem.Error, Negative = \"negative\", None = \"none\" }\ntype Handle { fd: i32 }\n" + IMPL +
           "fn take(h: Handle) { print(100 + h.fd) }\n"
           "fn checked(v: i32) -> Error!i32 {\n    if v < 0 { fail Error.Negative }\n    return v\n}\n")

# Each Cleanup body prints its fd, so every value must appear exactly once, at its
# last use, where it is moved to, or at the exit that leaves its scope (after defers).
RUNS_ONCE = {
    "last_use_and_move_into_call": ("fn main() {\n  let a = Handle { fd: 1 }\n  let b = Handle { fd: 2 }\n  take(move b)\n  print(10)\n}\n",
        ["1","102","2","10"]),
    "early_return": ("fn early(c: bool) -> i32 {\n    let h = Handle { fd: 1 }\n    if c { return 5 }\n    print(h.fd)\n    return 0\n}\nfn main() { print(early(true)) print(early(false)) }\n",
        ["1","5","1","1","0"]),
    "break_and_continue": ("fn main() {\n    mut i = 0\n    while i < 4 {\n        let h = Handle { fd: 10 + i }\n        i = i + 1\n        if i == 2 { continue }\n        if i == 4 { break }\n        print(h.fd)\n    }\n    print(99)\n}\n",
        ["10","10","11","12","12","13","99"]),
    "try_propagation": ("fn work(v: i32) -> Error!i32 {\n    let h = Handle { fd: 7 }\n    let x = try checked(v)\n    print(h.fd)\n    return x\n}\nfn main() { print(work(3) catch 50) print(work(-1) catch 60) }\n",
        ["7","7","3","7","60"]),
    "defer_after_last_use": ("fn note(v: i32) { print(v) }\nfn main() {\n    let h = Handle { fd: 3 }\n    defer note(40)\n    print(h.fd + 1)\n    let g = Handle { fd: 5 }\n    take(move g)\n    print(h.fd)\n}\n",
        ["4","105","5","3","3","40"]),
    "move_in_then_branch": ("fn main() {\n    let h = Handle { fd: 8 }\n    let c = h.fd > 1\n    if c { take(move h) } else { print(0) take(move h) }\n    print(9)\n}\n",
        ["108","8","9"]),
    "move_in_else_branch": ("fn main() {\n    let h = Handle { fd: 8 }\n    let c = h.fd > 100\n    if c { take(move h) } else { print(0) take(move h) }\n    print(9)\n}\n",
        ["0","108","8","9"]),
    "returned_owner": ("fn make(v: i32) -> Handle {\n    let h = Handle { fd: v }\n    return move h\n}\nfn main() {\n    let a = make(4)\n    print(a.fd + 10)\n}\n",
        ["14","4"]),
    "defer_reads_the_owner": ("fn note(v: i32) { print(v) }\nfn main() {\n    let h = Handle { fd: 3 }\n    defer note(h.fd + 40)\n    print(1)\n}\n",
        ["1","43","3"]),
    "unbound_temporaries": ("fn make(v: i32) -> Handle {\n    let h = Handle { fd: v }\n    return move h\n}\nfn main() {\n    make(3)\n    print(make(5).fd)\n    print(9)\n}\n",
        ["3","5","5","9"]),
    "nested_owner_field": ("type Holder { h: Handle, n: i32 }\nfn main() {\n    let x = Holder { h: Handle { fd: 6 }, n: 1 }\n    print(x.n)\n    let y = Holder { h: Handle { fd: 7 }, n: 2 }\n    let z = move y\n    print(z.n)\n}\n",
        ["1","6","2","7"]),
    # SPEC "Destruction order": a return ends its temporaries after the defers (rule 8), a try that propagates before them (rule 7).
    'return_temporaries_after_defers_try_temporaries_before': ('fn make(v: i32) -> Handle {\n    let h = Handle { fd: v }\n    return move h\n}\nfn note(v: i32) { print(v) }\nfn r1() -> i32 {\n    defer note(100)\n    return make(5).fd\n}\nfn r2(v: i32) -> Error!i32 {\n    defer note(200)\n    let x = try checked(make(v).fd)\n    return x\n}\nfn r3(v: i32) -> Error!i32 {\n    defer note(300)\n    return checked(make(v).fd)\n}\nfn main() { print(r1()) print(r2(6) catch 50) print(r2(-7) catch 60) print(r3(8) catch 70) print(r3(-9) catch 80) }\n',
        ['100', '5', '5', '6', '200', '6', '-7', '200', '60', '300', '8', '8', '300', '-9', '80']),
    'return_temporary_ends_with_its_block': ('fn make(v: i32) -> Handle {\n    let h = Handle { fd: v }\n    return move h\n}\nfn note(v: i32) { print(v) }\nfn r1() -> i32 {\n    defer note(100)\n    return make(5).fd\n}\nfn r2(v: i32) -> Error!i32 {\n    defer note(200)\n    let x = try checked(make(v).fd)\n    return x\n}\nfn r3(v: i32) -> Error!i32 {\n    defer note(300)\n    return checked(make(v).fd)\n}\nfn r4(v: i32) -> Error!i32 {\n    defer note(400)\n    mut i = 0\n    while i < 3 {\n        defer note(410 + i)\n        i = i + 1\n        if i == 2 { return checked(make(v + i).fd) }\n    }\n    return 0\n}\nfn main() { print(r4(1) catch 1) print(r4(-9) catch 2) }\n',
        ['411', '3', '412', '400', '3', '411', '-7', '412', '400', '2']),
    'return_temporary_before_live_owners': ('fn make(v: i32) -> Handle {\n    let h = Handle { fd: v }\n    return move h\n}\nfn note(v: i32) { print(v) }\nfn r1() -> i32 {\n    defer note(100)\n    return make(5).fd\n}\nfn r2(v: i32) -> Error!i32 {\n    defer note(200)\n    let x = try checked(make(v).fd)\n    return x\n}\nfn r3(v: i32) -> Error!i32 {\n    defer note(300)\n    return checked(make(v).fd)\n}\nfn r5(v: i32) -> Error!i32 {\n    let h = Handle { fd: 1 }\n    let g = Handle { fd: 2 }\n    defer note(h.fd + 500)\n    print(g.fd)\n    return checked(make(v).fd)\n}\nfn main() { print(r5(3) catch 1) print(r5(-4) catch 2) }\n',
        ['2', '2', '501', '3', '1', '3', '2', '2', '501', '-4', '1', '2']),
    'destructure_moved_owner': ('type Pair { a: Handle, b: Handle, n: i32 }\nfn main() {\n    let p = Pair { a: Handle { fd: 1 }, b: Handle { fd: 2 }, n: 7 }\n    let Pair { a: x, b: y, n: k } = move p\n    defer print(x.fd + 50)\n    print(k)\n    take(move y)\n    print(9)\n}\n',
        ['7', '102', '2', '9', '51', '1']),
    'destructure_temporary': ('type Pair { a: Handle, b: Handle, n: i32 }\nfn pair(n: i32) -> Pair {\n    let p = Pair { a: Handle { fd: n }, b: Handle { fd: n + 1 }, n: 7 }\n    return move p\n}\nfn main() {\n    let Pair { a: x, b: y, n: k } = pair(1)\n    defer print(x.fd + 50)\n    print(k)\n    take(move y)\n    print(9)\n}\n',
        ['7', '102', '2', '9', '51', '1']),
    'temporaries_into_record_fields': ('type Holder { h: Handle, n: i32 }\nfn make(v: i32) -> Handle {\n    let h = Handle { fd: v }\n    return move h\n}\nfn main() {\n    let x = Holder { h: make(6), n: 1 }\n    print(x.n)\n    let y = Holder { h: make(7), n: make(2).fd }\n    print(y.n)\n}\n',
        ['1', '6', '2', '2', '7']),
    'temporary_record_with_moved_fields_into_call': ('type Holder { h: Handle, n: i32 }\ntype Outer { inner: Holder, g: Handle }\nfn make(v: i32) -> Handle {\n    let h = Handle { fd: v }\n    return move h\n}\nfn show(x: Holder) { print(x.n) }\nfn made(v: i32) -> Error!Handle {\n    if v < 0 { fail Error.Negative }\n    return make(v)\n}\nfn build(v: i32) -> Error!i32 {\n    let o = Outer { inner: Holder { h: try made(v), n: v }, g: make(9) }\n    print(o.inner.n)\n    return 0\n}\nfn main() {\n    show(Holder { h: make(8), n: 5 })\n    print(build(3) catch 1)\n    print(build(-4) catch 2)\n}\n',
        ['5', '8', '3', '9', '3', '0', '2']),
}

FALLIBLE = ('error Bad { Low }\ntype Holder { h: Handle, n: i32 }\ntype Owner { data: Buffer(i32), id: i32 }\n'
            'impl cleanup.Cleanup for Owner { fn cleanup(self: mut Owner) { print(self.id) } }\ntype Box { o: Owner, n: i32 }\n'
            'fn made(v: i32) -> Error!Handle {\n    let h = Handle { fd: v }\n    if v < 0 { fail Error.Negative }\n    return move h\n}\n'
            'fn typed(v: i32) -> Bad!Handle {\n    let h = Handle { fd: v }\n    if v < 0 { fail Bad.Low }\n    return move h\n}\n'
            'fn owner(v: i32) -> Error!Owner {\n    mut heap = system_allocator()\n    let o = Owner { data: try buffer(i32, mut heap, 1), id: v }\n    return move o\n}\n'
            'fn pass(h: Handle) -> Error!Handle { return move h }\n')

# Moves out of a fallible function and out of a replaced place: a backend that
# only zeroes the moved-from storage prints an extra 0 here.
RUNS_ONCE_FALLIBLE = {
    'return_move': ('fn run() -> Error!void {\n    let o = try owner(7)\n    print(o.id + 10)\n    return\n}\nfn main() { run() catch print(99) }\n',
        ['17', '7']),
    'return_move_or_fail': ('fn run(v: i32) -> Error!i32 {\n    let h = try made(v)\n    return h.fd + 10\n}\nfn main() { print(run(3) catch 50) print(run(-4) catch 60) }\n',
        ['3', '13', '-4', '60']),
    'typed_error': ('fn run(v: i32) -> Bad!i32 {\n    let h = try typed(v)\n    print(h.fd + 10)\n    return 0\n}\nfn main() { print(run(3) catch 50) print(run(-4) catch 60) }\n',
        ['13', '3', '0', '-4', '60']),
    'typed_try_into_call': ('fn run(v: i32) -> Bad!i32 {\n    take(try typed(v))\n    return 0\n}\nfn main() { print(run(3) catch 50) print(run(-4) catch 60) }\n',
        ['103', '3', '0', '-4', '60']),
    'catch_and_stored_result': ('fn run() -> Error!void {\n    let a = made(1) catch Handle { fd: 2 }\n    print(a.fd + 10)\n    let r = made(3)\n    print(20)\n    let b = try move r\n    print(b.fd + 30)\n    return\n}\nfn main() { run() catch print(99) }\n',
        ['11', '1', '20', '33', '3']),
    'both_branches': ('fn pick(c: bool) -> Error!Handle {\n    let a = Handle { fd: 1 }\n    let b = Handle { fd: 2 }\n    if c { take(move b) return move a } else { take(move a) return move b }\n}\nfn run() -> Error!void {\n    let x = try pick(true)\n    print(x.fd + 10)\n    let y = try pick(false)\n    print(y.fd + 10)\n    return\n}\nfn main() { run() catch print(99) }\n',
        ['102', '2', '11', '1', '101', '1', '12', '2']),
    'return_from_loop': ('fn pick(v: i32) -> Error!Handle {\n    mut i = 0\n    while i < 3 {\n        i = i + 1\n        let k = Handle { fd: 20 + i }\n        if i > v {\n            let h = Handle { fd: 10 + i }\n            return move h\n        }\n        print(k.fd + 100)\n    }\n    fail Error.None\n}\nfn run(v: i32) -> Error!i32 {\n    let h = try pick(v)\n    return h.fd\n}\nfn main() { print(run(1) catch 50) print(run(5) catch 60) }\n',
        ['121', '21', '22', '12', '12', '121', '21', '122', '22', '123', '23', '60']),
    'record_holding_a_drop_field': ('fn hold(v: i32) -> Error!Holder {\n    let h = try made(v)\n    let x = Holder { h: move h, n: v + 10 }\n    return move x\n}\nfn run() -> Error!void {\n    let x = try hold(3)\n    print(x.n)\n    return\n}\nfn main() { run() catch print(99) }\n',
        ['13', '3']),
    'enum_payload': ('enum Maybe { None, Some(Handle) }\nfn some(v: i32) -> Error!Maybe {\n    let m = Maybe.Some(try made(v))\n    return move m\n}\nfn get(v: i32) -> Error!Handle {\n    match try some(v) {\n        Maybe.Some(h) { return move h }\n        Maybe.None { fail Error.None }\n    }\n}\nfn run() -> Error!void {\n    let h = try get(4)\n    print(h.fd + 10)\n    return\n}\nfn main() { run() catch print(99) }\n',
        ['14', '4']),
    'error_after_a_move': ('fn step(v: i32) -> Error!Handle {\n    let a = Handle { fd: 1 }\n    take(move a)\n    let b = Handle { fd: 2 }\n    let n = try checked(v)\n    print(n)\n    return move b\n}\nfn run(v: i32) -> Error!i32 {\n    let h = try step(v)\n    return h.fd + 10\n}\nfn main() { print(run(3) catch 50) print(run(-3) catch 60) }\n',
        ['101', '1', '3', '2', '12', '101', '1', '2', '60']),
    'owned_parameter': ('fn run() -> Error!void {\n    let a = try made(1)\n    let b = try pass(try pass(move a))\n    print(b.fd + 10)\n    return\n}\nfn main() { run() catch print(99) }\n',
        ['11', '1']),
    'moved_into_containers': ('fn fill() -> Error!Buffer(Owner) {\n    mut heap = system_allocator()\n    mut xs = try buffer.reserve(Owner, mut heap, 2)\n    let a = try owner(1)\n    try buffer.push(mut xs, move a)\n    try buffer.push(mut xs, try owner(2))\n    return move xs\n}\nfn pair() -> Error![2]Handle {\n    let a = try made(3)\n    let xs = [2]Handle {move a, try made(4)}\n    return move xs\n}\nfn run() -> Error!void {\n    let xs = try fill()\n    print(xs.len)\n    let ys = try pair()\n    print(ys.len)\n    return\n}\nfn main() { run() catch print(99) }\n',
        ['2', '1', '2', '2', '3', '4']),
    'replaced_field': ('fn run() -> Error!void {\n    mut b = Box { o: try owner(1), n: 10 }\n    b.o = try owner(2)\n    let c = try owner(3)\n    b.o = move c\n    print(b.n)\n    return\n}\nfn main() { run() catch print(99) }\n',
        ['1', '2', '10', '3']),
}


@unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
class DropRunsOnceTests(unittest.TestCase):
    def test_every_exit_kind_runs_drop_once_on_four_backends(self):
        self.check(PRELUDE, RUNS_ONCE)

    def test_a_move_out_of_a_fallible_function_runs_no_extra_drop(self):
        self.check(PRELUDE + FALLIBLE, RUNS_ONCE_FALLIBLE)

    def check(self, prelude, cases):
        from tools.checks import fuzz_differential as fuzz
        for name, (body, expected) in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as folder:
                results = fuzz.execute(prelude + body, folder)
                self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
                self.assertFalse(fuzz.divergence(results), results)
                self.assertEqual(results["interpreter"]["output"].decode().split(), expected)


if __name__ == "__main__":
    unittest.main()
