"""Common CLI paths should import only the stages they use."""
from pathlib import Path
import argparse
import json
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import runpy, sys
try:
    runpy.run_path('crank', run_name='__main__')
finally:
    print(*sorted(name for name in sys.modules if name.startswith('crank_lang.')), sep='\\n', file=sys.stderr)
"""

ALL_MODULES = PROBE.replace(" if name.startswith('crank_lang.')", "")


def described(parser):
    """What a parser accepts and prints, with the parsers of its subcommands."""
    rows = [parser.prog, parser.description, parser.allow_abbrev, parser.format_help()]
    for action in parser._actions:
        choices = action.choices
        if isinstance(action, argparse._SubParsersAction):
            choices = {name: described(child) for name, child in choices.items()}
        elif choices is not None:
            choices = list(choices)
        rows.append((type(action).__name__, action.option_strings, action.dest, action.nargs, action.const,
                     action.default, action.type, choices, action.required, action.help, action.metavar))
    rows.append([[action.dest for action in group._group_actions] + [group.required]
                 for group in parser._mutually_exclusive_groups])
    return rows


def commands(parser):
    return next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction)).choices


class OneCommandParserTests(unittest.TestCase):
    """A command line that names a command builds that parser alone; it must be the same parser."""
    def test_each_command_alone_equals_its_parser_among_all(self):
        import crank
        every = commands(crank.command_parser()[0])
        self.assertGreater(len(every), 30)
        for name, expected in every.items():
            with self.subTest(command=name):
                alone = commands(crank.command_parser(name)[0])
                self.assertEqual(list(alone), [name])
                self.assertEqual(described(alone[name]), described(expected))

    def test_a_word_that_names_no_command_gets_every_command(self):
        import crank
        every = list(commands(crank.command_parser()[0]))
        for word in ("chekc", "", "Check"):
            with self.subTest(word=word):
                self.assertEqual(list(commands(crank.command_parser(word)[0])), every)

    def test_the_parsers_that_handlers_use_are_the_real_ones(self):
        import crank
        for name, place in (("run-wasi-filter", 1), ("fuzz", 2)):
            with self.subTest(command=name):
                result = crank.command_parser(name)
                self.assertIs(result[place], commands(result[0])[name])
        self.assertEqual(crank.command_parser("check")[3], crank.command_parser()[3])

    def test_help_keeps_the_layout_of_argparse_at_any_terminal_width(self):
        # The formatter asks for the width when it first lays out text; argparse asks when it is made.
        import crank
        from unittest import mock
        def text(formatter, action):
            parser = argparse.ArgumentParser(prog="crank sample", formatter_class=formatter,
                                             description="Compile a complete program. " * 6)
            parser.add_argument("file", nargs="?", help="Source file of the program. " * 5)
            parser.add_argument("--native-artifact", choices=["exe", "shared", "both", "static"],
                                help="Select native link products. " * 5)
            for number in range(8): parser.add_argument(f"--option-{number}", metavar="VALUE")
            return getattr(parser, action)()
        for columns in ("20", "50", "80", "132"):
            for action in ("format_help", "format_usage"):
                with self.subTest(columns=columns, action=action), mock.patch.dict("os.environ", COLUMNS=columns):
                    self.assertEqual(text(crank.DeferredColorHelpFormatter, action),
                                     text(argparse.HelpFormatter, action))
        self.assertEqual(crank.DeferredColorHelpFormatter("crank", width=40)._width, 40)

    def run_crank(self, *args):
        return subprocess.run([sys.executable, "crank", *args], cwd=ROOT, capture_output=True, text=True, timeout=30)

    def test_an_unknown_command_still_lists_the_commands(self):
        process = self.run_crank("chekc", "examples/numeric.crk")
        self.assertEqual(process.returncode, 2)
        self.assertIn("argument COMMAND: invalid choice: 'chekc'", process.stderr)
        for name in ("snapshot", "check", "build", "bounds"):
            self.assertIn(name, process.stderr)

    def test_help_and_usage_errors_keep_their_text(self):
        listing = self.run_crank("--help")
        self.assertEqual(listing.returncode, 0)
        for name in ("check", "build", "fmt", "workspace", "version"):
            self.assertRegex(listing.stdout, rf"(?m)^\s+{name}\b")
        refused = self.run_crank("check", "examples/numeric.crk", "--no-such-option")
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(refused.stderr.splitlines()[0],
                         "usage: crank COMMAND [OPTIONS] (crank --help lists the commands)")
        self.assertIn("crank: error: unrecognized arguments: --no-such-option", refused.stderr)
        self.assertTrue(self.run_crank("build", "--help").stdout.startswith("usage: crank build [-h]"))
        self.assertEqual(self.run_crank("--version").stdout, self.run_crank("version").stdout)


class StartupTests(unittest.TestCase):
    def all_modules(self, *args, status=0):
        process = subprocess.run([sys.executable, "-c", ALL_MODULES, *args], cwd=ROOT, capture_output=True,
                                 text=True, timeout=30)
        self.assertEqual(process.returncode, status, process.stderr)
        return process, set(process.stderr.splitlines())

    def test_a_check_loads_no_process_or_temporary_file_modules(self):
        for args in (("check", "examples/numeric.crk"), ("check", "examples/numeric.crk", "--json")):
            with self.subTest(args=args):
                process, modules = self.all_modules(*args)
                self.assertIn("crank_lang.support.compiler_profile", modules)
                for name in ("subprocess", "tempfile", "shutil", "random"):
                    self.assertNotIn(name, modules)
                if "--json" in args: self.assertTrue(json.loads(process.stdout)["ok"])

    def test_plain_check_skips_json_and_hashing(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "main.crk"
            source.write_bytes(b"fn main() {}\n")
            _, modules = self.all_modules("check", str(source))
            self.assertNotIn("json", modules)
            self.assertNotIn("hashlib", modules)
            process, _ = self.all_modules("check", str(source), "--json")
            self.assertTrue(json.loads(process.stdout)["ok"])

    def test_digest_users_load_hashing_on_demand(self):
        import hashlib
        from crank_lang.frontend.modules import ParseCache
        from crank_lang.ir.stable_names import StableNames
        from crank_lang.semantics.liveness import Bindings
        cache = ParseCache()
        for _ in range(2):
            cache.parse(Path("entry.crk"), "fn main() {}\n")
        self.assertEqual((cache.misses, cache.hits), (1, 1))
        self.assertEqual(StableNames.digest("name"), hashlib.sha256(b"name").hexdigest()[:12])
        expected = hashlib.sha256(b'["name",1]').digest()
        self.assertEqual(Bindings._prefix_for_identity(("name", 1)), (1 << 256) | int.from_bytes(expected, "big"))

    def test_only_one_shot_compiles_start_without_collections(self):
        # The launcher decides before the compiler imports; a server or a run of a program keeps collecting.
        probe = ("import gc, runpy, sys, types; seen = []\n"
                 "sys.modules['crank'] = types.SimpleNamespace(run=lambda: seen.append(gc.isenabled()))\n"
                 "runpy.run_path('crank'); print(seen)")
        for command, collects in (("check", False), ("build", False), ("test", True), ("run", True), ("lsp", True)):
            with self.subTest(command):
                process = subprocess.run([sys.executable, "-c", probe, command], cwd=ROOT, capture_output=True, text=True, timeout=30)
                self.assertEqual(process.stdout.strip(), str([collects]), process.stderr)

    def test_a_failed_check_reports_without_the_process_module(self):
        # The handlers of run_command name subprocess exceptions that this process cannot raise.
        with tempfile.TemporaryDirectory() as folder:
            missing = str(Path(folder) / "missing.crk")
            process, modules = self.all_modules("check", missing, status=1)
            self.assertNotIn("subprocess", modules)
            self.assertTrue(process.stderr.startswith("error: "), process.stderr)
            self.assertNotIn("Traceback", process.stderr)
            process, _ = self.all_modules("check", missing, "--json", status=1)
            report = json.loads(process.stdout)
            self.assertFalse(report["ok"])
            self.assertIn("missing.crk", report["diagnostics"][0])

    def test_process_errors_are_caught_once_the_module_is_loaded(self):
        import crank
        for name in ("CalledProcessError", "TimeoutExpired", "SubprocessError"):
            self.assertEqual(crank.subprocess_errors(name), (getattr(subprocess, name),))
        probe = "import sys; sys.path.insert(0, '.'); import crank; print(crank.subprocess_errors('TimeoutExpired'))"
        alone = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(alone.stdout.strip(), "()", alone.stderr)

    def modules(self, *args):
        process = subprocess.run([sys.executable, "-c", PROBE, *args], cwd=ROOT, capture_output=True,
                                 text=True, timeout=30)
        self.assertEqual(process.returncode, 0, process.stderr)
        return set(process.stderr.splitlines())

    def test_help_needs_no_compiler(self):
        for args in (("--help",), ("build", "--help")):
            with self.subTest(args=args):
                modules = self.modules(*args)
                self.assertNotIn("crank_lang.frontend.frontend", modules)
                self.assertNotIn("crank_lang.ir.ir", modules)

    def test_formatter_does_not_need_lowering(self):
        modules = self.modules("fmt", "--check", "examples/numeric.crk")
        self.assertIn("crank_lang.tooling.source_formatter", modules)
        self.assertNotIn("crank_lang.ir.ir", modules)

    def test_check_lowers_without_loading_the_interpreter(self):
        modules = self.modules("check", "examples/numeric.crk")
        self.assertIn("crank_lang.ir.ir", modules)
        self.assertNotIn("crank_lang.interpreter.runtime", modules)

    def test_native_emission_does_not_load_the_wasm_emitter(self):
        # --emit c stops before the C compiler, so the probe needs no toolchain.
        with tempfile.TemporaryDirectory() as folder:
            modules = self.modules("build", "examples/numeric.crk", "--target", "native", "--emit", "c",
                                   "-o", folder)
            self.assertTrue((Path(folder) / "module.c").is_file())
        self.assertIn("crank_lang.backends.c.backend", modules)
        self.assertIn("crank_lang.semantics.place_addresses", modules)
        self.assertNotIn("crank_lang.backends.direct_wasm.direct_wasm", modules)
        self.assertNotIn("crank_lang.backends.direct_wasm.direct_wasm_memory", modules)

    def test_both_emitters_share_the_address_walks(self):
        from crank_lang.backends.direct_wasm import direct_wasm_memory
        from crank_lang.semantics import place_addresses
        for name in ("address_taken_bindings", "stable_view_bindings"):
            with self.subTest(name=name):
                self.assertIs(getattr(direct_wasm_memory, name), getattr(place_addresses, name))


class ReadOnlyViewTests(unittest.TestCase):
    def test_conflicts_fail_before_loading_a_file_or_starting_watch(self):
        import crank
        from contextlib import redirect_stderr
        from io import StringIO

        for command, option, conflicts in (
            ("api", "--contracts-only", (["--compare", "old.crk"], ["--check", "saved.txt"],
                                         ["--effects"], ["--declared"])),
            ("check", "--budgets", (["--cache", "on"], ["--cache", "verify"], ["--watch"])),
        ):
            for conflict in conflicts:
                with self.subTest(command=command, conflict=conflict), redirect_stderr(StringIO()) as errors:
                    with self.assertRaises(SystemExit) as stopped:
                        crank.main([command, "missing.crk", option, *conflict])
                    self.assertEqual(stopped.exception.code, 2)
                    self.assertIn(option, errors.getvalue())
                    self.assertIn(conflict[0], errors.getvalue())
