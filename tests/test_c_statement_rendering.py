"""CBackend.block and CBackend.stmt skip per-statement work that selects nothing; the emitted C is unchanged."""
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir import pass_verify
from crank_lang.ir.ir import lower

PROGRAM = """import "base:mem"

error Bad { Empty = "empty", Range = "range" }
error Load { include mem.Error, include Bad }

type Point { x: i32, y: i64, tag: u8 }
type Named { bytes: Buffer(u8), number: i32 }
enum Toggle { Off, On(i32) }

fn first(items: []Point) -> Bad!Point {
    if items.len == 0 { fail Bad.Empty }
    return items[0]
}

fn total(items: []i32) -> i32 {
    mut sum = 0
    for x in items { sum += x }
    return sum
}

fn raise(items: mut []i32) {
    for mut x in items { x += 1 }
}

fn count(limit: u32) -> u32 {
    mut i: u32 = 0
    mut hits: u32 = 0
    while i < limit {
        i += 1
        if i % 3 == 0 { continue }
        if i > 40 { break }
        hits += 1
    }
    return hits
}

fn grid(rows: u32, columns: u32) -> u32 {
    mut cells: u32 = 0
    outer: for row in 0..rows {
        for column in 0..columns {
            if column > row { continue outer }
            if cells > 50 { break outer }
            cells += 1
        }
    }
    return cells
}

fn value(toggle: Toggle) -> i32 {
    match toggle {
        Toggle.Off { return 0 }
        Toggle.On(n) { return n }
    }
}

fn note(tag: i32) { print(tag) }

fn named(heap: mut Allocator) -> mem.Error!Named {
    mut bytes = try buffer.reserve(u8, mut heap, 4)
    try buffer.push(mut bytes, 65)
    return Named { bytes: move bytes, number: 3 }
}

fn fill(heap: mut Allocator, n: usize) -> Load!i64 {
    mut out = try buffer.reserve(Point, mut heap, n)
    for k in 0..n { try buffer.push(mut out, Point { x: k as i32, y: 2, tag: 1 }) }
    defer note(7)
    let index: usize = 1
    let wide: i64 = 9
    out[index].x = 5
    out[index].y = wide
    out[index].tag = 3
    let a = try first(out)
    let fallback = first(view(out)[0..0]) catch Point { x: 0, y: 0, tag: 0 }
    mut table = [4]i32 { 1, 5, 2, 8 }
    table[2] = total(table)
    raise(mut table)
    let ok = a.x == 0 and table[2] > 3 or fallback.tag == 0
    mut result: i64 = 0
    if ok { result = a.y + wide } else { result = -1 }
    let holder = try named(mut heap)
    let Named { bytes, number } = move holder
    result += number as i64 + bytes.len as i64
    result += value(Toggle.On(4)) as i64 + count(9) as i64 + grid(4, 4) as i64
    first(view(out)[0..0]) catch |why| {
        note(error_name(why).len as i32)
        return result
    }
    return result + out[index].y
}

fn main() -> Load!void {
    mut heap = system_allocator()
    print(try fill(mut heap, 3))
}
"""


class Before(CBackend):
    """The statement and block loops as they were: every statement takes the full path."""
    released = None

    def block(self, body, initial=None, file_group=None):
        old_env = self.env
        self.env = dict(old_env)
        if initial: self.env.update(initial)
        self.scopes.push()
        entering = not old_env.get("__entered")
        if entering:
            for name, ty in getattr(self, "owned_params", []): self.scopes.current.add_owner(name, ty)
            self.env["__entered"] = "1"
        self.line("{"); self.indent += 1
        if entering and getattr(self, "public_entry", False):
            if self.provider_enabled:
                self.line("uni_provider_entry_guard(&uni_native_provider_runtime);")
            elif self.foreign_functions:
                self.line("if (uni_foreign_depth) uni_trap();")
        if entering:
            facts, self.slice_length_facts = getattr(self, "slice_length_facts", ()), ()
            for expression in facts:
                self.line(f"UNI_ASSUME({expression}.len <= UNI_OBJECT_SIZE_MAX);")
            for node, pointer in getattr(self, "raw_backings", ()):
                self.line(f"unsigned char *{pointer} = __builtin_alloca_with_align(sizeof({self.ctype(node.attrs['resolved'])}), 128);")
        previous_store = None
        assert not self.task_file_cancel_experiment and file_group is None
        for i, n in enumerate(body):
            key = self.scalar_element_store(n)
            self.repeated_indexes = frozenset({key[2]}) if key is not None and key[:2] == previous_store else frozenset()
            previous_store = key and key[:2]
            if self.repeated_indexes and self.bounds_audit_function is not None:
                from crank_lang.ir import bounds_audit
                bounds_audit.repeated_store(self.bounds_audit_function, body[i - 1] if i else None,
                                            n, self.repeated_indexes)
            self.stmt(n, file_group=None, previous=body[i - 1] if i else None)
            self.repeated_indexes = frozenset()
        if not body or body[-1].kind not in {"return", "break", "continue"}:
            self.cleanup(len(self.scopes) - 1)
        self.indent -= 1; self.line("}")
        self.scopes.pop(); self.env = old_env

    def stmt(self, n, file_group=None, previous=None):
        enclosing = self.trap_site
        if self.no_trap or self.trap_reports: self.trap_site = n
        self.exact_step = n if self.steps_exactly(n) and n is not self.only_step else None
        if self.exact_step is n and self.bounds_audit_function is not None:
            from crank_lang.ir import loop_verify
            loop_verify.increment(self.bounds_audit_function, n, self.proven)
        entry = self.proven
        stepped = self.stepped_facts(n)
        kept = self.drop_written_facts(n)
        outer = self.enter_statement(n)
        scope = self.scopes.current
        start = scope.mark()
        try:
            self.emit_statement(n, file_group=file_group, previous=previous)
            if self.debug_lines:
                if n.kind == "bind":
                    self.debug_binding(n)
                elif n.kind == "destructure":
                    for binding in n.attrs["bindings"]:
                        self.debug_binding(binding)
            if n.kind not in {"return", "break", "continue"}:
                self.release_temporaries(scope, start)
        finally:
            learned = self.leave_statement(n, outer)
            if self.debug_lines: self.trap_site = enclosing
        self.learn_after_statement(n, kept | learned | stepped)
        if n.kind == "while":
            self.learn_after_loop(n, entry)


def recording(kind):
    """kind with a record of what each statement saw and of every release that ended a temporary."""
    class Recorder(kind):
        def __init__(self, *args, **kwargs):
            self.seen, self.ended, self.idle, self.elsewhere = [], [], 0, 0
            super().__init__(*args, **kwargs)

        def emit_statement(self, n, file_group=None, previous=None):
            self.seen.append((n.kind, n.token.line, n.token.col, previous and (previous.kind, previous.token.line),
                              len(self.repeated_indexes)))
            return super().emit_statement(n, file_group=file_group, previous=previous)

        def release_temporaries(self, scope, start):
            pending = [(owner.value, str(owner.ty), owner.temporary) for owner in scope.owners[start:]]
            if sys._getframe(1).f_code.co_name != "stmt": self.elsewhere += 1
            elif pending: self.ended.append(pending)
            else: self.idle += 1
            return super().release_temporaries(scope, start)
    return Recorder


class StatementRendering(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.entry = Path(folder.name) / "main.crk"
        cls.entry.write_text(PROGRAM, encoding="utf-8")

    def emitted(self, kind, debug=False, audit=False):
        _, checker, diagnostics, _ = ModuleLoader().load(self.entry)
        self.assertEqual(diagnostics, [])

        def run():
            backend = kind(lower(checker), profile="hosted")
            if debug:
                backend.report_traps()
                backend.debug_lines = True
            source, manifest = backend.generate()
            return backend, source, manifest
        if audit:
            with pass_verify.verification("c"):
                return run()
        return run()

    def test_emitted_c_matches_the_full_path(self):
        for debug, audit in ((False, False), (True, False), (False, True)):
            with self.subTest(debug=debug, audit=audit):
                old, old_source, old_manifest = self.emitted(recording(Before), debug, audit)
                new, source, manifest = self.emitted(recording(CBackend), debug, audit)
                self.assertEqual(source, old_source)
                self.assertEqual(manifest, old_manifest)
                self.assertEqual(new.native_header, old.native_header)
                self.assertEqual(new.native_modules, old.native_modules)
                # Each statement sees the same predecessor and the same repeated store.
                self.assertEqual(new.seen, old.seen)
                kinds = {kind for kind, *_ in new.seen}
                self.assertLessEqual({"bind", "destructure", "assign", "return", "expr", "defer", "if", "while",
                                      "for", "break", "continue"}, kinds)
                self.assertTrue(any(repeated for *_, repeated in new.seen))
                self.assertTrue(any(previous is None for _, _, _, previous, _ in new.seen))

    def test_a_skipped_release_had_nothing_to_end(self):
        old, _, _ = self.emitted(recording(Before))
        new, _, _ = self.emitted(recording(CBackend))
        # A statement that put owners past its mark still releases them: same C names, same order.
        self.assertTrue(any(temporary for pending in new.ended for _, _, temporary in pending))
        self.assertEqual(new.ended, old.ended)
        # Only releases with no owner past the mark are gone, and only those a statement made.
        self.assertEqual(new.idle, 0)
        self.assertGreater(old.idle, 0)
        self.assertEqual(new.elsewhere, old.elsewhere)

    def test_repeated_emission_is_deterministic(self):
        self.assertEqual(self.emitted(CBackend)[1], self.emitted(CBackend)[1])

    def test_no_repeated_store_outlives_its_block(self):
        backend, _, _ = self.emitted(CBackend)
        self.assertEqual(backend.repeated_indexes, frozenset())


if __name__ == "__main__":
    unittest.main()
