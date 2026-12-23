"""Function-local liveness facts answer as the plain passes did, and moves are still refused.

Each test compares the pass against a direct restatement of the unshared
computation on the same program: nested loops and branches, break and continue,
deferred calls and moved owners.
"""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.frontend.frontend import Fault
from crank_lang.semantics import liveness
from crank_lang.semantics.liveness import effective_live, live_block, uses
from crank_lang.semantics.ownership import owns
from tools.checks.conformance import checked

HEAD = '''import "base:mem"

fn consume(data: Buffer(u8)) {}
fn note(data: []u8) {}
fn empty(data: []u8) -> bool { return data.len == 0 }
fn pair(left: []u8, right: Buffer(u8)) -> bool { return left.len == 0 }
'''

ACCEPTED = HEAD + '''
fn work(limit: i32) -> mem.Error!i32 {
    mut heap = system_allocator()
    let first = try buffer(u8, mut heap, 3)
    let second = try buffer(u8, mut heap, 4)
    let third = try buffer(u8, mut heap, 5)
    defer note(first)
    mut total: i32 = 0
    let step: i32 = 1
    let bonus: i32 = 2
    mut i: i32 = 0
    while i < limit {
        mut j: i32 = 0
        while j < limit {
            let inner = try buffer(u8, mut heap, 2)
            if j % 2 == 0 {
                consume(move inner)
                j += step
                continue
            } else {
                if empty(inner) { total += 1 }
                consume(move inner)
            }
            for byte in second {
                let scratch = try buffer(u8, mut heap, 1)
                defer note(scratch)
                if byte > 7 { total += byte as i32 } else { total -= bonus }
                if empty(scratch) { break }
            }
            if total > 1000 { break }
            j += step
        }
        if empty(third) { total += 2 }
        i += 1
    }
    if total > 3 { consume(move second) } else { consume(move second) }
    let moved = move third
    if empty(moved) { total += 3 }
    return total
}

fn main() -> mem.Error!void {
    print(try work(3))
}
'''

MAIN = '''
fn main() -> mem.Error!void {
    mut heap = system_allocator()
    let data = try buffer(u8, mut heap, 3)
    let other = try buffer(u8, mut heap, 3)
    mut i: i32 = 0
BODY
    return
}
'''

# (body, message, line and column of the fault, note and its line)
REJECTED = (
    ('''    while i < 2 {
        while i < 1 {
            if i == 0 { consume(move data) }
            i += 1
        }
        i += 1
    }''', "Cannot move outer owner 'data' inside a loop", (15, 33), None),
    ('''    while i < 2 {
        let inner = try buffer(u8, mut heap, 1)
        if i == 0 { consume(move inner) } else { if i == 1 { consume(move inner) } }
        note(inner)
        i += 1
    }''', "Use of moved or possibly moved value 'inner'", (16, 14), ("'inner' moved here", 15)),
    ('''    if i == 0 {
        if i == 1 { consume(move data) } else { consume(move other) }
    }
    consume(move data)''', "Value 'data' was already moved", (16, 13), ("'data' moved here", 14)),
    ('''    if pair(data, move data) { i += 1 }''',
     "Cannot move 'data' while an earlier operand or destination still accesses it", (13, 19), None),
    ('''    while i < 2 {
        let inner = try buffer(u8, mut heap, 1)
        defer note(inner)
        if i == 0 { consume(move inner) }
        i += 1
    }''', "Cannot move 'inner'; a deferred call still needs it", (16, 29), None),
)


def compiled(source):
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / 'facts.crk'
        path.write_text(source)
        return checked(path)


def plain_live_block(body, live_out=(), pending_deferred=(), loops=()):
    """The liveness equations with every `uses` answer computed afresh."""
    deferred = set(pending_deferred)
    registrations = []
    for node in body:
        if node.kind == "defer":
            added = uses(node) - deferred
            registrations.append(added)
            deferred.update(added)
    live = set(live_out) | deferred
    for node in reversed(body):
        node.attrs["live_after"] = sorted(live)
        node.attrs["deferred_live"] = sorted(deferred)
        if node.kind == "if":
            yes = plain_live_block(node.attrs["body"], live, deferred, loops)
            no = plain_live_block(node.attrs["else"], live, deferred, loops)
            live = yes | no | uses(node)
        elif node.kind in {"for", "while"}:
            iterator_uses = uses(node)
            head = live | iterator_uses
            while True:
                body_live = plain_live_block(node.attrs["body"], head, deferred,
                                             (*loops, (node.attrs.get("label"), live, head)))
                if node.kind == "for":
                    body_live.discard(node.attrs["binding"])
                updated = live | iterator_uses | body_live
                if updated == head:
                    break
                head = updated
            live = head
        elif node.kind in {"with", "unsafe"}:
            live = plain_live_block(node.attrs["body"], live, deferred, loops) | uses(node)
        elif node.kind == "defer":
            deferred.difference_update(registrations.pop())
        elif node.kind == "return":
            live = uses(node) | deferred
        elif node.kind in {"break", "continue"}:
            _, after, head = next(loop for loop in reversed(loops) if node.value in {None, loop[0]})
            live = set(after if node.kind == "break" else head) | deferred
        else:
            if node.kind == "bind":
                live.discard(node.attrs["binding"])
            elif node.kind == "destructure":
                live.difference_update(b.attrs["binding"] for b in node.attrs["bindings"])
            live.update(uses(node))
        live.update(deferred)
        node.attrs["live_before"] = sorted(live)
    return live


def plain_drops(ir, body, parameter_owners=()):
    """Drop insertion with one closure per fact, as (line, column, name) per automatic drop."""
    drops = []

    def block(body, parameter_owners=()):
        candidates = set(parameter_owners)
        for node in body:
            for key in ("body", "else"):
                if key in node.attrs:
                    block(node.attrs[key])
            if node.kind == "bind" and not node.attrs.get("borrow_alias") and owns(node.attrs["resolved"], ir.records):
                candidates.add(node.attrs["binding"])
            elif node.kind == "destructure":
                candidates.update(b.attrs["binding"] for b in node.attrs["bindings"]
                                  if owns(b.attrs["resolved"], ir.records))
            retained = effective_live(ir, node.attrs.get("live_after", ()))
            retained |= effective_live(ir, node.attrs.get("deferred_live", ()))
            retained |= effective_live(ir, node.attrs.get("task_keeps", ()))
            if node.kind in {"return", "break", "continue"}:
                continue
            for identity in sorted(candidates - retained, reverse=True):
                drops.append((node.token.line, node.token.col, ir.binding_info[identity]["name"]))
                candidates.remove(identity)

    block(body, parameter_owners)
    return drops


def statements(body):
    for node in body:
        yield node
        for key in ("body", "else"):
            if key in node.attrs:
                yield from statements(node.attrs[key])


def facts(body):
    return [(node.kind, node.token.line, node.token.col, node.attrs.get("live_before"),
             node.attrs.get("live_after"), node.attrs.get("deferred_live")) for node in statements(body)]


class LivenessFactTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.expected_drops = {}
        original = liveness.insert_last_use_drops

        def observed(ir, *, record=None):
            # Before insertion: what the unshared computation would drop, statement by statement.
            for name, function in ir.functions.items():
                owners = [p.attrs["binding"] for p in function.attrs["params"]
                          if not p.attrs["mutable"] and not p.attrs.get("readonly") and owns(p.attrs["type"], ir.records)]
                cls.expected_drops[name] = plain_drops(ir, function.children, owners)
            return original(ir, record=record)

        with mock.patch.object(liveness, "insert_last_use_drops", observed):
            cls.ir = compiled(ACCEPTED)

    def test_loop_facts_match_unshared_liveness(self):
        work = self.ir.functions["work"]
        self.assertGreaterEqual(sum(node.kind in {"for", "while"} for node in statements(work.children)), 3)
        for name, function in self.ir.functions.items():
            with self.subTest(function=name):
                shared, plain = copy.deepcopy(function.children), copy.deepcopy(function.children)
                self.assertEqual(live_block(shared), plain_live_block(plain))
                self.assertEqual(facts(shared), facts(plain))

    def test_loop_memo_is_used_and_not_retained(self):
        calls = []
        original = liveness.uses

        def counted(node, memo=None):
            calls.append((id(node), memo is not None and id(node) in memo))
            return original(node, memo)

        body = copy.deepcopy(self.ir.functions["work"].children)
        with mock.patch.object(liveness, "uses", counted):
            live_block(body)
        self.assertTrue(any(hit for _, hit in calls), "the loop fixed point re-read no statement")
        # Outside a loop statement no memo exists, and a plain query returns a set of its own.
        loop = next(node for node in body if node.kind in {"for", "while"})
        self.assertIsNot(uses(loop), uses(loop))
        self.assertEqual(live_block.__defaults__[-1], None)

    def test_merged_closure_equals_three_closures(self):
        for function in self.ir.functions.values():
            for node in statements(function.children):
                parts = [node.attrs.get(key, ()) for key in ("live_after", "deferred_live", "task_keeps")]
                separate = set().union(*(effective_live(self.ir, part) for part in parts))
                self.assertEqual(effective_live(self.ir, {*parts[0], *parts[1], *parts[2]}), separate)

    def test_automatic_drops_match_unshared_insertion(self):
        self.assertTrue(self.expected_drops["work"])
        for name, function in self.ir.functions.items():
            with self.subTest(function=name):
                # An automatic drop carries the token of the statement it follows.
                actual = [(node.token.line, node.token.col, node.value) for node in statements(function.children)
                          if node.kind == "drop" and node.attrs.get("automatic")]
                self.assertEqual(actual, self.expected_drops[name])
        self.assertEqual(self.ir.analysis_stats["last_use_drops"], sum(map(len, self.expected_drops.values())))


class MovedValueTests(unittest.TestCase):
    def test_moved_values_in_nested_control_flow_are_rejected_exactly(self):
        for body, message, at, note in REJECTED:
            with self.subTest(message=message):
                with self.assertRaises(Fault) as raised:
                    compiled(HEAD + MAIN.replace("BODY", body))
                issue = raised.exception.diagnostic.issue()
                self.assertEqual((issue["code"], issue["message"]), ("E160", message))
                self.assertEqual((issue["line"], issue["column"]), at)
                notes = [(entry["message"], entry["line"]) for entry in issue.get("notes", ())]
                self.assertEqual(notes, [] if note is None else [note])


if __name__ == "__main__":
    unittest.main()
