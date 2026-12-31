"""Work and ordering invariants for the offline collection graph."""
from pathlib import Path, PureWindowsPath
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend import modules, permissions
from crank_lang.frontend import collection_graph as graph


class CollectionGraphScaleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def manifest(self, directory, **entries):
        folder = self.root / directory
        folder.mkdir(exist_ok=True)
        lines = ["[collections]", *(f"{name} = '{path}'" for name, path in entries.items())]
        (folder / "crank.toml").write_bytes(("\r\n".join(lines) + "\r\n").encode())
        return folder

    def test_clean_walk_expands_no_chains_even_for_cycle_edges(self):
        app = self.manifest("app", n0="../n0")
        for i in range(32):
            link = f"n{(i + 1) % 32}"
            self.manifest(f"n{i}", **{link: f"../{link}"})
        with patch.object(graph._Origins, "__getitem__", side_effect=AssertionError("eager chain")):
            result = graph.collection_graph(app)
            self.assertTrue(result.ok)
            self.assertEqual(graph.validated_union(result), result.roots)
            self.assertIn("n31", result.origins)
            self.assertEqual(list(result.origins), sorted(result.roots))
            self.assertEqual(result.edges[-1], ("n31", "n0"))
            self.assertEqual(result, graph.collection_graph(app))
        chain = result.origins["n31"]
        self.assertIsInstance(chain, tuple)
        self.assertEqual([step.name for step in chain], [f"n{i}" for i in range(32)])
        self.assertEqual(chain[:-1], result.origins["n30"])
        with self.assertRaises(KeyError):
            result.origins["project"]

    def test_many_missing_directories_validate_once_and_keep_native_absolute_path(self):
        local = self.root / "folder with spaces"
        local.mkdir()
        entries = {f"x{i:02}": f"../missing{i}" for i in reversed(range(32))}
        app = self.manifest("app", kept=local, **entries)
        with patch.object(modules, "_checked_collection_table", wraps=modules._checked_collection_table) as check:
            result = graph.collection_graph(app)
        self.assertEqual(check.call_count, 1)
        self.assertEqual(result.roots, {"kept": local})
        self.assertEqual([issue.name for issue in result.missing], sorted(entries))
        self.assertEqual(result.missing[-1].chain, result.origins["x31"])

    def test_windows_drive_and_relative_paths_reach_validator_intact(self):
        config = PureWindowsPath("C:/app/crank.toml")
        raw = b"[collections]\r\nsdk = 'D:\\Shared SDK'\r\nlocal = 'libs\\a'\r\n"
        document = permissions.read_config(config, raw)
        with patch.object(permissions, "read_config", return_value=document), \
                patch.object(modules, "_checked_collection_table") as check:
            graph._table(config)
        self.assertEqual(check.call_args.args[0], {
            "local": PureWindowsPath("C:/app/libs/a"),
            "sdk": PureWindowsPath("D:/Shared SDK")})

    def test_shared_root_visited_once_and_repeated_losing_root_reported_once(self):
        app = self.manifest("app", c="../c", b="../b", a="../a")
        self.manifest("a", shared="../red")
        self.manifest("b", shared="../blue", alias="../red")
        self.manifest("c", shared="../blue")
        self.manifest("red", back="../app")
        self.manifest("blue", skipped="../missing")
        result = graph.collection_graph(app)
        self.assertEqual(result.edges, (
            ("project", "a"), ("project", "b"), ("project", "c"),
            ("a", "shared"), ("b", "alias"), ("b", "shared"), ("c", "shared"),
            ("shared", "back")))
        self.assertEqual(result.missing, ())
        [conflict] = result.conflicts
        self.assertEqual(conflict.chain, result.origins["shared"])
        self.assertEqual([step.name for step in conflict.other_chain], ["b", "shared"])
        self.assertEqual(result.origins["back"][:-1], conflict.chain)

    def test_duplicate_missing_root_is_a_table_error(self):
        app = self.manifest("app", b="../absent", a="../absent")
        with self.assertRaisesRegex(ValueError, "Collections a and b name the same directory"):
            graph.collection_graph(app)

    def test_invalid_path_choice_independent_of_manifest_order(self):
        for names in ("za", "az"):
            app = self.manifest("app", **dict.fromkeys(names, ""))
            with self.assertRaisesRegex(ValueError, "Collection a needs a local directory"):
                graph.collection_graph(app)
