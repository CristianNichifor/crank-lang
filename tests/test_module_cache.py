"""crank check --cache: the answers of the ordinary check, from files that another process wrote."""
from pathlib import Path
import hashlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import crank  # noqa: E402
from crank_lang.frontend.frontend import _ERROR_INCLUDE_PARSED, _ERROR_TEXT_PARSED, _TASK_FORMS_PARSED  # noqa: E402
from crank_lang.incremental import module_cache, module_store  # noqa: E402
from crank_lang.incremental.module_cache import CachedStore, differences  # noqa: E402
import test_module_store  # noqa: E402
from test_module_store import DEEP, MAIN, MIDDLE, shown, whole  # noqa: E402


def setUpModule():
    """The key of these tests is not the one of the user who runs them."""
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    patched = patch.dict(os.environ, {"XDG_CACHE_HOME": home.name})
    patched.start()
    unittest.addModuleCleanup(patched.stop)


class NewProcess:
    """Each check starts from the files alone, as a command does."""

    def __init__(self, entry, compare=True):
        self.entry, self.compare = entry, compare

    @staticmethod
    def forget():
        for flag in (_TASK_FORMS_PARSED, _ERROR_TEXT_PARSED, _ERROR_INCLUDE_PARSED): flag[0] = False

    def check(self):
        self.forget()
        store = CachedStore(self.entry)
        found = store.check()
        store.save()
        if self.compare and found.whole is None:
            wrong = list(differences(self.opened()))
            assert not wrong, wrong
        return found

    def check_modules(self):
        """Check edits against the saved modules without whole-program fallback."""
        self.forget()
        return CachedStore(self.entry).check_modules()

    def opened(self):
        """The store as the files give it, checked but for what is in them."""
        store = CachedStore(self.entry)
        store.check_modules()
        assert store.rechecked == [], store.rechecked
        return store


class CachedEditTests(test_module_store.ModuleStoreTests):
    """The edits of test_module_store.py, with a new process for each check."""
    test_a_table_of_permissions_gives_the_verdict_of_the_whole_program = None
    test_a_unit_holds_no_body_of_another_module = None
    test_interfaces_are_those_of_the_whole_program = None

    def setUp(self):
        super().setUp()
        self.store = NewProcess(self.folder / "main.crk")


class CacheTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        for name, text in (("deep", DEEP), ("middle", MIDDLE), ("main", MAIN)): (self.folder / f"{name}.crk").write_text(text)
        self.entry = self.folder / "main.crk"

    def check(self):
        store = CachedStore(self.entry)
        found = store.check()
        store.save()
        self.assertEqual(shown(found.diagnostics), whole(self.entry))
        self.assertIsNone(found.whole)
        return len(found.modules)

    def files(self):
        return sorted(self.folder.glob(".crank-cache/check-*/*"))

    def test_only_an_edited_module_is_parsed(self):
        real, parsed = module_store._parse_module, []

        def parse(path, source):
            parsed.append(path.stem)
            return real(path, source)
        self.check()
        with patch.object(module_store, "_parse_module", parse):
            for old, new, expected in (("", "", []), ("return a }", "let r = a return r }", ["deep"]),
                                       ("x: i32) -> i32 { return x }", "x: i64) -> i32 { return x as i32 }", ["deep", "main"])):
                parsed.clear()
                (self.folder / "deep.crk").write_text(DEEP.replace(old, new, 1))
                store = CachedStore(self.entry)
                self.assertIsNone(store.check().whole)
                store.save()
                self.assertEqual(sorted(set(parsed)), expected)

    def test_a_damaged_file_is_a_miss(self):
        every = self.check()
        for index, path in enumerate(self.files()):
            for damage in ("gone", "cut", "altered", "swapped"):
                with self.subTest(path.name[:12], damage=damage):
                    kept = path.read_bytes()
                    if damage == "gone": path.unlink()
                    elif damage == "cut": path.write_bytes(kept[:len(kept) // 2])
                    elif damage == "altered": path.write_bytes(kept.replace(b"i32", b"i64", 1) if b"i32" in kept else kept[:-1] + b" ")
                    else: path.write_bytes(self.files()[index - 1].read_bytes())
                    # An edit of the module that all others use makes the check read their files.
                    (self.folder / "main.crk").write_text(f"// {index} {damage}\n" + MAIN)
                    self.assertIn(self.check(), {1, every})
                    self.assertEqual(self.check(), 0)

    def test_interrupted_index_write_leaves_the_previous_index_usable(self):
        self.check()
        deep = self.folder / "deep.crk"
        store = CachedStore(self.entry)
        index = store.folder / "index.json"
        published = index.read_bytes()
        deep.write_text(DEEP.replace("return x }", "return x + 1 }"))
        self.assertIsNone(store.check().whole)

        replace = os.replace

        def interrupt(staged, destination):
            if destination == index:
                self.assertEqual(index.read_bytes(), published)
                self.assertTrue(Path(staged).read_bytes())
                raise KeyboardInterrupt
            replace(staged, destination)

        with patch.object(module_cache.os, "replace", interrupt), self.assertRaises(KeyboardInterrupt):
            store.save()
        self.assertEqual(index.read_bytes(), published)
        self.assertTrue(all(path.suffix == ".json" for path in store.folder.iterdir()))

        deep.write_text(DEEP.replace("return x }", "return true }"))
        broken = CachedStore(self.entry).check()
        self.assertEqual(broken.whole, "E103")
        self.assertEqual(shown(broken.diagnostics), whole(self.entry))

        deep.write_text(DEEP)
        self.assertEqual(self.check(), 0)
        # An edited importer needs the interface of the file that the old index named.
        identity = CachedStore(self.entry).modules[deep].identity
        (store.folder / f"{identity}.json").unlink()
        self.entry.write_text(MAIN.replace("note(1)", "note(2)"))
        self.assertGreater(self.check(), 1)
        self.assertEqual(self.check(), 0)

    def test_a_forged_index_is_a_miss(self):
        """A cache that came with a project says that an edited module was checked: only the key of the user seals an index."""
        good = "pub fn pick(a: []u8, b: []u8) -> []u8 { return a }\n"
        bad = good.replace("return a", "return b")
        (self.folder / "deep.crk").write_text(good)
        (self.folder / "main.crk").write_text("import deep.{pick}\nfn first(a: []u8) -> []u8 { let own = [2]u8 { 1, 2 } return pick(a, own[0..]) }\n"
                                              "fn main() { let z = [2]u8 { 5, 6 } print(first(z[0..])[0]) }\n")
        self.assertEqual(self.check(), 2)
        index = next(path for path in self.files() if path.name == "index.json")
        body = json.loads(index.read_bytes().partition(b"\n")[2])
        record = body["modules"][str(body["files"].index(str(self.folder / "deep.crk")))]
        self.assertEqual(record["source"], hashlib.sha256(good.encode()).hexdigest())
        record["source"] = hashlib.sha256(bad.encode()).hexdigest()
        forged = json.dumps(body, separators=(",", ":")).encode()
        (self.folder / "deep.crk").write_text(bad)
        rejected = whole(self.entry)
        self.assertTrue(rejected)
        for name, seal in (("digest", hashlib.sha256(forged).hexdigest()), ("another key", module_cache.seal(b"k" * 32, forged).decode())):
            with self.subTest(name):
                index.write_bytes(seal.encode() + b"\n" + forged)
                store = CachedStore(self.entry)
                self.assertEqual(shown(store.check().diagnostics), rejected)

    def test_the_key_is_private_and_made_once(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"XDG_CACHE_HOME": home}):
            key = module_cache.cache_key()
            path = Path(home) / "crank" / "cache-key"
            self.assertEqual((len(key), path.stat().st_mode & 0o777, module_cache.cache_key()), (32, 0o600, key))
            every = self.check()
            self.assertTrue(every)
            self.assertEqual(self.check(), 0)
        # Under another key the files of the first are a miss.
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"XDG_CACHE_HOME": home}): self.assertEqual(self.check(), every)

    def test_another_compiler_is_a_miss(self):
        every = self.check()
        with patch.object(module_cache, "compiler_digest", lambda: "another"): self.assertEqual(self.check(), every)
        self.assertEqual(self.check(), every)

    def test_files_that_nothing_needs_are_deleted(self):
        self.check()
        count = len(self.files())
        for number in range(4):
            (self.folder / "deep.crk").write_text(f"// {number}\n" + DEEP)
            self.check()
        self.assertEqual(len(self.files()), count)

    def test_a_module_that_is_no_longer_imported_leaves_no_file(self):
        self.check()
        count = len(self.files())
        self.entry.write_text("fn main() { print(1) }\n")
        self.check()
        self.assertLess(len(self.files()), count)
        kept = {path.name for path in self.files()}
        self.assertEqual(self.check(), 0)
        self.assertEqual({path.name for path in self.files()}, kept)

    def test_two_checks_at_once(self):
        self.check()
        first, second = CachedStore(self.entry), CachedStore(self.entry)
        (self.folder / "deep.crk").write_text("// moved\n" + DEEP.replace("return x }", "print(x) return x }"))
        self.assertIsNone(first.check().whole)
        first.save()  # deletes the files that second has not read yet
        self.assertIsNone(second.check().whole)
        second.save()
        self.assertEqual(self.check(), 0)

    def test_random_edits_of_an_application(self):
        # Line by line, so most edits also break something in the middle of real code.
        folder = self.folder / "graph"
        shutil.copytree(ROOT / "applications/graph_analyzer", folder)
        sources = {path: path.read_text() for path in sorted(folder.glob("*.crk"))}
        choice, store, accepted = random.Random(20261214), NewProcess(folder / "main.crk"), 0
        for step in range(40):
            path = choice.choice(list(sources))
            text = edited(path.read_text() if choice.random() < 0.5 else sources[path], choice) if choice.random() < 0.7 else sources[path]
            path.write_text(text)
            warnings = []
            with self.subTest(step=step, file=path.name):
                found, expected = store.check(), whole(folder / "main.crk", warnings)
                self.assertEqual(shown(found.diagnostics), expected)
                self.assertEqual(found.whole is not None, bool(expected), found.whole)
                if not expected: self.assertEqual(shown(found.warnings), warnings)
            accepted += not expected
        self.assertGreater(accepted, 10)


def edited(text, choice):
    """text with one small change that a person could have made."""
    lines = text.split("\n")
    starts = [index for index, line in enumerate(lines) if re.match(r"(pub )?fn .*\{$", line)]
    at, kind = choice.randrange(len(lines)), choice.randrange(8)
    if kind == 0: lines.insert(at, "// a comment")
    elif kind == 1: lines[at] = re.sub(r"\b\d+\b", lambda found: str(int(found[0]) + 1), lines[at], count=1)
    elif kind == 2 and starts: lines.insert(choice.choice(starts) + 1, "    print(1)")
    elif kind == 3 and starts: lines.insert(choice.choice(starts), f"fn unused_{at}() -> i32 {{ return {at} }}")
    elif kind == 4: lines[at] = lines[at].replace("pub ", "", 1)
    elif kind == 5: del lines[at]
    elif kind == 6: lines[at] = lines[at].replace("mut ", "", 1)
    else:
        calls = [(index, found) for index, line in enumerate(lines) for found in re.finditer(r"\((\w+), (\w+)\)", line)]
        if calls:
            index, found = choice.choice(calls)
            lines[index] = lines[index][:found.start()] + f"({found[2]}, {found[1]})" + lines[index][found.end():]
    return "\n".join(lines)


class CommandTests(unittest.TestCase):
    def test_the_command_answers_as_without_a_cache(self):
        with tempfile.TemporaryDirectory() as name:
            entry = Path(name) / "main.crk"
            def crank(*options):
                done = subprocess.run([sys.executable, ROOT / "crank", "check", *options, entry], capture_output=True, text=True, timeout=120)
                return done.returncode, done.stdout, re.sub(r"\[[\d.]+ ms", "[ms", done.stderr)
            for source in ("fn main() { unsafe { print(1) } }\n", "fn main() { print(missing) }\n", 'extern "C" fn c_work() -> i32;\nfn main() { }\n',
                           "fn main() { let x: i32 = 1 }\n", "fn main( {\n"):
                with self.subTest(source):
                    entry.write_text(source)
                    expected = crank()
                    for options in (("--cache", "on"), ("--cache", "on"), ("--cache", "verify")): self.assertEqual(crank(*options), expected, options)
            self.assertEqual((Path(name) / ".crank-cache/.gitignore").read_text(), "*\n")

    def json_check(self, entry, *options):
        done = subprocess.run([sys.executable, ROOT / "crank", "check", *options, "--json", entry], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.stderr, "")
        found = json.loads(done.stdout)  # one object and nothing else
        self.assertGreaterEqual(found.pop("milliseconds"), 0)
        return done.returncode, list(found), found

    def test_the_time_is_that_of_the_whole_command(self):
        from crank_lang.frontend import modules

        def late(real):
            def call(*words, **options):
                time.sleep(0.3)
                return real(*words, **options)
            return call
        with tempfile.TemporaryDirectory() as name:
            entry = Path(name) / "main.crk"
            for source in ("fn main() { print(1) }\n", "fn main() { print(missing) }\n", "fn main( {\n"):
                entry.write_text(source)
                for options in ((), ("--strict-unsafe",), ("--cache", "on")):
                    with self.subTest(source, options=options), patch.object(modules, "_compile_path_owned", late(modules._compile_path_owned)), \
                            patch.object(crank, "compile_path", late(crank.compile_path)), \
                            patch.object(module_cache, "check_cached", late(module_cache.check_cached)):
                        with redirect_stdout(io.StringIO()) as output: crank.main(["check", *options, "--json", str(entry)])
                        self.assertGreaterEqual(json.loads(output.getvalue())["milliseconds"], 300)
                        if source == "fn main( {\n": continue  # refused before a result: the text form has no time
                        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors: crank.main(["check", *options, str(entry)])
                        self.assertGreaterEqual(float(re.search(r"\[([\d.]+) ms", errors.getvalue())[1]), 300)

    def test_json_answers_as_without_a_cache_but_for_functions(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name).resolve()
            entry = folder / "main.crk"
            for module, text in (("deep", DEEP), ("middle", MIDDLE), ("main", MAIN)): (folder / f"{module}.crk").write_text(text)
            for title, module, text in (
                    ("as written", "main", MAIN), ("a comment", "deep", "// edited\n" + DEEP),
                    ("a warning", "main", MAIN + "\nfn spare() { let x: i32 = 1 }\n"),
                    ("a fault in an import", "deep", DEEP + "\nfn broken() -> i32 { return missing }\n"),
                    ("mended", "deep", DEEP), ("a parse fault", "main", "fn main( {\n"), ("mended", "main", MAIN),
                    ("checked whole", "main", MAIN + '\nextern "C" fn c_work() -> i32;\n')):
                (folder / f"{module}.crk").write_text(text)
                status, keys, expected = self.json_check(entry)
                self.assertIsInstance(expected["functions"], list)
                for options in (("--cache", "on"), ("--cache", "on", "--check-items")):
                    with self.subTest(title, options=options):
                        found_status, found_keys, found = self.json_check(entry, *options)
                        self.assertIsNone(found["functions"])
                        if "--check-items" in options: found.pop("item_diagnostics", None)
                        else: self.assertEqual(found_keys, keys)
                        self.assertEqual((found_status, {**found, "functions": expected["functions"]}), (status, expected))
                with self.subTest(title, options="verify"):
                    self.assertEqual(self.json_check(entry, "--cache", "verify"), (status, keys, expected))

    def test_json_does_not_check_an_unchanged_program_again(self):
        import crank
        with tempfile.TemporaryDirectory() as name:
            for module, text in (("deep", DEEP), ("middle", MIDDLE), ("main", MAIN)): (Path(name) / f"{module}.crk").write_text(text)
            entry = Path(name).resolve() / "main.crk"
            self.assertEqual(self.json_check(entry, "--cache", "on")[0], 0)
            with patch.object(crank, "evaluate", side_effect=AssertionError("checked whole")), \
                    patch.object(sys, "argv", ["crank", "check", str(entry), "--cache", "on", "--json"]), \
                    patch("sys.stdout", new_callable=io.StringIO) as printed:
                self.assertEqual(crank.main(), 0)
            self.assertTrue(json.loads(printed.getvalue())["ok"])

    def test_verify_names_a_wrong_fact(self):
        with tempfile.TemporaryDirectory() as name:
            for module, text in (("deep", DEEP), ("middle", MIDDLE), ("main", MAIN)): (Path(name) / f"{module}.crk").write_text(text)
            entry = Path(name).resolve() / "main.crk"
            real = module_cache.StoredModule.facts_of
            store = CachedStore(entry)
            store.check_modules()
            store.save()
            stored = CachedStore(entry)
            stored.check_modules()
            with patch.object(module_cache.StoredModule, "facts_of", lambda module, item: {**real(module, item), **({"borrow": None} if item.endswith("__pick") else {})}):
                self.assertEqual([(path.stem, item, group) for path, item, group in differences(stored)], [("deep", "pick", "borrow")])


if __name__ == "__main__":
    unittest.main()
