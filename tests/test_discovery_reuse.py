"""Verified discovery reuse returns exactly what fresh discovery produces."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]

CLIENT = r'''
from pathlib import Path
from semantic_session import SemanticSession
from benchmark_semantic_session import canonical_ir_sha256
from frontend import Fault
from ir import lower
from modules import compile_path

root = Path(__file__).parent
main = root / 'main.uni'
session = SemanticSession(max_entries=2, reuse_verified_discovery=REUSE)

def outcome(compute):
    try:
        ir = compute()
    except Fault as fault:
        return ('fault', repr(fault.diagnostic))
    return ('ir', canonical_ir_sha256(ir), ir.dump())

def fresh():
    _, checker, diagnostics, _ = compile_path(main)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint)
    return lower(checker)

seen = {}

def step(label):
    expected = seen[label] = outcome(fresh)
    for _ in range(2):  # The second request is the reuse candidate.
        got = outcome(lambda: session.compile(main))
        assert got == expected, (label, got[:2], expected[:2])

(root / 'util.uni').write_text('export fn val()->i32{return 1}')
main.write_text('import util.{val}\nimport core.utf8.{validate}\nfn main()->i32{return val()}')
step('initial')
(root / 'util.uni').write_text('export fn val()->i32{return 2}')
step('body change')
(root / 'extra.uni').write_text('export fn more()->i32{return 5}')
main.write_text('import util.{val}\nimport extra.{more}\nimport core.utf8.{validate}\n'
                'fn main()->i32{return val()+more()}')
step('added file')
(root / 'extra.uni').unlink()
step('removed file')
main.write_text('import util.{val}\nimport core.utf8.{validate}\nfn main()->i32{return val()}')
step('restored')
(root / 'core').mkdir()
(root / 'core/utf8.uni').write_text('export fn validate()->i32{return 9}')
step('shadowing import')
(root / 'core/utf8.uni').unlink()
step('shadow removed')
(root / 'util.uni').rename(root / 'helper.uni')
step('renamed module, stale import')
main.write_text('import helper.{val}\nimport core.utf8.{validate}\nfn main()->i32{return val()}')
step('renamed module')
(root / 'helper.uni').write_text('export fn val()->i32{return 3}\n')
step('renamed body change')
# Each edit must change what fresh discovery produces.
assert seen['shadowing import'] != seen['restored']
assert seen['body change'] != seen['initial']
assert seen['renamed module, stale import'][0] == 'fault'
assert seen['renamed module'][0] == 'ir'
assert session.hits >= (5 if REUSE else 0), session.hits
print(session.hits, session.misses)
'''


class DiscoveryReuseTests(unittest.TestCase):
    def run_client(self, reuse):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(CLIENT.replace('REUSE', repr(reuse)))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'semantic_session.py'), str(script)],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

    def test_reused_results_match_fresh_discovery(self):
        self.run_client(True)

    def test_reuse_off_matches_fresh_discovery(self):
        self.run_client(False)


if __name__ == '__main__':
    unittest.main()
