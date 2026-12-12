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
from crank_lang.incremental.semantic_session import SemanticSession
from tools.bench.benchmark_semantic_session import canonical_ir_sha256
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path

root = Path(__file__).parent
main = root / 'main.crk'
session = SemanticSession(max_entries=2, reuse_verified_discovery=REUSE)
builds = 0

def artifacts(ir, tag):
    """Native, Clang Wasm and Direct Wasm artifacts, keyed by relative path."""
    from crank_lang.backends.c import backend
    from crank_lang.backends.direct_wasm import direct_wasm
    import shutil
    # One output path for both builds, so path-dependent bytes agree.
    out = root / 'out'
    shutil.rmtree(out, ignore_errors=True)
    backend.build(ir, out / 'native', target='native', native_artifact='exe')
    backend.build(ir, out / 'clang-wasm', target='wasm')
    direct_wasm.build(ir, out / 'direct-wasm')
    return {str(p.relative_to(out)): p.read_bytes()
            for p in sorted(out.rglob('*')) if p.is_file()}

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
        ir = None
        def request():
            nonlocal ir
            ir = session.compile(main)
            return ir
        got = outcome(request)
        assert got == expected, (label, got[:2], expected[:2])
    if BUILD and expected[0] == 'ir':
        global builds
        # Build from the reuse candidate and from fresh discovery; every
        # backend must emit byte-identical artifacts.
        reused = artifacts(ir, 'reused')
        rebuilt = artifacts(fresh(), 'fresh')
        assert reused == rebuilt, (
            label, sorted(k for k in reused.keys() | rebuilt.keys()
                          if reused.get(k) != rebuilt.get(k)))
        builds += 1

(root / 'util.crk').write_text('export fn val()->i32{return 1}')
main.write_text('import util.{val}\nimport core.utf8.{validate}\nfn main()->i32{return val()}')
step('initial')
(root / 'util.crk').write_text('export fn val()->i32{return 2}')
step('body change')
(root / 'extra.crk').write_text('export fn more()->i32{return 5}')
main.write_text('import util.{val}\nimport extra.{more}\nimport core.utf8.{validate}\n'
                'fn main()->i32{return val()+more()}')
step('added file')
(root / 'extra.crk').unlink()
step('removed file')
main.write_text('import util.{val}\nimport core.utf8.{validate}\nfn main()->i32{return val()}')
step('restored')
(root / 'core').mkdir()
(root / 'core/utf8.crk').write_text('export fn validate()->i32{return 9}')
step('shadowing import')
(root / 'core/utf8.crk').unlink()
step('shadow removed')
(root / 'util.crk').rename(root / 'helper.crk')
step('renamed module, stale import')
main.write_text('import helper.{val}\nimport core.utf8.{validate}\nfn main()->i32{return val()}')
step('renamed module')
(root / 'helper.crk').write_text('export fn val()->i32{return 3}\n')
step('renamed body change')
# Each edit must change what fresh discovery produces.
assert seen['shadowing import'] != seen['restored']
assert seen['body change'] != seen['initial']
assert seen['renamed module, stale import'][0] == 'fault'
assert seen['renamed module'][0] == 'ir'
assert session.hits >= (5 if REUSE else 0), session.hits
assert builds == (8 if BUILD else 0), builds
print(session.hits, session.misses)
'''


class DiscoveryReuseTests(unittest.TestCase):
    def run_client(self, reuse, build=False):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(CLIENT.replace('REUSE', repr(reuse)).replace('BUILD', repr(build)))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/semantic_session.py'), str(script)],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

    def test_reused_results_match_fresh_discovery(self):
        self.run_client(True)

    def test_reused_builds_match_fresh_artifacts(self):
        self.run_client(True, build=True)

    def test_reuse_off_matches_fresh_discovery(self):
        self.run_client(False)


if __name__ == '__main__':
    unittest.main()
