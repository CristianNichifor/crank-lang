"""Offline collection unions compared with the same project flattened by hand.

Only the test harness supplies indirect bindings via the existing flag hook.
Nothing opts the compiler or editor into reading nested manifests.
"""
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend import lockfile, modules
from crank_lang.frontend.frontend import Fault
from crank_lang.incremental.resolver_freshness import capture_resolution
from crank_lang.tooling.collection_graph import collection_graph, validated_union
from crank_lang.tooling.lsp_server import Server
from tools.checks.conformance import checked


TOKENS = 'tokens = "../tokens"\n'
TOKEN_SOURCE = 'pub fn value() -> i32 { return 7 }\n'
MAIN = ('import "parser:parse"\nimport "printer:show"\nimport "tokens:item"\n'
        'fn main() { assert(parse.number() + show.number() == 2 * item.value()) }\n')


class CollectionParityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(lockfile.set_unlocked, lockfile.unlocked())
        self.root = Path(temp.name).resolve()
        self.make_tree()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
        return path

    def make_tree(self, reverse=False):
        self.main = self.write("app/main.crk", MAIN)
        self.lock = self.main.with_name("crank.lock")
        names = ["parser", "printer"]
        if reverse:
            names.reverse()
        self.direct = "".join(f'{name} = "../{name}"\n' for name in names)
        for folder, file in (("parser", "parse"), ("printer", "show")):
            self.write(f"{folder}/crank.toml", '[collections]\n' + TOKENS)
            self.write(f"{folder}/{file}.crk",
                       'import "tokens:item"\npub fn number() -> i32 { return item.value() }\n')
        self.write("tokens/item.crk", TOKEN_SOURCE)
        self.write("parser/crank.lock", "nested lock is ignored\n")

    @contextmanager
    def project(self, indirect, *, grants="", package=""):
        self.write("app/crank.toml", '[package]\nname = "app"\n' + package +
                   '[collections]\n' + self.direct + ("" if indirect else TOKENS) +
                   '[permissions]\n' + grants)
        with patch.dict(modules._cli_collections, clear=True):
            if indirect:
                direct = modules.named_collections(self.main)
                roots = validated_union(collection_graph(self.main))
                modules.set_cli_collections([f"{name}={path}" for name, path in roots.items()
                                             if name not in direct])
            yield

    def pin(self, check=False, expected=0):
        lines = []
        status = lockfile.lock_command(self.main, check=check, out=lines.append)
        self.assertEqual(status, expected, lines)
        return self.lock.read_bytes()

    def error(self, code, operation=modules.compile_path):
        with self.assertRaises(Fault) as caught:
            operation(self.main)
        found = caught.exception.diagnostic
        self.assertEqual(found.code, code, found.message)
        return found.message, found.token.file, found.token.line

    def editor(self):
        server = Server(BytesIO())
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": self.main.as_uri(), "text": self.main.read_text()}}})
        return [(d.code, d.message, d.token.file, d.token.line)
                for group in server.analyses[str(self.main)].grouped.values() for d in group]

    def warm_session(self, mode):
        repo = Path(__file__).resolve().parents[1]
        run = subprocess.run([sys.executable, "-I", "-S", repo / "crank_lang/incremental/compiler_bootstrap.py",
                              repo / "tests/support/collection-graph-session.py", self.root, mode],
                             timeout=120, text=True, capture_output=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_warm_session_tracks_leaf_add_move_remove_and_failed_changes(self):
        self.warm_session("interpreter")

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs Clang and Node")
    def test_relocated_warm_ir_executes_like_flattened_on_all_backends(self):
        self.warm_session("compiled")

    def test_diamond_imports_relocation_and_lock_bytes(self):
        pins = None
        for reverse in (False, True):
            if reverse:
                self.root = self.root / "relocated tree"
                self.make_tree(reverse=True)
            with self.project(False):
                explicit = self.pin()
                if pins is not None:
                    self.assertEqual(pins, explicit)
                pins = explicit
                self.assertEqual(list(lockfile.read_lock(self.lock)), ["parser", "printer", "tokens"])
                explicit_ir = checked(self.main).dump()
                reference = capture_resolution(self.main)
                self.assertEqual(len(reference.sources), 4)
                self.assertEqual(sum(i.module == "tokens:item" for i in reference.imports), 3)
                self.assertEqual(self.editor(), [])
            self.lock.unlink()
            with self.project(True):
                self.assertEqual(self.pin(), pins)
                self.assertEqual(self.pin(check=True), pins)
                self.assertEqual(capture_resolution(self.main), reference)
                self.assertEqual(checked(self.main).dump(), explicit_ir)
                self.assertEqual(self.editor(), [])
            # Removing the fixture's bindings must restore direct-only behavior.
            self.error("E291", capture_resolution)

    def test_entry_controls_output_even_when_dependency_grants_it(self):
        self.write("tokens/crank.toml", '[permissions]\nproject = ["output"]\n')
        self.write("tokens/item.crk", 'pub fn value() -> i32 {\nprint(7)\nreturn 7\n}\n')
        callers = 'project = ["output"]\nparser = ["output"]\nprinter = ["output"]\n'
        for grants, expected in (("", ["E410"]), ('tokens = ["output"]\n', [])):
            diagnostics = []
            for indirect in (False, True):
                with self.project(indirect, grants=callers + grants):
                    self.pin()
                    diagnostics.append(self.editor())
                    self.assertEqual([d[0] for d in diagnostics[-1]], expected, diagnostics)
            self.assertEqual(*diagnostics)

    def test_edited_pin_differs_on_import_and_unused_file_only_on_full_check(self):
        with self.project(False):
            pins = self.pin()
        self.write("tokens/idle.crk", TOKEN_SOURCE)
        errors = []
        for indirect in (False, True):
            with self.project(indirect):
                self.write("tokens/item.crk", TOKEN_SOURCE)
                modules.compile_path(self.main)
                self.assertEqual(self.pin(check=True, expected=1), pins)
                self.write("tokens/item.crk", TOKEN_SOURCE.replace("7", "8"))
                errors.append((self.error("E802"), self.editor()))
                self.assertEqual([d[0] for d in errors[-1][1]], ["E802"])
                self.assertEqual(self.lock.read_bytes(), pins)
        self.assertEqual(*errors)

    def test_nested_c_approval_cannot_authorize_the_entry_even_unlocked(self):
        self.write("parser/crank.toml", '[package]\nallow-c = ["tokens"]\n[collections]\n' + TOKENS)
        self.write("tokens/c-inputs.toml", '[[system]]\nname = "example"\nsoname = ["libexample.so.1"]\n'
                   'version = "1"\nlicense = "MIT"\n')
        for unlocked in (False, True):
            lockfile.set_unlocked(unlocked)
            errors = []
            for indirect in (False, True):
                with self.project(indirect, grants='tokens = ["extern"]\n'):
                    self.pin()
                    errors.append(self.error("E805"))
                    self.assertIn("allow-c", errors[-1][0])
                with self.project(indirect, grants='tokens = ["extern"]\n', package='allow-c = ["tokens"]\n'):
                    modules.compile_path(self.main)
                    inputs = self.root / "tokens/c-inputs.toml"
                    before = inputs.read_bytes()
                    inputs.write_bytes(before + b"# changed\n")
                    self.assertIn("c-inputs.toml", self.error("E802")[0])
                    inputs.write_bytes(before)
            self.assertEqual(*errors)

    def test_manifest_cycle_is_legal_and_source_cycle_is_not(self):
        self.write("tokens/crank.toml", '[collections]\nparser = "../parser"\nback = "../app"\n')
        # One explicit name for the implicit project root is legal.
        self.direct += 'back = "."\n'
        failures = []
        for indirect in (False, True):
            with self.project(indirect):
                self.write("tokens/item.crk", TOKEN_SOURCE)
                self.pin()
                modules.compile_path(self.main)
                self.write("tokens/item.crk", 'import "parser:parse"\n' + TOKEN_SOURCE)
                self.pin()
                errors = [self.error("E201", op) for op in (modules.compile_path, capture_resolution)]
                self.assertEqual(*errors)
                failures.append(errors)
        self.assertEqual(*failures)

    def test_workspace_members_bind_the_same_name_independently(self):
        self.write("crank.toml", '[workspace]\nmembers = ["app", "other"]\n')
        other = self.write("other/main.crk", 'import "lexer:read"\nfn main() { assert(read.number() == 9) }\n')
        self.write("other/crank.toml", '[collections]\nlexer = "../lexer"\n[permissions]\n')
        self.write("lexer/crank.toml", '[collections]\ntokens = "../v2"\n')
        self.write("lexer/read.crk", 'import "tokens:item"\npub fn number() -> i32 { return item.value() }\n')
        self.write("v2/item.crk", TOKEN_SOURCE.replace("7", "9"))
        with self.project(True):
            pins = self.pin()
            self.assertEqual(modules.named_collections(self.main)["tokens"], self.root / "tokens")
            roots = validated_union(collection_graph(other))
            self.assertEqual(roots["tokens"], self.root / "v2")
            with patch.dict(modules._cli_collections, clear=True):
                modules.set_cli_collections([f"tokens={roots['tokens']}"])
                self.assertEqual(lockfile.lock_command(other, out=lambda _: None), 0)
                checked(other)
                other_pins = lockfile.read_lock(other.with_name("crank.lock"))
                self.assertNotEqual(other_pins["tokens"]["tree"], lockfile.read_lock(self.lock)["tokens"]["tree"])
            self.assertEqual(self.pin(check=True), pins)
            checked(self.main)

    def test_bad_union_preserves_lock_and_identifies_indirect_origins(self):
        with self.project(True):
            pins = self.pin()
        self.write("v2/item.crk", TOKEN_SOURCE)
        for line, second in (('tokens = "../v2"\n', "tokens"), ('alias = "../tokens"\n', "alias")):
            self.write("printer/crank.toml", "[collections]\n" + line)
            graph = collection_graph(self.main)
            self.assertEqual(graph.ok, second == "alias")
            with self.assertRaises(ValueError) as failed:
                validated_union(graph)
            message = str(failed.exception)
            self.assertIn("project -> parser -> tokens", message)
            self.assertIn(f"project -> printer -> {second}", message)
            self.assertIn(str(self.root / "tokens"), message)
            self.assertIn(str(self.root / ("v2" if second == "tokens" else "printer/crank.toml")), message)
            self.assertEqual(self.lock.read_bytes(), pins)

    def test_fresh_walk_rechecks_a_previously_absent_leaf_manifest(self):
        with self.project(True):
            pins = self.pin()
        self.write("tokens/crank.toml", '[collections]\nunused = "../missing"\n')
        with self.assertRaisesRegex(ValueError, "project -> parser -> tokens -> unused"):
            validated_union(collection_graph(self.main))
        self.assertEqual(self.lock.read_bytes(), pins)
