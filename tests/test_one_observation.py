"""One observation of the file system asks once for each file and folder, and keeps nothing for the next."""
from dataclasses import replace
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend import modules
from crank_lang.frontend.modules import BUNDLED_CORE, COMPILER_ENUMS, _COMPILER_ROOT, _BUNDLED_FOLDERS, is_below, module_stem
from crank_lang.incremental import semantic_dependencies as dep


def named(path):
    """_resolved_builtin_module_name by the paths themselves."""
    if path.parent == COMPILER_ENUMS: return f"compiler.{path.stem}"
    try: relative = path.relative_to(_COMPILER_ROOT)
    except ValueError: return None
    return ".".join([*relative.parts[:-1], module_stem(path)]) if relative.parts[0] in {"base", "core"} else None


class PathTests(unittest.TestCase):
    def test_a_path_is_below_exactly_its_parents(self):
        spellings = ["/", "/a", "/a/b", "/a/bc", "/a/b/c.crk", "/a/B/c.crk", "a", "a/b", "a/b/c", ".", "/b/a/b"]
        for kind in (PurePosixPath, Path):
            for path in map(kind, spellings):
                for folder in map(kind, spellings):
                    self.assertEqual(is_below(path, folder), folder in path.parents, (path, folder))
        self.assertFalse(is_below(Path("/a/bc"), Path("/a/b")))
        with patch.object(modules, "_CASELESS", True):
            windows = [PureWindowsPath(name) for name in ("C:/a", "c:/A/b", "C:/a/b/c", "D:/a/b", "C:/ab")]
            for path in windows:
                for folder in windows: self.assertEqual(is_below(path, folder), folder in path.parents, (path, folder))

    def test_a_shipped_module_keeps_its_name(self):
        paths = [*sorted(BUNDLED_CORE.rglob("*.crk")), *sorted((_COMPILER_ROOT / "base").rglob("*.crk")), COMPILER_ENUMS / "any.crk",
                 _COMPILER_ROOT / "main.crk", _COMPILER_ROOT.parent / "core/text.crk", _COMPILER_ROOT / "examples/x.crk", Path("/x.crk")]
        self.assertGreater(len(paths), 20)
        for path in paths:
            self.assertEqual(modules._resolved_builtin_module_name(path), named(path), path)
            self.assertEqual(modules.in_bundled_folder(path), not _BUNDLED_FOLDERS.isdisjoint(path.parents), path)
            self.assertEqual(modules.bundled_core(path), BUNDLED_CORE in path.parents, path)


class ObservationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry = self.root / "app/main.crk"
        self.write("app/main.crk", "import left.{one}\nimport right.{two}\nfn main() -> i32 { return one() + two() }")
        self.write("app/left.crk", "import low.{base}\npub fn one() -> i32 { return base() }")
        self.write("app/right.crk", "import low.{base}\npub fn two() -> i32 { return base() + 1 }")
        self.write("app/low.crk", "pub fn base() -> i32 { return 1 }")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)

    def test_one_identity_lists_a_folder_once_and_the_next_lists_it_again(self):
        listed, real = [], os.listdir

        def listing(folder):
            listed.append(str(folder))
            return real(folder)
        with patch.object(os, "listdir", listing):
            first = dep._permissions_identity(str(self.entry))
            self.assertEqual(listed.count(str(self.entry.parent)), 1)
            self.assertEqual(len(set(listed)), len(listed))
            # The control: a table that outlived the observation would hide this file.
            self.write("app/crank.toml", '[package]\nname = "app"\n')
            second = dep._permissions_identity(str(self.entry))
            self.assertEqual(listed.count(str(self.entry.parent)), 2)
        self.assertNotEqual(first, second)

    def load(self):
        loader = dep._RecordingLoader()
        loader.load(self.entry)
        return loader

    def manifest(self, loader):
        return dep._manifest_for_loader(loader, str(self.entry), str(self.entry), None, _check_compiler=False)

    def test_every_edge_names_the_file_that_was_read(self):
        os.symlink(self.root / "app/low.crk", self.root / "app/link.crk")
        self.write("app/right.crk", "import link.{base}\npub fn two() -> i32 { return base() + 1 }")
        loader = self.load()
        self.assertGreaterEqual(len(loader.import_edges), 4)
        for edge in loader.import_edges:
            self.assertEqual(edge.resolved_path, str(Path(edge.requested_path).resolve()))
            self.assertIn(edge.resolved_path, loader.sources)
        self.assertEqual([Path(e.resolved_path).name for e in loader.import_edges if e.requested_path.endswith("link.crk")], ["low.crk"])

    def test_a_path_that_two_modules_import_is_resolved_once_and_still_checked(self):
        os.rename(self.root / "app/low.crk", self.root / "app/first.crk")
        self.write("app/second.crk", (self.root / "app/first.crk").read_text())
        os.symlink("first.crk", self.root / "app/low.crk")
        loader = self.load()
        self.assertEqual(sum(edge.requested_path.endswith("low.crk") for edge in loader.import_edges), 2)
        resolved, real = [], Path.resolve

        def resolving(path, *args, **options):
            resolved.append(path.name)
            return real(path, *args, **options)
        with patch.object(Path, "resolve", resolving):
            manifest = self.manifest(loader)
            self.assertEqual(len(manifest.imports), len(loader.import_edges))
            self.assertEqual(resolved.count("low.crk"), 1)
            resolved.clear()
            self.assertTrue(dep.manifest_still_holds(manifest, str(self.entry)))
            self.assertEqual(resolved.count("low.crk"), 1)
        conflict = replace(manifest.imports[0], resolved_path=str(self.entry))
        self.assertFalse(dep.manifest_still_holds(
            replace(manifest, imports=(*manifest.imports, conflict)), str(self.entry)))
        # Equal bytes at another place: only the resolution tells.
        os.remove(self.root / "app/low.crk")
        os.symlink("second.crk", self.root / "app/low.crk")
        self.assertFalse(dep.manifest_still_holds(manifest, str(self.entry)))
        with self.assertRaisesRegex(dep.DependencyChanged, "Import path changed"): self.manifest(loader)

    def test_positive_probe_reuses_only_the_path_object_inside_one_observation(self):
        loader = self.load()
        leaf = self.root / "app/low.crk"
        with patch.object(dep, "Path", wraps=Path) as construct:
            def leaf_paths():
                return sum(call.args == (str(leaf),) for call in construct.call_args_list)

            manifest = self.manifest(loader)
            self.assertEqual(leaf_paths(), 1)
            self.assertTrue(dep.manifest_still_holds(manifest, str(self.entry)))
            self.assertEqual(leaf_paths(), 2)
            leaf.write_text(leaf.read_text().replace("return 1", "return 2"))
            self.assertFalse(dep.manifest_still_holds(manifest, str(self.entry)))
            self.assertEqual(leaf_paths(), 3)

    def test_duplicate_negative_probes_are_observed_once_per_check(self):
        loader = self.load()
        path = self.entry.parent / "missing.crk"
        absent = dep.ResolutionProbe(str(path), False)
        loader.resolution_probes.extend([absent] * 64)
        real, observed = Path.is_file, []

        def observe(candidate):
            if candidate == path:
                observed.append(candidate)
            return real(candidate)

        with patch.object(Path, "is_file", observe):
            manifest = self.manifest(loader)
            self.assertEqual(manifest.resolution_probes.count(absent), 64)
            self.assertEqual(len(observed), 1)
            self.assertTrue(dep.manifest_still_holds(manifest, str(self.entry)))
            self.assertEqual(len(observed), 2)
        conflict = replace(absent, is_file=True)
        self.assertFalse(dep.manifest_still_holds(
            replace(manifest, resolution_probes=(absent, conflict)), str(self.entry)))
        path.touch()
        self.assertFalse(dep.manifest_still_holds(manifest, str(self.entry)))


if __name__ == "__main__":
    unittest.main()
