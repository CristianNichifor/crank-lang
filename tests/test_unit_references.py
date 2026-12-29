"""Linkage between native units: each text is scanned once, and an edit that moves a call changes the linkage."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from crank_lang.backends.c import backend as c_backend
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]

# Each step moves a call between units. 'helper' is the function whose linkage must follow.
SESSION = '''
from pathlib import Path
import re
root = Path(__file__).parent
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower

LEFT = 'module app.left\\nexport fn helper(n: i32) -> i32 { return n * 3 }\\nexport fn left(n: i32) -> i32 { return %s }\\n'
RIGHT = 'module app.right\\nimport left.{helper}\\nexport fn right(n: i32) -> i32 { return %s }\\n'
MAIN = 'module app.main\\nimport left.{left}\\nimport right.{right}\\nfn main() { print(left(1) + right(2)) }\\n'

def fresh(entry):
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(entry)
    assert not diagnostics, diagnostics
    backend = CBackend(lower(checker, stable_bindings=True))
    source, manifest = backend.generate()
    return source, manifest, backend.native_header, dict(backend.native_modules), backend.native_entry

app = root / 'app'
app.mkdir()
(app / 'main.crk').write_text(MAIN)
session = CEmissionSession()
seen = []
for left, right in (('helper(n)', 'n + 1'), ('helper(n)', 'helper(n)'), ('n + 2', 'helper(n)'),
                    ('helper(n) + 2', 'n + 1'), ('helper(n) + 2', 'helper(n) + 1'), ('helper(n)', 'n + 1')):
    (app / 'left.crk').write_text(LEFT % left)
    (app / 'right.crk').write_text(RIGHT % right)
    emission = session.emit(app / 'main.crk')
    result = (emission.source, emission.manifest, emission.native_header, dict(emission.native_modules), emission.native_entry)
    assert result == fresh(app / 'main.crk'), (left, right)
    unit = next(text for name, text in emission.native_modules.items() if name.endswith('left.crk'))
    definition = re.search(r'^(.*)u_function_[a-z0-9_]*helper_[0-9a-f]+\\([^;]*$', unit, re.M)
    assert definition, unit
    seen.append('static' not in definition.group(1))
    assert seen[-1] == ('helper' in right), (left, right, definition.group(0))
assert seen == [False, True, True, False, True, False]
session.close()
'''


class UnitReferences(unittest.TestCase):
    def test_each_text_is_scanned_once(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder) / 'app'
            app.mkdir()
            count = 12
            for i in range(count):
                (app / f'part{i}.crk').write_text(
                    f'module app.part{i}\nfn own{i}(n: i32) -> i32 {{ return n + {i} }}\n'
                    f'export fn part{i}(n: i32) -> i32 {{ return own{i}(n) * 2 }}\n')
            (app / 'main.crk').write_text(
                'module app.main\n' + ''.join(f'import part{i}.{{part{i}}}\n' for i in range(count))
                + 'fn main() {\n' + ''.join(f'    print(part{i}(1))\n' for i in range(count)) + '}\n')
            _, checker, diagnostics, _ = compile_path(app / 'main.crk')
            self.assertEqual(diagnostics, [])
            emitter = c_backend.CBackend(lower(checker))
            with mock.patch.object(c_backend, 'referenced_names', wraps=c_backend.referenced_names) as scan:
                emitter.generate()
        texts = [call.args[0] for call in scan.call_args_list]
        self.assertEqual(len(set(texts)), len(texts))
        # One scan per body, per shared function's declaration and per type or
        # helper, and one each for the runtime and the entry.
        self.assertLess(len(texts), 2 * count + 1 + count + 2 + 8)

    def test_an_edit_that_moves_a_call_changes_the_linkage(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Path(folder) / 'client.py'
            client.write_text(SESSION)
            done = subprocess.run([sys.executable, '-I', '-S', ROOT / 'crank_lang/incremental/compiler_bootstrap.py', client],
                                  capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == '__main__':
    unittest.main()
