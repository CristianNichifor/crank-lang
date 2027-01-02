"""Compare bounded project resolution with Python, preserving file and byte identity."""
from io import BytesIO
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault, Parser
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.interpreter.runtime import Interpreter
from tools.checks.conformance import checked
from tools.checks.selfhost_inventory import parser_result
from tools.checks.selfhost_trees import ByteSpans

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/selfhost-modules"


class CallEdges:
    """Observe resolved functions, preserving the file on both ends of a call."""

    def __init__(self, sources):
        self.edges = []
        self.spans = {file: ByteSpans(source) for file, source in sources.items()}
        self.names = {}
        for file, source in sources.items():
            tokens = Parser(source).tokens
            for keyword, name in zip(tokens, tokens[1:]):
                if keyword.text == "fn":
                    self.names[file, keyword.start] = self.site(file, name)

    def site(self, file, token):
        return (file, *self.spans[file](token)[:2])

    def reference(self, token, name, declaration, ty):
        if declaration is not None and declaration.kind == "fn":
            target = declaration.token
            self.edges.append((self.site(Path(token.file).name, token),
                               self.names[Path(target.file).name, target.start]))

    def declared(self, program): pass
    def bodies(self): pass
    def definition(self, token, name, ty): pass
    def annotation(self, token, name, declarations): pass
    def return_annotation(self, token, name, declarations): pass


def project_bytes(sources):
    """Frame unmodified source bytes in file index order, entry first."""
    data = bytearray()
    for name, source in sources.items():
        raw = source.encode()
        data.extend(f"{Path(name).stem} {len(raw)}\n".encode("ascii"))
        data.extend(raw)
    return bytes(data)


class ModuleQualificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sources = {name: (FIXTURES / name).read_text(encoding="utf-8")
                       for name in ("entry.crk", "east.crk", "west.crk", "common.crk")}
        cls.project = checked(ROOT / "selfhost/project-driver.crk")

    def interpret(self, program, data):
        lines = []
        limit = 2_000_000 if program is self.project else 500_000
        result = Interpreter(program, lines.append, input_reader=BytesIO(data).read, limit=limit).run()
        self.assertIsNone(result.error)
        self.assertEqual(result.value, 0)
        return ("\n".join(lines) + "\n").encode("ascii")

    def assert_project_calls(self, sources, edges):
        files = list(sources)

        def span(site):
            file, start, end = site
            return f"{files.index(file)} {start} {end}"

        output = self.interpret(self.project, project_bytes(sources)).decode("ascii").splitlines()
        self.assertEqual(output[:1], [f"OK {len(edges)}"])
        self.assertCountEqual(output[1:], [f"{span(call)} {span(target)}" for call, target in edges])

    def test_defining_file_disambiguates_identical_private_names_and_spans(self):
        edges = CallEdges(self.sources)
        loader = ModuleLoader()
        _, diagnostics = loader.check(loader.discover(FIXTURES / "entry.crk"), index_sink=edges)
        self.assertEqual(diagnostics, [])

        def site(file, name, prefix=""):
            data = self.sources[file].encode()
            start = data.index((prefix + name + "(").encode()) + len(prefix)
            return file, start, start + len(name)

        # Both private declarations occupy exactly the same bytes in separate
        # files. Conversely, both adjust calls target the very same declaration.
        expected = []
        for module, public in (("east.crk", "rise"), ("west.crk", "fall")):
            expected.extend([
                (site("entry.crk", public), site(module, public, "fn ")),
                (site(module, "offset", "adjust("), site(module, "offset", "fn ")),
                (site(module, "adjust"), site("common.crk", "adjust", "fn ")),
            ])
        self.assertEqual(site("east.crk", "offset", "fn ")[1:], site("west.crk", "offset", "fn ")[1:])
        self.assertCountEqual(edges.edges, expected)
        self.assert_project_calls(self.sources, edges.edges)

    def test_import_identity_follows_names_when_files_are_reordered_and_renamed(self):
        sources = {
            "entry.crk": self.sources["entry.crk"].replace("east.", "upland."),
            "common.crk": self.sources["common.crk"],
            "west.crk": self.sources["west.crk"],
            "upland.crk": self.sources["east.crk"],
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, source in sources.items():
                (Path(directory) / name).write_text(source, encoding="utf-8", newline="\n")
            edges = CallEdges(sources)
            loader = ModuleLoader()
            _, diagnostics = loader.check(loader.discover(Path(directory) / "entry.crk"), index_sink=edges)
            self.assertEqual(diagnostics, [])
            self.assertEqual(len(edges.edges), 6)
            self.assert_project_calls(sources, edges.edges)

    def test_project_errors_preserve_the_offending_file_and_token(self):
        for file, old, new, code, location, token in (
            ("entry.crk", "rise", "offset", "E204", "entry.crk", "import"),
            ("entry.crk", "rise", "adjust", "E204", "entry.crk", "import"),
            ("common.crk", "pub ", "", "E204", "east.crk", "import"),
            ("east.crk", "offset(value))", "combine(value))", "E101", "east.crk", "combine"),
            # For an unknown call the entry checker diagnoses the opening
            # parenthesis, while a dependency diagnoses the callee itself.
            # In both cases an invalid nested call comes later.
            ("entry.crk", "rise(value)", "wrong(value)", "E101", "entry.crk", "("),
            ("entry.crk", "rise(value)", "wrong(inner(value))", "E101", "entry.crk", "("),
            ("east.crk", "adjust(offset(value))", "wrong(missing(value))", "E101", "east.crk", "wrong"),
            ("entry.crk", "rise(value)", "rise(true)", "E103", "entry.crk", "true"),
        ):
            with self.subTest(file=file, new=new), tempfile.TemporaryDirectory() as directory:
                sources = dict(self.sources)
                sources[file] = sources[file].replace(old, new)
                for name, source in sources.items():
                    (Path(directory) / name).write_text(source, encoding="utf-8", newline="\n")
                try:
                    _, _, diagnostics, _ = ModuleLoader().load(Path(directory) / "entry.crk")
                except Fault as fault:
                    diagnostics = fault.diagnostics
                first = diagnostics[0]
                self.assertEqual((first.code, Path(first.token.file).name), (code, location))
                data = sources[location].encode()
                anchor = data.index(new.encode()) if token == "(" else 0
                start = data.index(token.encode(), anchor)
                self.assertEqual(ByteSpans(sources[location])(first.token)[:2], [start, start + len(token)])
                index = list(sources).index(location)
                expected = f"ERR {first.code} {index} {start} {start + len(token)}\n".encode()
                self.assertEqual(self.interpret(self.project, project_bytes(sources)), expected)

    def test_incomplete_or_unsupported_projects_do_not_report_partial_results(self):
        leaf = "fn identity(x: i32) -> i32 { return x }"
        good = project_bytes({"entry.crk": leaf})
        self.assertEqual(self.interpret(self.project, good), b"OK 0\n")
        for case, data in (
            ("short source", good[:-1]),
            ("trailing byte", good + b"x"),
            ("leading zero", b"entry 0" + good.removeprefix(b"entry ")),
            ("invalid stem", good.replace(b"entry ", b"1name ")),
            ("invalid UTF-8", b"entry 1\n\xff"),
            ("duplicate name", good + good),
            ("unreachable file", good + project_bytes({"other.crk": leaf})),
            ("missing file", project_bytes({"entry.crk": self.sources["entry.crk"]})),
            ("unsupported signature", project_bytes({"entry.crk": leaf.replace("i32", "bool")})),
            ("cycle", project_bytes({
                "entry.crk": "import other.{second}\npub fn first(x: i32) -> i32 { return second(x) }",
                "other.crk": "import entry.{first}\npub fn second(x: i32) -> i32 { return first(x) }",
            })),
        ):
            with self.subTest(case=case):
                self.assertEqual(self.interpret(self.project, data), b"UNSUPPORTED\n")

    def test_valid_diamond_parses_but_single_file_checker_refuses_module_boundaries(self):
        parser = checked(ROOT / "selfhost/parser-driver.crk")
        checker = checked(ROOT / "selfhost/checker-driver.crk")

        for file, source in self.sources.items():
            with self.subTest(file=file):
                data = source.encode()
                syntax = parser_result(Parser(source), self.interpret(parser, data))
                self.assertEqual(syntax["status"], "match", syntax)
                # The shared leaf begins with a public function. The three
                # importers must stop at the very first import, before any use.
                token = b"fn" if file == "common.crk" else b"import"
                start = data.index(token)
                self.assertEqual(self.interpret(checker, data), f"UNSUPPORTED {start} {start + len(token)}\n".encode())
