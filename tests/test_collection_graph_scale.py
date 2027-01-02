"""Work and ordering invariants for the offline collection graph."""
import os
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

    def test_identical_manifests_share_parsing_but_every_path_and_read_is_live(self):
        names = [f"carrier{i:02}" for i in range(64)]
        app = self.manifest("app", **{name: f"../{name}" for name in names})
        for name in names:
            self.manifest(name, tariff="../tariff")
        tariff = self.root / "tariff"
        tariff.mkdir()
        repeated = (self.root / names[0] / "crank.toml").read_bytes()
        with patch.object(permissions, "config_bytes", wraps=permissions.config_bytes) as read, \
                patch.object(permissions, "read_config", wraps=permissions.read_config) as parse, \
                patch.object(modules, "nearest_config", wraps=modules.nearest_config) as nearest:
            for walk in (1, 2):
                result = graph.collection_graph(app)
                self.assertTrue(result.ok)
                self.assertEqual(result.roots["tariff"], tariff)
                self.assertEqual(len(result.edges), 128)
                self.assertEqual(read.call_count, walk * 65)
                self.assertEqual(sum(call.args[1] == repeated for call in parse.call_args_list), walk)
                self.assertEqual(nearest.call_count, walk)
        # One owner changes while all its peers still have the original bytes.
        config = self.root / names[32] / "crank.toml"
        config.write_bytes(b"bad = [")
        self.assertEqual([item.config for item in graph.collection_graph(app).invalid], [config])
        config.write_bytes(repeated)
        self.assertEqual(graph.collection_graph(app), result)

    def test_identical_relative_declarations_still_conflict_across_owners(self):
        app = self.manifest("app", a="../a", b="../b")
        for name in ("a", "b"):
            (self.manifest(name, shared="local") / "local").mkdir()
        conflict, = graph.collection_graph(app).conflicts
        self.assertEqual(conflict.root, self.root / "a/local")
        self.assertEqual(conflict.other_root, self.root / "b/local")
        self.assertEqual(conflict.other_chain[-1].config, self.root / "b/crank.toml")

    @unittest.skipUnless(os.name == "posix", "POSIX sibling resolution")
    def test_sibling_target_resolves_once_but_every_edge_is_watched_and_retargeted(self):
        names = [f"carrier{i:02}" for i in range(64)]
        app = self.manifest("app", **{name: f"../{name}" for name in names})
        paths = [self.manifest(name, shared="../tariff") / "../tariff" for name in names]
        link = self.root / "tariff"
        observed, resolved, real = [], [], Path.resolve

        def resolve(path, *args, **kwargs):
            if path.name == "tariff": resolved.append(path)
            return real(path, *args, **kwargs)

        with patch.object(modules, "asked", observed.append), patch.object(Path, "resolve", resolve):
            for target in ("first", "second"):
                folder = self.root / target
                folder.mkdir()
                link.symlink_to(folder)
                result = graph.collection_graph(app)
                self.assertEqual(result.roots["shared"], folder)
                self.assertEqual(resolved, paths[:1])
                self.assertEqual([path for path in observed if path.name == "tariff"], paths)
                resolved.clear()
                observed.clear()
                link.unlink()
            self.assertEqual(graph.collection_graph(app).missing[0].root, link)

    @unittest.skipUnless(os.name == "posix", "POSIX sibling resolution")
    def test_wide_table_checks_only_final_component_for_plain_siblings(self):
        names = [f"carrier{i:02}" for i in range(64)]
        app = self.manifest("app", rates="../rates")
        rates = self.manifest("rates", **{name: f"../{name}" for name in names})
        for name in names:
            (self.root / name).mkdir()
        observed, resolved, real = [], [], Path.resolve

        def resolve(path, *args, **kwargs):
            if path.name in names: resolved.append(path)
            return real(path, *args, **kwargs)

        with patch.object(modules, "asked", observed.append), patch.object(Path, "resolve", resolve):
            first = graph.collection_graph(app)
            self.assertTrue(first.ok)
            self.assertEqual([first.roots[name] for name in names], [self.root / name for name in names])
            self.assertEqual(resolved, [])
            self.assertTrue(all(rates / ".." / name in observed for name in names))
            changed = self.root / names[32]
            changed.rmdir()
            target = self.root / "replacement"
            target.mkdir()
            changed.symlink_to(target)
            self.assertEqual(graph.collection_graph(app).roots[names[32]], target)
            self.assertEqual(resolved, [rates / ".." / names[32]])

    @unittest.skipUnless(os.name == "posix", "POSIX sibling resolution")
    def test_mixed_table_preserves_intervening_links_and_parent_steps(self):
        (self.root / "group").mkdir()
        app = self.manifest("app", rates="../group/rates")
        rates = self.manifest("group/rates", plain="../plain", nested="link/../nested", up="../..")
        (self.root / "group/plain").mkdir()
        (self.root / "nested").mkdir()
        target = self.root / "other"
        (target / "inner").mkdir(parents=True)
        (target / "nested").mkdir()
        (rates / "link").symlink_to(target / "inner")
        result = graph.collection_graph(app)
        self.assertEqual(result.roots["nested"], target / "nested")
        self.assertEqual(result.roots["up"], self.root)

    def test_sibling_targets_keep_their_distinct_parent_directories(self):
        app = self.manifest("app", a="../left/a", b="../right/b")
        for area, name in (("left", "a"), ("right", "b")):
            (self.root / area).mkdir()
            self.manifest(f"{area}/{name}", tariff="../tariff")
            (self.root / area / "tariff").mkdir()
        conflict, = graph.collection_graph(app).conflicts
        self.assertEqual(conflict.root, self.root / "left/tariff")
        self.assertEqual(conflict.other_root, self.root / "right/tariff")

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
