"""An index put together from the parts of modules answers like that of the ordinary analysis, also where copies differ."""
import random
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.tooling.lsp_server import Server  # noqa: E402
import test_lsp_store as sessions  # noqa: E402

DEEP = '''import "core:sort_by"
pub type Box(comptime T: Type) { held: T, count: i32 }
pub distinct type Key = u64
pub type Row { id: Key, size: i32 }
pub error Error { Empty = "nothing here", Full = "no room" }
pub fn boxed(comptime T: Type, value: T) -> Box(T) { let made = Box(T) { held: value, count: 1 } return made }
pub fn twice(value: i32, change: ref fn(i32) -> i32) -> i32 { let once = change(value) return change(once) }
pub fn ordered(rows: mut []Row) { sort_by.unstable(mut rows, fn [](a: ref Row, b: ref Row) -> bool { return a.size < b.size }) }
pub fn sized(size: i32) -> Row { return Row { id: Key.wrap(1), size } }
fn helper(value: i32) -> i32 { let kept = value return kept }
pub fn checked(value: i32) -> Error!i32 { if value < 0 { fail Error.Empty } return helper(value) }
'''
MIDDLE = '''import deep.{Box, Error, Row, boxed, checked, twice}
pub error Failure { include Error, Lost = "lost" }
pub fn count(row: ref Row) -> i32 { let box = boxed(i32, row.size) return box.held + box.count }
pub fn more(value: i32) -> i32 { let step = 2 return twice(value, fn [copy step](x: i32) -> i32 { return x + step }) }
pub fn tried(value: i32) -> Failure!i32 { let found = try checked(value) return found }
'''
MAIN = '''import deep.{Box, Row, boxed, ordered, sized, twice}
import middle.{Failure, count, more, tried}
fn total(rows: []Row) -> i32 { mut sum = 0 for row in rows { sum += row.size } return sum }
fn main() {
    mut rows = [2]Row { sized(2), sized(1) }
    ordered(mut rows[0..])
    let flag = boxed(bool, true)
    let tally = count(rows[0])
    print(total(rows[0..]), tally, more(3), twice(4, fn [](x: i32) -> i32 { return x * 2 }), flag.held)
    let last = tried(1) catch |why| { print(error_message(why)) return }
    print(last)
}
'''
FILES = {"deep": DEEP, "middle": MIDDLE, "main": MAIN}
NAMES = ("Box", "held", "count", "Row", "size", "Error", "Empty", "boxed", "T:", "value", "made", "twice", "change", "once", "helper", "kept", "Failure", "row", "box", "step", "x:", "x +", "found",
         "rows", "sum", "flag", "why", "last", "checked", "sized", "Key")
# What an edit does to the places, the declarations or the copies that other modules know.
EDITS = {
    "deep": [("pub type Row", "// moved\n\npub type Row"), ("let kept", "let zz = 1 let kept"), ("let kept = value", "let kept: bool = value"), ("return kept", "return missing"), ("return made", "// c\n return made"),
             ("size: i32 }", "size: i32, more: i32 }"), ("size: i32 }", "size: i64 }"), ("sized(size", "sized(big"), ("change(value)", "change(value + 1)"), ("fn helper", "fn other() { }\nfn helper"), ("pub fn twice", "fn twice"),
             ("Full = ", "Full(i32) = "), ("held: T,", "/* c */held: T,"), ("let once", "let first"), ("helper(value) }", "helper( }"), ("{ held: value, count: 1 }", "{ count: 1, held: value }")],
    "middle": [("pub error", "// moved\npub error"), ("boxed(i32, row.size)", "boxed(bool, true)"), ("let step = 2", "let step: i32 = 2"), ("let step = 2", 'let step: i32 = "a"'), ("include Error, ", ""), ("tried(value: i32)", "tried(input: i32)"),
               ("box.held + box.count", "box.count"), ("Lost = ", "Gone = "), ("try checked", "checked")],
    "main": [("fn total", "\n\nfn total"), ("boxed(bool, true)", "boxed(u8, 1)"), ("boxed(bool, true)", "boxed(i32, true)"), ("error_message(why)", "1"), ("catch |why|", "catch |bad|"), ("x * 2", "x * x"), ("print(last)", "print(first)"), ("for row in", "for one in")],
}
METHODS = ("definition", "hover", "references", "documentHighlight", "prepareRename", "completion", "signatureHelp")


class IndexTests(unittest.TestCase):
    setUp, same = sessions.StoreTests.setUp, sessions.StoreTests.same

    def run(self, result=None):
        with patch.dict(sessions.FILES, FILES): return super().run(result)

    def question(self, chance, name, text):
        asked = chance.choice([needle for needle in NAMES if needle in text] or ["fn"])
        kind = chance.random()
        if kind < .1: return "ask", "", ("rename", (name, asked), {"newName": chance.choice(("renamed", "value", "size"))})
        if kind < .25: return "ask", "", (chance.choice(("semanticTokens/full", "inlayHint", "documentSymbol", "codeAction")), (name, asked), {"context": {"diagnostics": []}})
        if kind < .3: return "ask", "", ("workspace/symbol", (name, asked), {"query": asked[:2]})
        return "ask", "", (chance.choice(METHODS), (name, asked), {})

    def test_the_project_is_sound(self):
        editor = sessions.Editor(self.folder)
        for name in FILES: self.assertEqual([message["params"]["diagnostics"] for message in editor.step("open", name) if message["params"]["diagnostics"]], [])

    def session(self, seed, length=22):
        chance, now, applied = random.Random(seed), dict(FILES), {name: set() for name in FILES}
        steps = [("open", name) for name in chance.sample(["main", *FILES][1:], 3)]
        steps.append(("change", "main", MAIN + "// 1\n"))
        for _ in range(length):
            name = chance.choice(list(FILES))
            if applied[name] and chance.random() < .4: applied[name].pop()
            else: applied[name].add(chance.randrange(len(EDITS[name])))
            # Mostly one module is not as it was, so that most states are sound or have one fault.
            if chance.random() < .7: applied = {other: held if other == name else set() for other, held in applied.items()}
            for other in FILES:
                text = FILES[other]
                for number in sorted(applied[other]): text = text.replace(*EDITS[other][number], 1)
                if text != now[other]: steps.append(("change", other, text))
                now[other] = text
            if chance.random() < .1: steps.append(("save", name))
            steps += [self.question(chance, held, now[held]) for held in chance.choices(list(FILES), k=7)]
        return steps

    def test_random_sessions(self):
        for seed in (0, 12):
            with self.subTest(seed=seed): self.same(self.session(seed))
        self.assertGreater(self.from_parts, 40)

    def test_a_module_with_a_fault_sees_the_edits_below_it(self):
        broken, wide = MAIN.replace("print(last)", "let wrong: bool = 1"), MIDDLE.replace("-> i32 { let box = boxed(i32, row.size) return box.held + box.count }", "-> i64 { return 7 }")
        self.assertNotEqual(wide, MIDDLE)
        asked = [("ask", "", (method, ("main", needle), {})) for needle in ("tally", "rows", "why") for method in ("hover", "definition", "references")]
        self.same([("open", "main"), ("open", "middle"), ("change", "main", MAIN + "// 1\n"), *asked, ("change", "main", broken), *asked, ("change", "middle", wide), *asked,
                   ("change", "middle", MIDDLE), *asked, ("change", "main", MAIN), *asked])
        self.assertGreater(self.from_parts, 4)

    def test_an_edit_checks_only_the_edited_module_again(self):
        editor = sessions.Editor(self.folder)
        for step in (("open", "main"), ("open", "deep"), ("change", "deep", DEEP + "// 1\n")): editor.step(*step)
        editor.server.finish_analyses(lambda: False)
        from crank_lang.tooling.lsp_index import IndexStore
        real, checked = IndexStore._check, []
        def check(held, store, path, *more):
            checked.append(path.name)
            return real(held, store, path, *more)
        with patch.object(IndexStore, "_check", check), patch.object(Server, "_analyse", side_effect=AssertionError("asked")):
            for text in (DEEP.replace("fn helper", "// moved\nfn helper"), DEEP.replace("let kept", "let kept: bool"), DEEP):
                checked.clear()
                editor.step("change", "deep", text)
                self.assertTrue(editor.ask("definition", ("main", "ordered(mut"), {})[0])
                self.assertEqual(set(checked), {"deep.crk"})


if __name__ == "__main__":
    unittest.main()
