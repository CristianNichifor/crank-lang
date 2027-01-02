"""Pin cross-file binding identities before the bounded checker accepts imports.

The parser can already describe each file. A single-file checker refusal
is never a match for the Python module loader, even on an invalid program.
"""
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


class ModuleQualificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sources = {path.name: path.read_text(encoding="utf-8") for path in FIXTURES.glob("*.crk")}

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

    def test_project_errors_preserve_the_offending_file_and_token(self):
        for file, old, new, code, location, token in (
            ("entry.crk", "rise", "offset", "E204", "entry.crk", "import"),
            ("entry.crk", "rise", "adjust", "E204", "entry.crk", "import"),
            ("common.crk", "pub ", "", "E204", "east.crk", "import"),
            ("east.crk", "offset(value))", "combine(value))", "E101", "east.crk", "combine"),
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
                start = sources[location].encode().index(token.encode())
                self.assertEqual(ByteSpans(sources[location])(first.token)[:2], [start, start + len(token)])

    def test_valid_diamond_parses_but_semantics_still_refuse_module_boundaries(self):
        parser = checked(ROOT / "selfhost/parser-driver.crk")
        checker = checked(ROOT / "selfhost/checker-driver.crk")

        def run(program, data):
            lines = []
            result = Interpreter(program, lines.append, input_reader=BytesIO(data).read, limit=500_000).run()
            self.assertIsNone(result.error)
            self.assertEqual(result.value, 0)
            return ("\n".join(lines) + "\n").encode("ascii")

        for file, source in self.sources.items():
            with self.subTest(file=file):
                data = source.encode()
                syntax = parser_result(Parser(source), run(parser, data))
                self.assertEqual(syntax["status"], "match", syntax)
                # The shared leaf begins with a public function. The three
                # importers must stop at the very first import, before any use.
                token = b"fn" if file == "common.crk" else b"import"
                start = data.index(token)
                self.assertEqual(run(checker, data), f"UNSUPPORTED {start} {start + len(token)}\n".encode())
