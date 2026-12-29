"""Session parse reuse keeps emitted C and diagnostics identical to fresh."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = '''
from pathlib import Path
import sys
sys.path.insert(0, ROOT)
from crank_lang.backends.c.backend import CBackend
from tools.bench.benchmark_edit_reuse import SCENARIOS, prepare, mutate
from tools.bench.benchmark_semantic_session import _emitted_bundle_sha256, compile_fresh_stable
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.frontend.frontend import Fault

work = Path(__file__).parent
entry = prepare(work / 'workload')
session = CEmissionSession(reuse_unchanged_bundle=False)
cache = session._functions._parse_cache

def fresh():
    backend = CBackend(compile_fresh_stable(entry), profile='hosted')
    source, manifest = backend.generate()
    return _emitted_bundle_sha256(source, manifest, backend.native_header,
                                  backend.native_modules, backend.native_entry)

def emitted():
    e = session.emit(entry, profile='hosted')
    return _emitted_bundle_sha256(e.source, e.manifest, e.native_header,
                                  e.native_modules, e.native_entry)

def diagnostic(operation):
    try:
        operation()
    except Fault as error:
        d = error.diagnostic
        return (d.code, d.message, d.token.file, d.token.start)
    raise AssertionError('expected a diagnostic')

for scenario in SCENARIOS:
    mutate(work / 'workload', scenario)
    assert emitted() == fresh(), scenario
    if scenario != 'cold':
        assert cache.hits > 0, scenario
# A broken edit to one module reports the fresh diagnostic, then recovers.
report = work / 'workload' / 'report.crk'
text = report.read_text()
report.write_text(text.replace('{ return value + 3 }', '{ return value + }', 1))
assert diagnostic(emitted) == diagnostic(fresh)
report.write_text(text)
assert emitted() == fresh()
# Compiled IR (not only emitted C) matches fresh lowering on a cache hit.
compiled = session.compile(entry).ir
assert repr(compiled.functions) == repr(compile_fresh_stable(entry).functions)
session.close()
print('ok', cache.hits, cache.misses)
'''


class SessionParseReuseTests(unittest.TestCase):
    def test_edit_reuse_scenarios_match_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / 'client.py'
            script.write_text(textwrap.dedent(SCRIPT).replace('ROOT', repr(str(ROOT))))
            done = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=600)
            self.assertEqual(done.returncode, 0, done.stderr[-4000:])
            self.assertTrue(done.stdout.startswith('ok'), done.stdout)


if __name__ == '__main__':
    unittest.main()
