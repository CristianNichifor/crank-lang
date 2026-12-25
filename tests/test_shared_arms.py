"""One match arm for several variants that carry fields: its rules, its single body, the store and the editor."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.backends.c import wasm_tasks  # noqa: E402
from crank_lang.backends.c.backend import CBackend  # noqa: E402
from crank_lang.backends.c.native_build import host_target  # noqa: E402
from crank_lang.backends.direct_wasm import wasm_worker_pool  # noqa: E402
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend  # noqa: E402
from crank_lang.frontend.frontend import compile_source  # noqa: E402
from crank_lang.incremental import module_c, program_join  # noqa: E402
from crank_lang.incremental.module_store import ModuleStore  # noqa: E402
from crank_lang.ir import enum_lowering  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from crank_lang.ir.ir_verify import IRInvariantError  # noqa: E402
from crank_lang.ir.pass_verify import nodes, verification  # noqa: E402
from crank_lang.tooling.lsp_server import Server  # noqa: E402
from crank_lang.tooling.source_formatter import format_source  # noqa: E402
from tools.checks.conformance import checked  # noqa: E402
from test_check_watch import Script  # noqa: E402
from test_error_data import POOL  # noqa: E402
from test_module_cache import NewProcess  # noqa: E402
from test_module_store import shown, whole  # noqa: E402

FIXTURES = [ROOT / "tests/pass" / name for name in ("match-shared-fields.crk", "match-shared-owners.crk")]
TYPES = """enum E { A { x: u32, y: u8 }, B { y: u8, x: u32 }, C { x: u8, z: u32 }, P(u32), Q(u32), R(u8), O { x: Buffer(u32) }, U, V }
enum N { In(E), Out(E) }
"""


def first(arms, ty="E", mode="move e"):
    """(code, message, hint, the text at the fault) of a match with these arms and a wildcard."""
    text = f"{TYPES}fn f(e: {ty}) -> u32 {{\n    match {mode} {{\n        {arms}\n        _ {{ return 0 }}\n    }}\n}}\nfn main() {{}}\n"
    found = compile_source(text)[3]
    if not found: return None
    token = found[0].token
    return found[0].code, found[0].message, found[0].hint, text.split("\n")[token.line - 1][token.col - 1:]


class RuleTests(unittest.TestCase):
    def test_the_fault_is_at_the_pattern_that_differs(self):
        same = "Every pattern of an arm binds the same names with the same types"
        for arms, code, message, hint, at in (
                ("E.A { x, y }, E.B { x, y: _ } {}", "E190", "A binds y, but B does not; it drops y", f"{same}; write y.", "_ } {}"),
                ("E.A { x, y: _ }, E.B { x, y } {}", "E190", "B binds y, but A does not", f"{same}; field: _ drops a field.", "y } {}"),
                ("E.A { x, y: _ }, E.C { x: _, z } {}", "E190", "C binds z, but A does not", f"{same}; write z: x.", "z } {}"),
                ("E.A { x, y: _ }, E.C { x, z: _ } {}", "E190", "x has type u8 in C, but u32 in A", f"{same}. Write a separate arm for C.", "x, z: _ } {}"),
                ("E.P(x), E.O { x } {}", "E190", "x has type Buffer(u32) in O, but u32 in P", f"{same}. Write a separate arm for O.", "x } {}"),
                ("E.P(x), E.Q(_) {}", "E190", "P binds x, but Q does not", f"{same}.", "Q(_) {}"),
                ("E.P(_), E.Q(x) {}", "E190", "Q binds x, but P does not", f"{same}; (_) drops a payload.", "Q(x) {}"),
                ("E.P(x), E.U {}", "E190", "P binds x, but U does not", f"{same}.", "U {}"),
                ("E.A { x, y: _ }, E.B { x, y: _ }, E.C { x, z: _ } {}", "E190", "x has type u8 in C, but u32 in A",
                 f"{same}. Write a separate arm for C.", "x, z: _ } {}"),
                ("E.A { x, y: _ }, E.B { x } {}", "E752", "The pattern for B leaves out y", "Name every field; field: _ ignores one.", "B { x } {}"),
                ("E.A { x, y: _ }, E.B { x }", "E190", "{ x } is read as the body of this arm, not as the fields of B",
                 "Write the pattern before the body, as in B { x } { ... }.", "B { x }"),
                ("E.A { x, y: _ }, E.A { x, y: _ } {}", "E191", "Duplicate match arm A", "", "A { x, y: _ } {}"),
                ("E.P(x), _ {}", "E700", "The wildcard arm _ stands alone", "", "_ {}")):
            with self.subTest(arms):
                self.assertEqual(first(arms), (code, message, hint, at))

    def test_a_nested_pattern_stands_alone(self):
        for arms, at in (("N.In(E.P(x)), N.Out(E.P(x)) {}", "E.P(x)), N.Out(E.P(x)) {}"), ("N.In(x), N.Out(E.P(x)) {}", "E.P(x)) {}")):
            with self.subTest(arms):
                code, message, _, place = first(arms, "N")
                self.assertEqual((code, message, place), ("E190", "An arm that names several variants takes no nested pattern", at))

    def test_the_order_of_fields_and_names_is_free(self):
        for arms in ("E.A { x, y: _ }, E.B { x, y: _ } { return x }", "E.A { x, y: _ }, E.C { x: _, z: x } { return x }",
                     "E.P(x), E.A { x, y: _ }, E.Q(x) { return x }", "E.U, E.P(_), E.A { x: _, y: _ }, E.V { return 1 }"):
            for mode in ("move e", "borrow e"):
                with self.subTest(arms, mode=mode): self.assertIsNone(first(arms, mode=mode))

    def test_the_formatter_spaces_the_patterns(self):
        text = "fn f(e: E) {\n    match e {\n        E.A{ x,y:_ },E.B{ y:_,x }{ }\n        E.P(x),E.Q(x){ }\n    }\n}\n"
        wanted = "fn f(e: E) {\n    match e {\n        E.A { x, y: _ }, E.B { y: _, x } { }\n        E.P(x), E.Q(x) { }\n    }\n}\n"
        self.assertEqual(format_source(text), wanted)
        self.assertEqual(format_source(wanted), wanted)


class BackendTests(unittest.TestCase):
    def program(self, shared):
        parts, body = ("Job.Read { n, data: _ }", "Job.Write { data: _, n }", "Job.Seek { by: _, n, data: _ }"), "{ return n + 123456789 }"
        arms = f"{', '.join(parts)} {body}" if shared else " ".join(f"{part} {body}" for part in parts)
        return ("enum Job { Read { n: i32, data: Buffer(u8) }, Write { data: Buffer(u8), n: i32 }, Seek { by: u64, n: i32, data: Buffer(u8) }, End }\n"
                f"export fn f(job: Job) -> i32 {{ match move job {{ {arms} Job.End {{ return 0 }} }} }}\nfn main() {{ print(f(Job.End)) }}\n")

    def test_the_body_is_written_once(self):
        number = bytes((123456789 >> 7 * k & 127) | (128 if k < 3 else 0) for k in range(4))  # as LEB128
        with tempfile.TemporaryDirectory() as folder:
            sizes = []
            counts = []
            for shared in (True, False):
                path = Path(folder).resolve() / "main.crk"
                path.write_text(self.program(shared), encoding="utf-8")
                module = DirectWasmBackend(checked(path)).generate()[0]
                self.assertEqual(CBackend(checked(path)).generate()[0].count("123456789"), 1 if shared else 3)
                counts.append(module.count(number))
                sizes.append(len(module))
            self.assertLess(*sizes)
            self.assertGreater(counts[0], 0)
            self.assertEqual(counts[1], 3 * counts[0])  # main holds a copy of f

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_fixtures_agree_on_four_backends(self):
        def run(*arguments):
            ran = subprocess.run([str(a) for a in arguments], capture_output=True, text=True, timeout=300, cwd=ROOT, stdin=subprocess.DEVNULL)
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
            return ran.stdout
        for path in FIXTURES:
            with self.subTest(path.name), tempfile.TemporaryDirectory() as folder:
                wanted = [line for line in run(sys.executable, "crank", "run", path).splitlines() if "interpreter steps" not in line]
                self.assertGreater(len(wanted), 10)
                for label, flags in (("native", ["--target", "native"]), ("clang", ["--target", "wasm", "--wasm-backend", "clang"]),
                                     ("direct", ["--target", "wasm", "--wasm-backend", "direct"])):
                    out = Path(folder) / label
                    run(sys.executable, "crank", "build", "--verify-ir", *flags, "-o", out, path)
                    ran = run(out / host_target().program_name) if label == "native" else run("node", "runtime/js/wasm-call.mjs", out, "__run")
                    self.assertEqual(ran.splitlines(), wanted, label)


SHAPES = """pub enum Shape {{ Dot {{ {dot} }}, Ring {{ r: u32, data: Buffer(u8), at: u32 }}, None{more} }}
pub fn dot() -> Shape {{ return Shape.None }}
"""
MAIN = """import shapes.{Shape, dot}
fn place(shape: Shape) -> u32 {
    match move shape {
        Shape.Dot { at, data }, Shape.Ring { r: _, data, at } { return at + data.len as u32 }
        Shape.None { return 0 }
    }
}
fn main() { print(place(dot())) }
"""
GOOD = "at: u32, data: Buffer(u8)"
STATES = [SHAPES.format(dot=dot, more=more) for dot, more in (
    (GOOD, ""), ("data: Buffer(u8), at: u32", ""), ("at: u16, data: Buffer(u8)", ""), ("at: u32, data: Buffer(u16)", ""),
    ("at: u32, data: Buffer(u8), new: u8", ""), (GOOD, ", Line { at: u32 }"), ("at: u32", ""))]


class Folder(unittest.TestCase):
    def setUp(self):
        folder, home = tempfile.TemporaryDirectory(), tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(home.cleanup)
        patched = patch.dict(os.environ, {"XDG_CACHE_HOME": home.name})
        patched.start()
        self.addCleanup(patched.stop)
        self.folder = Path(folder.name).resolve()
        self.entry = self.folder / "main.crk"
        self.write("shapes.crk", STATES[0])
        self.write("main.crk", MAIN)

    def write(self, name, text): (self.folder / name).write_text(text, encoding="utf-8")


class PoolTests(Folder):
    SHARED = """error Bad { A { x: u16, y: u8 }, B { y: u8, x: u16 }, C { y: u32, x: u16 } }
fn give(n: i64) -> Bad!i64 { if n == 1 { fail Bad.B { y: 2, x: 1 } } if n == 7 { fail Bad.C { y: 9, x: 7 } } fail Bad.A { x: n as u16, y: 3 } }
fn pick(n: i64) -> i64 {
    return give(n) catch |why| { match why { Bad.A { x, y: _ }, Bad.B { y: _, x }, Bad.C { y: _, x } { return x as i64 } } }
}
fn work(n: i64)"""

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_a_worker_reads_the_fields_of_several_errors(self):
        self.write("main.crk", POOL.replace("fn work(n: i64)", self.SHARED).replace("mut sum = n", "mut sum = pick(n)").replace("    return n\n", "    return pick(n)\n"))
        for pool in (wasm_worker_pool, wasm_tasks) if shutil.which("clang") else (wasm_worker_pool,):
            report = json.loads(pool.run(checked(self.entry), workers=2))
            self.assertEqual((report["result"], report["submissions"]), (0, 3))


class EvidenceTests(unittest.TestCase):
    """--verify-ir compares what the lowered arm reads with the checked patterns."""

    SOURCE = """enum E { A { x: u32, y: u32, data: Buffer(u8) }, B { y: u32, data: Buffer(u8), x: u32 }, C { x: u32, y: u32 }, D }
fn taken(e: E) -> u32 { match move e { E.A { x, y: _, data }, E.B { y: _, data, x } { return x + data.len as u32 } E.C { x: _, y: _ }, E.D { return 0 } } }
fn read(e: ref E) -> u32 { match borrow e { E.A { x, y, data: _ }, E.B { y, data: _, x }, E.C { x, y } { return x * 10 + y } E.D { return 0 } } }
"""

    def verify(self, function, mutate):
        original = enum_lowering.lower_matches

        def transform(ir, checker):
            original(ir, checker)
            if mutate: mutate([n for n in nodes(ir.functions[function].children) if "layouts" in n.attrs])

        checker, diagnostics = compile_source(self.SOURCE)[2:]
        self.assertEqual(diagnostics, [])
        with verification("native"), patch.object(enum_lowering, "lower_matches", transform): lower(checker)

    def test_other_places_are_refused(self):
        def moved(found):  # B gives its y for x
            tag, payload, fields, dropped = found[0].attrs["layouts"][1]
            found[0].attrs["layouts"] = (found[0].attrs["layouts"][0], (tag, payload, tuple("y" if f == "x" else f for f in fields), dropped))

        def kept(found):  # the reads of x and y trade their places in B
            one, two = found[0].attrs["layouts"], found[1].attrs["layouts"]
            found[0].attrs["layouts"], found[1].attrs["layouts"] = (one[0], two[1], *one[2:]), (two[0], one[1], *two[2:])

        for function, mutate in (("taken", moved), ("read", kept), ("read", lambda found: found[0].attrs.update(tag_known="rest")),
                                 ("taken", lambda found: found[0].attrs.update(layouts=found[0].attrs["layouts"][:1]))):
            with self.subTest(function, mutate=mutate.__name__):
                self.verify(function, None)
                with self.assertRaises(IRInvariantError): self.verify(function, mutate)


class StoreTests(Folder):
    def test_kept_modules_and_the_cache_answer_as_a_whole_check(self):
        kept, cached, faulty = ModuleStore(self.entry), NewProcess(self.entry), 0
        for state in [*STATES, *reversed(STATES), STATES[5], STATES[1]]:
            self.write("shapes.crk", state)
            expected = whole(self.entry)
            faulty += bool(expected)
            self.assertEqual(shown(kept.check().diagnostics), expected)
            self.assertEqual(shown(cached.check().diagnostics), expected)
        self.assertEqual(faulty, 11)

    def test_watch_answers_as_a_new_check(self):
        write = lambda text: lambda: self.write("shapes.crk", text)
        steps = [step for state in (STATES[1], STATES[2], STATES[0], STATES[5], STATES[1]) for step in (write(state), *[None] * 8)]
        self.assertEqual([status for status, _ in Script(self, [self.entry], steps).play()], [0, 0, 1, 0, 1, 0])

    def test_kept_c_text_follows_the_places_of_the_fields(self):
        self.addCleanup(module_c.FORGET.clear)
        store = module_c.keep(program_join.keep(ModuleStore(self.entry)))
        texts = []
        for state in (STATES[0], STATES[1], STATES[0]):
            self.write("shapes.crk", state)
            program_join.check_program(store)
            result = module_c.emit(store, verified=True)
            self.assertIsNone(module_c.difference(result, module_c.clean(store)))
            texts.append(result.source)
        self.assertEqual(texts[0], texts[2])
        self.assertNotEqual(texts[0], texts[1])


class EditorTests(Folder):
    def setUp(self):
        super().setUp()
        self.server = Server(io.BytesIO())
        self.server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {"uri": self.entry.as_uri(), "text": MAIN}}})

    def at(self, spelling):
        start = MAIN.index(spelling)
        line = MAIN.count("\n", 0, start)
        return {"textDocument": {"uri": self.entry.as_uri()}, "position": {"line": line, "character": start - MAIN.rfind("\n", 0, start) - 1}}

    def test_a_name_is_one_binding_in_every_pattern(self):
        for place in ("at, data }, Shape", "at } {", "at + data"):
            with self.subTest(place): self.assertIn("at: u32", self.server.hover(self.at(place))["contents"]["value"])
        found, = self.server.definition(self.at("at + data"))
        self.assertEqual(found["range"]["start"], self.at("at, data }, Shape")["position"])

    def test_the_names_are_offered_in_the_body_and_not_after_it(self):
        for arms, wanted in (
                ("E.A { spot, n: _ }, E.B { n: _, spot } { print(1) | } E.P(_), E.U {}", True),
                ("E.A { spot, n: _ }, // first\n E.P(spot) {\n print(1)\n | } E.B { n: _, spot: _ }, E.U {}", True),
                ("E.P(spot), E.A { spot, n: _ } { print(1) | } E.B { n: _, spot: _ }, E.U {}", True),
                ("E.P(spot), E.A { spot, n: _ } { print(1) } E.B { n: _, spot: _ }, E.U { print(2) | }", False),
                ("E.A { spot, n: _ }, E.B { n: _, spot } { print(1) } E.P(_), E.U { print(2) | }", False)):
            with self.subTest(arms):
                before, after = f"enum E {{ A {{ spot: u32, n: u8 }}, B {{ n: u8, spot: u32 }}, P(u32), U }}\nfn f(e: E) {{ match e {{ {arms} }} }}\nfn main() {{}}\n".split("|")
                document = {"uri": self.entry.as_uri()}
                self.server.handle({"method": "textDocument/didChange", "params": {"textDocument": document, "contentChanges": [{"text": before + after}]}})
                place = {"line": before.count("\n"), "character": len(before) - before.rfind("\n") - 1}
                found = self.server.handle({"method": "textDocument/completion", "params": {"textDocument": document, "position": place}})
                self.assertEqual("spot" in [item["label"] for item in found["items"]], wanted)

    def test_a_rename_reaches_every_pattern(self):
        text = """enum E { A { at: u32, n: u8 }, P(u32), Q(u32), U }
fn f(e: E) -> u32 { match e { E.P(x), E.Q(x), E.A { at: x, n: _ } { return x + 1 } E.U { return 0 } } }
fn main() { print(f(E.U)) }
"""
        self.write("main.crk", text)
        document = {"uri": self.entry.as_uri()}
        self.server.handle({"method": "textDocument/didChange", "params": {"textDocument": document, "contentChanges": [{"text": text}]}})
        before, line, after = text.split("\n", 2)
        for place in ("x), E.Q", "x), E.A", "x, n", "x + 1"):
            with self.subTest(place):
                changes = self.server.handle({"method": "textDocument/rename", "params": {
                    "textDocument": document, "position": {"line": 1, "character": line.index(place)}, "newName": "spot"}})["changes"]
                renamed = line
                for edit in sorted(changes[self.entry.as_uri()], key=lambda e: -e["range"]["start"]["character"]):
                    self.assertEqual(edit["range"]["start"]["line"], 1)
                    renamed = renamed[:edit["range"]["start"]["character"]] + edit["newText"] + renamed[edit["range"]["end"]["character"]:]
                self.assertIn("E.P(spot), E.Q(spot), E.A { at: spot, n: _ } { return spot + 1 }", renamed)

    def test_the_variants_are_found_in_every_pattern(self):
        found, = self.server.definition(self.at("Ring { r"))
        self.assertEqual(Path(found["uri"]).name, "shapes.crk")

    def test_a_new_variant_gets_an_arm(self):
        self.write("shapes.crk", STATES[5])
        text = MAIN.replace(" -> u32", "").replace("return at + data.len as u32", "print(at)").replace("{ return 0 }", "{}").replace("print(place(dot()))", "place(dot())")
        self.server = Server(io.BytesIO())
        self.server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {"uri": self.entry.as_uri(), "text": text}}})
        analysis = self.server.analysis(str(self.entry))
        found = [self.server._diagnostic(analysis.line_index(str(self.entry)), d) for d in analysis.grouped[str(self.entry)]]
        self.assertEqual([d["code"] for d in found], ["E192"])
        action, = self.server.handle({"method": "textDocument/codeAction", "params": {
            "textDocument": {"uri": self.entry.as_uri()}, "context": {"diagnostics": found}}})
        self.assertIn("Shape.Line(payload) { assert(false) }", action["edit"]["changes"][self.entry.as_uri()][0]["newText"])


if __name__ == "__main__":
    unittest.main()
