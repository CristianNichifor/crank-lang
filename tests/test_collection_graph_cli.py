"""collection_graph traces [collections] tables through the crank.toml of each named root, and writes nothing."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.collection_graph import collection_graph


class CollectionGraphTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def project(self, name, **collections):
        """A folder with a crank.toml that maps each collection to a directory."""
        folder = self.root / name
        folder.mkdir(parents=True, exist_ok=True)
        table = "".join(f'{key} = "{value}"\n' for key, value in collections.items())
        (folder / "crank.toml").write_text(f'[package]\nname = "{name}"\n[collections]\n{table}')
        return folder

    def files(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in sorted(self.root.rglob("*")) if path.is_file()}

    def chain(self, steps):
        return [(step.config.parent.name, step.name, step.root.name) for step in steps]

    def test_cli_reports_both_origins_and_leaves_existing_lock_alone(self):
        import json
        import subprocess
        import sys
        app = self.project("app", a="../a", b="../b")
        self.project("a", shared="../red")
        self.project("b", shared="../blue")
        self.project("red")
        self.project("blue")
        (app / "crank.lock").write_text("unchanged")
        command = [sys.executable, Path(__file__).resolve().parents[1] / "crank", "lock", app, "--graph"]
        before = self.files()
        override = subprocess.run([*command, "--json", "--collection", "a=."],
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(override.returncode, 1, override.stderr)
        self.assertIn("--collection", json.loads(override.stdout)["diagnostics"][0])
        self.assertEqual(json.loads(override.stdout)["problems"][0]["kind"], "entry")
        failed = subprocess.run([*command, "--json"], capture_output=True, text=True, timeout=30)
        self.assertEqual(failed.returncode, 1, failed.stderr)
        report = json.loads(failed.stdout)
        self.assertFalse(report["ok"])
        self.assertIn("a -> shared", report["diagnostics"][0])
        self.assertIn("b -> shared", report["diagnostics"][0])
        [problem] = report["problems"]
        self.assertEqual(problem["kind"], "conflict")
        for key, owner, root in (("chain", "a", "red"), ("other_chain", "b", "blue")):
            self.assertEqual(problem[key], [
                {"manifest": str(app / "crank.toml"), "name": owner, "root": str(self.root / owner)},
                {"manifest": str(self.root / owner / "crank.toml"), "name": "shared",
                 "root": str(self.root / root)}])
        self.assertEqual(self.files(), before)
        self.project("b", shared="../red")
        before = self.files()
        ok = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("b -> shared", ok.stdout)
        self.assertEqual(self.files(), before)

    def test_json_problems_identify_the_manifest_to_edit(self):
        import json
        from contextlib import redirect_stdout
        from io import StringIO
        from crank_lang.tooling.collection_graph import graph_command
        app = self.project("app", a="../a", b="../b")
        a = self.project("a", absent="../absent")
        b = self.project("b", invalid="")
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(graph_command(app, as_json=True), 1)
        report = json.loads(output.getvalue())
        missing, invalid = report["problems"]
        self.assertEqual(missing["kind"], "missing")
        self.assertEqual(missing["chain"][-1]["manifest"], str(a / "crank.toml"))
        self.assertEqual(missing["chain"][-1]["root"], str(self.root / "absent"))
        self.assertEqual(invalid["kind"], "invalid")
        self.assertEqual(invalid["manifest"], str(b / "crank.toml"))
        self.assertEqual(invalid["chain"][-1]["name"], "b")
        self.assertIn(invalid["reason"], report["diagnostics"][1])

    def test_text_diagnostics_escape_manifest_control_characters(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from crank_lang.tooling.collection_graph import graph_command
        app = self.project("app", a="../a")
        self.project("a", **{'"bad\\nname"': ""})
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(graph_command(app), 1)
        self.assertIn(r"bad\nname", output.getvalue())

    def test_diamond_has_one_root_per_name_and_writes_nothing(self):
        app = self.project("app", a="../a", b="../b")
        self.project("a", shared="../shared")
        self.project("b", shared="../shared")
        self.project("shared")
        before = self.files()
        graph = collection_graph(app / "main.crk")
        self.assertEqual(self.files(), before)
        self.assertTrue(graph.ok)
        self.assertEqual(graph.config, app / "crank.toml")
        self.assertEqual(graph.project, app)
        self.assertEqual(graph.roots, {"a": self.root / "a", "b": self.root / "b", "shared": self.root / "shared"})
        self.assertEqual(list(graph.roots), ["a", "b", "shared"])
        self.assertEqual(self.chain(graph.origins["shared"]), [("app", "a", "a"), ("a", "shared", "shared")])
        self.assertEqual(graph.edges, (("project", "a"), ("project", "b"), ("a", "shared"), ("b", "shared")))
        # A project directory is an entry too.
        self.assertEqual(collection_graph(app), graph)

    def test_conflict_keeps_both_origin_chains(self):
        app = self.project("app", a="../a", b="../b")
        self.project("a", shared="../one")
        self.project("b", shared="../two")
        self.project("one", deep="../deep")
        self.project("two", lost="../nowhere")
        self.project("deep")
        graph = collection_graph(app)
        self.assertFalse(graph.ok)
        self.assertEqual(graph.roots["shared"], self.root / "one")
        [conflict] = graph.conflicts
        self.assertEqual((conflict.name, conflict.root, conflict.other_root),
                         ("shared", self.root / "one", self.root / "two"))
        self.assertEqual(self.chain(conflict.chain), [("app", "a", "a"), ("a", "shared", "one")])
        self.assertEqual(self.chain(conflict.other_chain), [("app", "b", "b"), ("b", "shared", "two")])
        # The canonical root is followed, the losing one is not.
        self.assertIn("deep", graph.roots)
        self.assertEqual(graph.missing, ())

    def test_entry_declaration_wins_over_a_dependency(self):
        app = self.project("app", a="../a", shared="../two")
        self.project("a", shared="../one")
        self.project("one")
        self.project("two")
        graph = collection_graph(app)
        self.assertEqual(graph.roots["shared"], self.root / "two")
        self.assertEqual(self.chain(graph.origins["shared"]), [("app", "shared", "two")])
        [conflict] = graph.conflicts
        self.assertEqual(self.chain(conflict.other_chain), [("app", "a", "a"), ("a", "shared", "one")])

    def test_missing_roots_are_collected_with_their_chain(self):
        app = self.project("app", a="../a", gone="../gone")
        self.project("a", lost="vendor/lost", kept="kept")
        (self.root / "a" / "kept").mkdir()
        graph = collection_graph(app)
        self.assertFalse(graph.ok)
        self.assertEqual(graph.roots, {"a": self.root / "a", "kept": self.root / "a" / "kept"})
        self.assertEqual([(found.name, found.root) for found in graph.missing],
                         [("gone", self.root / "gone"), ("lost", self.root / "a" / "vendor" / "lost")])
        self.assertEqual(self.chain(graph.missing[1].chain), [("app", "a", "a"), ("a", "lost", "lost")])
        self.assertEqual(self.chain(graph.origins["lost"]), self.chain(graph.missing[1].chain))
        # kept lies below a and has no crank.toml: a's manifest is not read again as its own.
        self.assertEqual(graph.edges.count(("kept", "kept")), 0)

    def test_cycles_end(self):
        app = self.project("app", a="../a")
        self.project("a", b="../b", me=".")
        self.project("b", a="../a", top="../app")
        graph = collection_graph(app)
        self.assertTrue(graph.ok)
        self.assertEqual(graph.roots, {"a": self.root / "a", "b": self.root / "b",
                                       "me": self.root / "a", "top": app})
        self.assertEqual(graph.edges, (("project", "a"), ("a", "b"), ("a", "me"), ("b", "a"), ("b", "top")))

    def test_long_chain_needs_no_recursion(self):
        depth = 1200  # deeper than the interpreter's recursion limit
        app = self.project("app", d0="../d0")
        for at in range(depth):
            self.project(f"d{at}", **({f"d{at + 1}": f"../d{at + 1}"} if at + 1 < depth else {}))
        graph = collection_graph(app)
        self.assertTrue(graph.ok)
        self.assertEqual(len(graph.roots), depth)
        self.assertEqual(len(graph.origins[f"d{depth - 1}"]), depth)

    def test_invalid_dependency_manifest_is_collected_and_the_entry_one_raises(self):
        app = self.project("app", a="../a", b="../b")
        self.project("a", core="lib")
        self.project("b")
        (self.root / "b" / "crank.toml").write_text("[collections\n")
        graph = collection_graph(app)
        self.assertEqual([(found.config.parent.name, self.chain(found.chain)) for found in graph.invalid],
                         [("a", [("app", "a", "a")]), ("b", [("app", "b", "b")])])
        self.assertIn("built in", graph.invalid[0].reason)
        self.assertEqual(graph.roots, {"a": self.root / "a", "b": self.root / "b"})
        (app / "crank.toml").write_text('[collections]\nproject = "."\n')
        with self.assertRaises(ValueError):
            collection_graph(app)

    def test_leaf_ignores_ancestor_faults_and_checks_its_own_manifest_each_walk(self):
        app = self.project("app", library="../vendor/lib")
        leaf = self.root / "vendor/lib"
        leaf.mkdir(parents=True)
        for name in ("crank.toml", "Crank.toml"):
            with self.subTest(name=name):
                parent = leaf.parent / name
                parent.mkdir()
                seen = {}
                self.assertTrue(collection_graph(app, seen).ok)
                local = leaf / name
                local.mkdir()
                [problem] = collection_graph(app, seen).invalid
                self.assertEqual(problem.config, leaf / "crank.toml")
                self.assertIn(str(local), problem.reason)
                local.rmdir()
                self.assertTrue(collection_graph(app, seen).ok)
                parent.rmdir()

    def test_no_manifest_is_an_empty_graph(self):
        (self.root / "bare").mkdir()
        graph = collection_graph(self.root / "bare" / "main.crk")
        self.assertTrue(graph.ok)
        self.assertEqual((graph.config, graph.project, graph.roots, graph.edges),
                         (None, self.root / "bare", {}, ()))


if __name__ == "__main__":
    unittest.main()
