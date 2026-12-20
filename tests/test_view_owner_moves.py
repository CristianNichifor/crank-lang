"""Moving an owner invalidates the descriptor but preserves its shared views."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from tools.checks.conformance import checked


SOURCE = """
import "base:mem"
error Error { include mem.Error, include task.Error }
type Loan { own: Buffer(u8), bytes: []u8, flag: u8 }
type Writer { own: Buffer(u8), bytes: mut []u8 }
fn inspect(x: Loan) { print(x.bytes[0]) }
fn observe(x: ref Loan) { print(x.own[0]) }
fn pair(x: Loan, y: Loan) {}
fn put(x: Writer) {}
fn relay(x: ref u8) -> ref u8 { return ref x }
fn slot(x: mut Loan) -> mut u8 { return mut x.flag }
fn main() -> Error!void {
    mut heap = system_allocator()
    mut source = [1]u8 { 1 }
    mut first = Loan { own: try buffer.fill(mut heap, 1, 7 as u8), bytes: source[0..], flag: 2 }
"""
PEER = "let second = Loan { own: try buffer(u8, mut heap, 1), bytes: source[0..], flag: 3 } "
SCOPE = "try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) { "


class ViewOwnerMoves(unittest.TestCase):
    def check(self, body, source=SOURCE):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            path.write_text(source + body + "\n}")
            checked(path)

    def rejected(self, body, code, source=SOURCE):
        with self.assertRaises(Fault) as failed:
            self.check(body, source)
        self.assertEqual(failed.exception.diagnostic.code, code, failed.exception.diagnostic)

    def test_distinct_owners_share_a_read_only_source(self):
        self.check(PEER + "let next = move first inspect(move next) inspect(move second)")
        self.check(PEER + "pair(move first, move second)")
        self.check(PEER + SCOPE + """
            let a = try spawn tasks, inspect(move first)
            let b = try spawn tasks, inspect(move second)
            try task.join(move a)
            try task.join(move b)
        }
        source[0] = 9""")

    def test_loans_on_the_moved_value_still_block_transfer(self):
        for loan, use, code in (
                ("view(first.own)", "pin[0]", "E172"),
                ("ref first.flag", "pin", "E172"),
                ("relay(first.flag)", "pin", "E172"),
                ("mut slot(mut first)", "pin", "E715"),
                ("mut first", "pin.flag", "E172")):
            with self.subTest(loan=loan):
                self.rejected(f"let pin = {loan} inspect(move first) print({use})", code)
        self.rejected("let pin = view(first.own) " + PEER.replace("source[0..]", "pin")
                      + "inspect(move first) inspect(move second)", "E715")
        self.rejected(SCOPE + "let a = try spawn tasks, observe(first) inspect(move first) }", "E172")
        self.rejected("inspect(move first) observe(first)", "E160")

    def test_returned_field_loans_pin_the_owner_even_with_static_views(self):
        static = SOURCE.replace("bytes: source[0..]", 'bytes: "abc"')
        self.rejected("let pin = relay(first.flag) inspect(move first) print(pin)", "E172", static)
        self.rejected("let pin = mut slot(mut first) inspect(move first) print(pin)", "E715", static)

    def test_moved_views_pin_backing_storage_until_last_use_or_join(self):
        self.rejected("let next = move first source[0] = 9 inspect(move next)", "E715")
        self.rejected(SCOPE + "let a = try spawn tasks, inspect(move first) source[0] = 9 }", "E172")
        with self.assertRaises(Fault) as failed:
            checked(Path(__file__).parent / "reject" / "sync-channel-move.crk")
        self.assertEqual(failed.exception.diagnostic.code, "E715")

    def test_writable_views_cannot_share_the_move(self):
        redirected = SOURCE.replace("fn main()", "fn run(out: mut []u8)")
        self.rejected("out = source[0..] inspect(move first) out[0] = 9 } fn main() {", "E172", redirected)
        writer = "let writer = Writer { own: try buffer(u8, mut heap, 1), bytes: source[0..] } "
        for calls in ("put(move writer) inspect(move first)", "inspect(move first) put(move writer)"):
            with self.subTest(calls=calls):
                self.rejected(writer + calls, "E715")
