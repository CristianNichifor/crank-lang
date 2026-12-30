"""PR490: ModuleStore work that a cold request repeated per reached file or per call."""
from pathlib import Path
import random
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import RAW_POINTER_TYPES  # noqa: E402
from crank_lang.incremental import module_store  # noqa: E402
from crank_lang.incremental.module_store import ModuleStore, WholeProgram  # noqa: E402


def _warning(file): return SimpleNamespace(token=SimpleNamespace(file=file))


def _reference_warned(store, path, module):
    """The comprehension that _check held before: one scan of the warnings per reached file."""
    return {held: store.texts[held] for held in (path, *module.reach)
            if any(found.token.file == str(held) for found in module.warnings)}


class _Unread:
    """A reach that must not be walked."""
    def __iter__(self): raise AssertionError("reach walked for a module without warnings")


class WarnedFilesTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.store = ModuleStore(self.root / "main.crk")

    def project(self, count, seed):
        """A layered project: module n reaches some modules below it, dependencies first."""
        rng = random.Random(seed)
        paths = [self.root / f"pkg{n % 7}" / f"m{n}.crk" for n in range(count)]
        self.store.texts = {path: f"digest-{n}" for n, path in enumerate(paths)}
        reach = {}
        for n, path in enumerate(paths):
            below = rng.sample(paths[:n], rng.randint(0, min(n, 12)))
            reach[path] = tuple(dict.fromkeys(deep for direct in below for deep in (*reach[direct], direct)))
        return paths, reach, rng

    def test_matches_the_per_file_scan_on_synthetic_projects(self):
        for seed in range(6):
            paths, reach, rng = self.project(60, seed)
            outside = str(self.root / "elsewhere.crk")
            for path in paths:
                pool = [str(path), *map(str, reach[path]), outside, None]
                warnings = [_warning(rng.choice(pool)) for _ in range(rng.choice((0, 0, 1, 3, 9)))]
                module = SimpleNamespace(warnings=warnings, reach=reach[path])
                found = self.store._warned(path, module)
                expected = _reference_warned(self.store, path, module)
                self.assertEqual(found, expected)
                self.assertEqual(list(found), list(expected))  # CachedStore writes it in this order

    def test_own_file_and_repeated_warnings(self):
        paths, reach, _ = self.project(8, 1)
        path = paths[-1]
        module = SimpleNamespace(warnings=[_warning(str(path))] * 3, reach=reach[path])
        self.assertEqual(self.store._warned(path, module), {path: self.store.texts[path]})

    def test_a_module_without_warnings_does_not_walk_its_reach(self):
        path = self.root / "main.crk"
        self.store.texts = {path: "digest"}
        self.assertEqual(self.store._warned(path, SimpleNamespace(warnings=[], reach=_Unread())), {})

    def test_a_warning_in_a_file_that_was_not_read_is_still_a_fault(self):
        # The digest of every warned file is part of what keeps a module: no silent skip.
        path, gone = self.root / "main.crk", self.root / "gone.crk"
        self.store.texts = {path: "digest"}
        module = SimpleNamespace(warnings=[_warning(str(gone))], reach=(gone,))
        with self.assertRaises(KeyError): self.store._warned(path, module)
        with self.assertRaises(KeyError): _reference_warned(self.store, path, module)


class ForeignUsesTests(unittest.TestCase):
    def setUp(self):
        self.store = ModuleStore(Path(tempfile.gettempdir()) / "pr490-main.crk")
        self.path = self.store.entry
        self.store.sources = {}

    def refused(self, source, spellings=(), tasks=False):
        self.store.sources[self.path] = source
        self.store.texts = {self.path: source}
        self.store.tasks = {self.path} if tasks else set()
        try: self.store._check_foreign_uses(self.path, list(spellings))
        except WholeProgram as reason: return str(reason)
        return None

    def test_tables_hold_the_same_spellings(self):
        self.assertEqual(set(module_store._POINTER_WORDS), RAW_POINTER_TYPES | {"CFn", "NativeAllocator"})
        self.assertEqual(len(module_store._POINTER_WORDS), len(set(module_store._POINTER_WORDS)))
        self.assertEqual(module_store._POINTER_MODULES, {"base:ptr", "base:c"})

    def test_every_pointer_word_is_refused_as_a_whole_word_only(self):
        for word in sorted(RAW_POINTER_TYPES | {"CFn", "NativeAllocator"}):
            self.assertEqual(self.refused(f"value: {word} = other\n"), "C interface", word)
            self.assertIsNone(self.refused(f"value: {word}ish = x{word}\n"), word)

    def test_pointer_modules_and_tasks_are_refused(self):
        for name in ("base:ptr", "base:c"):
            self.assertEqual(self.refused("plain\n", [("local", None), (name, None)]), "C interface")
        self.assertIsNone(self.refused("plain\n", [("base:cleanup", None), ("local", None)]))
        self.assertEqual(self.refused("plain\n", tasks=True), "C interface")
        for form in ("spawn jobs, work()", "task_scope jobs = executor {}"):
            self.assertEqual(self.refused("task.check(cancel) " + form, tasks=True), "C interface")
        self.assertIsNone(self.refused("plain\n"))


if __name__ == "__main__":
    unittest.main()
