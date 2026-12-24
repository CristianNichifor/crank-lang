"""Every value with a Cleanup impl is dropped exactly once, in one order, on four backends.

Each container of a Cleanup value (record, enum, fixed array, Buffer and nestings,
with and without owning fields) runs through every event that ends, moves or
replaces it. A program prints "+ id" where it makes a value and its Cleanup body
prints "- id", so an id printed unequally often was leaked or dropped twice.
"""
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PRELUDE = '''import "base:cleanup"
import "base:mem"

error Error { include mem.Error, include mem.PopError, Bad = "bad", F = "f" }

type H { id: i32 }
impl cleanup.Cleanup for H { fn cleanup(self: mut H) { print("-", self.id) } }
type O { id: i32, data: Buffer(i32) }
impl cleanup.Cleanup for O { fn cleanup(self: mut O) { print("-", self.id) } }
enum V { Zero, Full(i32) }
impl cleanup.Cleanup for V { fn cleanup(self: mut V) { match borrow self { V.Zero { print("- 0") } V.Full(n) { print("-", n) } } } }
type L { id: i32, inner: H, more: O }
impl cleanup.Cleanup for L { fn cleanup(self: mut L) { print("-", self.id) } }
type RH { h: H, n: i32 }
type RO { n: i32, h: O, g: H }
enum EH { None, Some(H) }
enum EO { Some(O), None }
type REH { a: EH, b: H, n: i32 }
enum ERH { None, Some(RH) }
type RA { xs: [2]H, n: i32 }
type RB { xs: Buffer(H), n: i32 }
fn reserve(comptime K: Type, n: usize) -> Error!Buffer(K) { mut heap = system_allocator() return try buffer.reserve(K, mut heap, n) }
fn bad(v: i32) -> Error!i32 { if v > 0 { fail Error.Bad } return v }
fn mk_h(v: i32) -> Error!H { print("+", v) return H { id: v } }
fn mk_o(v: i32) -> Error!O { mut heap = system_allocator() let d = try buffer(i32, mut heap, 1) print("+", v) return O { id: v, data: move d } }
fn mk_v(v: i32) -> Error!V { print("+", v) return V.Full(v) }
fn mk_l(v: i32) -> Error!L { print("+", v) return L { id: v, inner: try mk_h(v + 1), more: try mk_o(v + 2) } }
fn mk_rh(v: i32) -> Error!RH { return RH { h: try mk_h(v), n: v } }
fn mk_ro(v: i32) -> Error!RO { return RO { n: v, h: try mk_o(v), g: try mk_h(v + 1) } }
fn mk_eh(v: i32) -> Error!EH { return EH.Some(try mk_h(v)) }
fn mk_eo(v: i32) -> Error!EO { return EO.Some(try mk_o(v)) }
fn mk_reh(v: i32) -> Error!REH { return REH { a: try mk_eh(v), b: try mk_h(v + 1), n: v } }
fn mk_erh(v: i32) -> Error!ERH { return ERH.Some(try mk_rh(v)) }
fn mk_ah(v: i32) -> Error![2]H { return [2]H {try mk_h(v), try mk_h(v + 1)} }
fn mk_ao(v: i32) -> Error![2]O { let a = try mk_o(v) return [2]O {move a, try mk_o(v + 1)} }
fn mk_ra(v: i32) -> Error!RA { return RA { xs: try mk_ah(v), n: v } }
fn mk_bh(v: i32) -> Error!Buffer(H) {
    mut b = try reserve(H, 3)
    try buffer.push(mut b, try mk_h(v))
    let second = try mk_h(v + 1)
    try buffer.push(mut b, move second)
    return move b
}
fn mk_bo(v: i32) -> Error!Buffer(O) { mut b = try reserve(O, 2) try buffer.push(mut b, try mk_o(v)) try buffer.push(mut b, try mk_o(v + 1)) return move b }
fn mk_beh(v: i32) -> Error!Buffer(EH) { mut b = try reserve(EH, 2) try buffer.push(mut b, try mk_eh(v)) try buffer.push(mut b, EH.None) return move b }
fn mk_bro(v: i32) -> Error!Buffer(RO) { mut b = try reserve(RO, 2) try buffer.push(mut b, try mk_ro(v)) try buffer.push(mut b, try mk_ro(v + 2)) return move b }
fn mk_bbh(v: i32) -> Error!Buffer(Buffer(H)) { mut b = try reserve(Buffer(H), 2) try buffer.push(mut b, try mk_bh(v)) try buffer.push(mut b, try mk_bh(v + 2)) return move b }
fn mk_rb(v: i32) -> Error!RB { return RB { xs: try mk_bh(v), n: v } }
'''
CONTAINERS = {
    "h": "H", "o": "O", "v": "V", "l": "L", "rh": "RH", "ro": "RO", "eh": "EH", "eo": "EO", "reh": "REH", "erh": "ERH",
    "ah": "[2]H", "ao": "[2]O", "ra": "RA", "bh": "Buffer(H)", "bo": "Buffer(O)", "beh": "Buffer(EH)",
    "bro": "Buffer(RO)", "bbh": "Buffer(Buffer(H))", "rb": "RB",
}
PER = '''type B_X { v: T, n: i32 }
enum E_X { None, Some(T) }
enum F_X { None, One(T), Two(T), Count(i32), Both { a: T, b: T } }
fn four_X(k: i32) -> Error!F_X {
    if k == 1 { return F_X.One(try mk_X(1)) }
    if k == 2 { return F_X.Two(try mk_X(11)) }
    if k == 3 { return F_X.Count(3) }
    return F_X.Both { a: try mk_X(21), b: try mk_X(31) }
}
fn touch_X(x: ref T) { print("touch") }
fn take_X(x: T) { print("take") touch_X(x) print("taken") }
fn two_X(x: T, y: T) { print("two") touch_X(x) touch_X(y) }
fn with_X(x: T, n: i32) { print(n) touch_X(x) }
fn no_X(v: i32) -> Error!T { let x = try mk_X(v) let n = try bad(v) touch_X(x) print(n) return move x }
'''
EVENTS = {
    'last_use': 'let x = try mk_X(1) print("b") touch_X(x) print("end") return',
    'scope_end': 'let x = try mk_X(1) defer touch_X(x) let y = try mk_X(11) defer touch_X(y) print("end") return',
    'fall_block': 'if c { let x = try mk_X(1) defer touch_X(x) print("in") } print("end") return',
    'ignored': 'try mk_X(1) print("end") return',
    'replace': 'mut b = B_X { v: try mk_X(1), n: 5 } b.v = try mk_X(11) print("mid") touch_X(b.v) print(b.n) print("end") return',
    'replace_move': 'mut b = B_X { v: try mk_X(1), n: 5 } let y = try mk_X(11) b.v = move y print("mid") defer touch_X(b.v) print("end") return',
    'replace_fail': 'mut b = B_X { v: try mk_X(1), n: 5 } defer touch_X(b.v) b.v = try no_X(11) print("never") return',
    'replace_loop': 'mut b = B_X { v: try mk_X(1), n: 5 } defer touch_X(b.v) mut i = 0 while i < 3 { i += 1 b.v = try mk_X(i * 10 + 1) if i == 2 { continue } print(i) } return',
    'error_exit': 'let x = try mk_X(1) let n = try bad(1) touch_X(x) print(n) return',
    'error_exit_defer': 'let x = try mk_X(1) defer touch_X(x) let y = try mk_X(11) defer touch_X(y) let n = try bad(1) print(n) return',
    'early_return': 'let x = try mk_X(1) if c { return } touch_X(x) return',
    'fail_return': 'let x = try mk_X(1) if c { fail Error.F } touch_X(x) return',
    'break': 'mut i = 0 while i < 3 { i += 1 let x = try mk_X(i * 10 + 1) if i == 2 { break } touch_X(x) } print("end") return',
    'continue': 'mut i = 0 while i < 3 { i += 1 let x = try mk_X(i * 10 + 1) defer touch_X(x) if i == 2 { continue } print(i) } print("end") return',
    'loop_return': 'let y = try mk_X(1) defer touch_X(y) mut i = 0 while i < 3 { i += 1 let x = try mk_X(i * 10 + 1) if i == 2 { return } touch_X(x) } return',
    'move_call': 'let x = try mk_X(1) take_X(move x) print("end") return',
    'move_bind': 'let x = try mk_X(1) let z = try mk_X(11) let y = move x defer touch_X(y) defer touch_X(z) print("end") return',
    'move_branches': 'let x = try mk_X(1) if c { take_X(move x) } else { let y = move x touch_X(y) } print("end") return',
    'temp_call': 'take_X(try mk_X(1)) print("end") return',
    'temp_two': 'two_X(try mk_X(1), try mk_X(11)) print("end") return',
    'pending_arg': 'two_X(try mk_X(1), try no_X(11)) print("never") return',
    'pending_move': 'let x = try mk_X(1) let z = try mk_X(21) defer touch_X(z) with_X(move x, try bad(1)) print("never") return',
    'pending_after_error': 'with_X(try mk_X(1), try bad(1)) print("never") return',
    'record_fail': 'let b = B_X { v: try mk_X(1), n: try bad(1) } touch_X(b.v) return',
    'record_move_fail': 'let x = try mk_X(1) let z = try mk_X(21) defer touch_X(z) let b = B_X { v: move x, n: try bad(1) } touch_X(b.v) return',
    'array_fail': 'let b = [2]T {try mk_X(1), try no_X(11)} print(b.len) return',
    'array_end': 'let b = [2]T {try mk_X(1), try mk_X(11)} defer touch_X(b[0]) print(b.len) return',
    'enum_end': 'let e = E_X.Some(try mk_X(1)) print("mid") match borrow e { E_X.Some(p) { touch_X(p) } E_X.None { print("none") } } print("end") return',
    'enum_take': 'let e = E_X.Some(try mk_X(1)) print("mid") match move e { E_X.Some(p) { print("got") touch_X(p) print("arm") } E_X.None { print("none") } } print("end") return',
    'enum_take_ignored': 'let e = E_X.Some(try mk_X(1)) match move e { E_X.Some(_) { print("arm") } E_X.None { print("none") } } print("end") return',
    'enum_temp_ignored': 'match E_X.Some(try mk_X(1)) { E_X.None { print("none") } _ { print("arm") } } print("end") return',
    'enum_left': 'for k in 1..5 { match try four_X(k as i32) { F_X.One(p) { print("one") touch_X(p) } _ { defer print("deferred") print("rest") } } print("mid") } return',
    'enum_left_named': 'for k in 1..5 { match try four_X(k as i32) { F_X.One(_) { print("one") } F_X.Two(_) {} F_X.Count(n) { print(n) } F_X.Both { a, b: _ } { print("both") touch_X(a) } F_X.None {} } print("mid") } return',
    'enum_left_exit': 'for k in 1..5 { match try four_X(k as i32) { F_X.One(p) { if c { continue } touch_X(p) } F_X.Count(_) { if c { break } } _ { if c { continue } print(try bad(k as i32)) } } print("mid") } return',
    'enum_take_return': 'let e = E_X.Some(try mk_X(1)) let y = try mk_X(11) match move e { E_X.Some(p) { if c { return } touch_X(p) } E_X.None { print("none") } } touch_X(y) return',
    'enum_temp': 'match E_X.Some(try mk_X(1)) { E_X.Some(p) { touch_X(p) print("arm") } E_X.None { print("none") } } print("end") return',
    'enum_take_fail': 'match E_X.Some(try mk_X(1)) { E_X.Some(p) { let n = try bad(1) touch_X(p) print(n) } E_X.None { print("none") } } print("end") return',
    'enum_take_move': 'match E_X.Some(try mk_X(1)) { E_X.Some(p) { take_X(move p) } E_X.None { print("none") } } print("end") return',
    'field_temp': 'print((try box_X(1)).n) print("end") return',
    'field_temp_let': 'let n = (try box_X(1)).n + 1 print(n) print("end") return',
    'field_temp_if': 'if (try box_X(1)).n > 0 { print("yes") return } print("end") return',
    'field_temp_while': 'mut i = 1 while (try box_X(i)).n < 3 { print("body") i += 1 } print("end") return',
    'field_temp_break': 'mut i = 0 while i < 2 { i += 1 defer print("defer") if (try box_X(i)).n == 2 { break } print("body") } print("end") return',
    'field_temp_fail': 'let n = (try box_X(1)).n + try bad(1) print(n) return',
    'catch': 'let x = no_X(1) catch try mk_X(11) print("mid") touch_X(x) print("end") return',
    'catch_ok': 'let x = mk_X(1) catch try mk_X(11) print("mid") touch_X(x) print("end") return',
    'and_temp': 'if c and (try box_X(1)).n > 0 { print("yes") } print("end") return',
    'or_temp': 'let q = c or (try box_X(1)).n > 0 print(q) return',
    'and_temp_loop': 'mut i = 0 while i < 2 and (try box_X(i + 1)).n > 0 { i += 1 print(i) } print("end") return',
    'catch_temp': 'let q = (bad(1) catch (box_X(1) catch try box_X(11)).n) print(q) return',
    'catch_fail': 'let x = no_X(1) catch try no_X(11) touch_X(x) return',
    'defer_temp': 'defer print(size_X(1)) print("end") if c { return } print("more") return',
    'return_temp': 'if c { return eat_X(try mk_X(1), (try box_X(11)).n) } print("end") return',
    'nested_exit': 'let a = try mk_X(1) defer touch_X(a) if c { let b = try mk_X(11) defer touch_X(b) let n = try bad(1) print(n) } print("end") return',
    'stored_result': 'let r = mk_X(1) print("mid") let x = try move r touch_X(x) print("end") return',
    'unused_result': 'let r = mk_X(1) print("mid") let n = try bad(1) let x = try move r touch_X(x) print(n) return',
    'destructure': 'let b = B_X { v: try mk_X(1), n: 4 } let B_X { v: x, n: k } = move b print(k) touch_X(x) print("end") return',
    'destructure_fail': 'let B_X { v: x, n: k } = try box_X(1) let n = try bad(1) touch_X(x) print(n + k) return',
    'buffer_end': 'mut b = try reserve(T, 2) try buffer.push(mut b, try mk_X(1)) try buffer.push(mut b, try mk_X(11)) print(b.len) print("end") return',
    'buffer_error': 'mut b = try reserve(T, 2) try buffer.push(mut b, try mk_X(1)) try buffer.push(mut b, try no_X(11)) print(b.len) return',
    'buffer_full': 'mut b = try reserve(T, 1) try buffer.push(mut b, try mk_X(1)) try buffer.push(mut b, try mk_X(11)) print(b.len) return',
    'buffer_full_catch': 'mut b = try reserve(T, 1) try buffer.push(mut b, try mk_X(1)) let y = try mk_X(11) buffer.push(mut b, move y) catch print("full") print(b.len) return',
    'buffer_pop_case': 'mut b = try reserve(T, 2) try buffer.push(mut b, try mk_X(1)) try buffer.push(mut b, try mk_X(11)) let x = try buffer.pop(mut b) print("popped") touch_X(x) print(b.len) return',
    'buffer_pop_ignored': 'mut b = try reserve(T, 2) try buffer.push(mut b, try mk_X(1)) try buffer.push(mut b, try mk_X(11)) try buffer.pop(mut b) print("popped") print(b.len) return',
    'buffer_replace_case': 'mut b = try reserve(T, 2) try buffer.push(mut b, try mk_X(1)) let old = buffer.replace(mut b, 0, try mk_X(11)) print("rep") touch_X(old) print(b.len) return',
    'buffer_replace_ignored': 'mut b = try reserve(T, 2) try buffer.push(mut b, try mk_X(1)) buffer.replace(mut b, 0, try mk_X(11)) print("rep") print(b.len) return',
    'buffer_swap_remove_case': 'mut b = try reserve(T, 2) try buffer.push(mut b, try mk_X(1)) try buffer.push(mut b, try mk_X(11)) let old = buffer.swap_remove(mut b, 0) print("rm") touch_X(old) print(b.len) return',
    'buffer_grow_case': 'mut b = try reserve(T, 1) try buffer.push(mut b, try mk_X(1)) try buffer.grow(mut b, 4) try buffer.push(mut b, try mk_X(11)) print(b.len) return',
    'buffer_element_field': 'mut b = try reserve(B_X, 1) try buffer.push(mut b, try box_X(1)) b[0].v = try mk_X(11) print("mid") print(b.len) return',
    'mut_param_replace': 'mut b = try box_X(1) try swap_X(mut b) print("mid") touch_X(b.v) print("end") return',
}
PER += '''fn box_X(v: i32) -> Error!B_X { return B_X { v: try mk_X(v), n: v } }
fn size_X(v: i32) -> i32 { let r = sized_X(v) catch 0 return r }
fn sized_X(v: i32) -> Error!i32 { return (try box_X(v)).n }
fn eat_X(x: T, n: i32) -> Error!void { print(n) touch_X(x) return }
fn swap_X(b: mut B_X) -> Error!void { b.v = try mk_X(31) print("in") return }
'''
# [N]T is not a type argument, so these events have no Buffer of fixed arrays.
NO_RESERVE = {"ah", "ao"}


def program(container):
    ty = CONTAINERS[container]
    def fill(text): return re.sub(r"\bT\b", ty, text.replace("_X", "_" + container))
    events = {name: fill(text) for name, text in EVENTS.items()
              if not (container in NO_RESERVE and "reserve(T" in text)}
    body, calls = PRELUDE + fill(PER), []
    for name, text in events.items():
        body += f"fn c_{name}(c: bool) -> Error!void {{ {text} }}\n"
        for flag in ("true", "false") if re.search(r"\bc\b", text) else ("true",):
            calls.append(f'    print("# {name} {flag}")\n    c_{name}({flag}) catch print("error")\n')
    return body + "fn main() {\n" + "".join(calls) + '    print("# live")\n    print(live_allocations())\n}\n'


def sections(output):
    found, current = {}, None
    for line in output.decode().splitlines():
        if line.startswith("# "): current = found.setdefault(line[2:], [])
        else: current.append(line)
    return found


@unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
class DropMatrixTests(unittest.TestCase):
    def test_each_container_and_event_drops_each_value_once(self):
        from tools.checks import fuzz_differential as fuzz
        for container in CONTAINERS:
            with self.subTest(container=container), tempfile.TemporaryDirectory() as folder:
                results = fuzz.execute(program(container), folder)
                self.assertEqual({r["status"] for r in results.values()}, {"exit:0"}, results)
                runs = {backend: sections(r["output"]) for backend, r in results.items()}
                for event, lines in runs["interpreter"].items():
                    with self.subTest(container=container, event=event):
                        made = sorted(line[2:] for line in lines if line.startswith("+ "))
                        dropped = sorted(line[2:] for line in lines if line.startswith("- "))
                        self.assertEqual(dropped, made, lines)
                        for backend, run in runs.items(): self.assertEqual(run.get(event), lines, backend)
                self.assertEqual(runs["native"]["live"], ["0"])


if __name__ == "__main__":
    unittest.main()
