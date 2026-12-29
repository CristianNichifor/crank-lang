"""The session parse cache keeps every source of the program it retains.

A program with more sources than the cache's floor used to evict, on each
request, the trees the next request needed first. Reuse must cover the whole
program while IR, emitted C and invalidation stay those of a fresh compile.
"""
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
from tools.bench import benchmark_scalability as scaling
from tools.bench.benchmark_semantic_session import (
    _emitted_bundle_sha256, canonical_ir_sha256, compile_fresh_stable)
from crank_lang.backends.c.emitted_c import CEmissionSession

MODULES = 140
work = Path(__file__).parent / 'work'
workload = scaling.generate_workload(work, 'bound', lines=MODULES * 20, modules=MODULES)
sources = MODULES + 2  # workers, generic and main
session = CEmissionSession(reuse_unchanged_bundle=False)
cache = session._functions._parse_cache
assert cache.max_entries == 128 < sources

def fresh():
    ir = compile_fresh_stable(workload.source)
    backend = CBackend(ir, profile='hosted')
    source, manifest = backend.generate()
    return canonical_ir_sha256(ir), _emitted_bundle_sha256(
        source, manifest, backend.native_header, backend.native_modules, backend.native_entry)

def compiled():
    e = session.compile(workload.source, profile='hosted')
    return (canonical_ir_sha256(e.ir), _emitted_bundle_sha256(
        e.source, e.manifest, e.native_header, e.native_modules, e.native_entry)), e.body_hits

def request():
    before = cache.hits, cache.misses
    result, body_hits = compiled()
    assert result == fresh()
    return cache.hits - before[0], cache.misses - before[1], body_hits

# Cold: every source is parsed once and none of them is evicted by a later one.
assert request() == (0, sources, 0)
assert cache.max_entries == sources and len(cache._entries) == sources
# Unchanged: every source is a parse hit and every body is replayed.
assert request() == (sources, 0, MODULES)
# One edited leaf: exactly that file is parsed again, exactly its body re-lowered.
scaling.mutate(work, 'leaf-body')
assert request() == (sources - 1, 1, MODULES - 1)
assert len(cache._entries) == sources  # The stale revision of the edited file is gone.
# A changed signature still invalidates its callers; only two files are parsed.
scaling.mutate(work, 'public-interface')
hits, misses, body_hits = request()
assert (hits, misses) == (sources - 2, 2) and body_hits < MODULES
# A smaller program gives the room back: the next requests return to the floor.
small = scaling.generate_workload(Path(__file__).parent / 'small', 'small', lines=60, modules=2)
session.compile(small.source, profile='hosted')
assert cache.max_entries == sources  # Sized by the previous request while this one ran.
session.compile(small.source, profile='hosted')
assert cache.max_entries == 128 and len(cache._entries) <= 128
scaling.mutate(Path(__file__).parent / 'small', 'leaf-body')
session.compile(small.source, profile='hosted')
assert len(cache._entries) <= 128
session.clear()
assert type(session._functions._parse_cache) is type(cache)
assert session._functions._parse_cache.max_entries == 128
session.close()
print('ok')
'''


class SessionParseBoundTests(unittest.TestCase):
    def test_program_larger_than_floor_reuses_every_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / 'client.py'
            script.write_text(textwrap.dedent(SCRIPT).replace('ROOT', repr(str(ROOT))))
            done = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=600)
            self.assertEqual(done.returncode, 0, done.stderr[-4000:])
            self.assertEqual(done.stdout.strip(), 'ok')

    def test_bound_follows_request_and_never_evicts_its_own_sources(self):
        from crank_lang.incremental.incremental_functions import _ProgramParseCache
        cache = _ProgramParseCache(2)
        texts = {f'm{i}.crk': f'fn f{i}() -> i32 {{ return {i} }}\n' for i in range(5)}
        for _ in range(2):
            cache.begin_request()
            for name, text in texts.items():
                cache.parse(name, text)
        self.assertEqual((cache.hits, cache.misses, cache.max_entries), (5, 5, 5))
        # A changed text is a miss under the same path and replaces its old tree.
        cache.begin_request()
        cache.parse('m0.crk', 'fn f0() -> i32 { return 9 }\n')
        self.assertEqual((cache.hits, cache.misses, len(cache._entries)), (5, 6, 5))
        # The request above had one source: the floor applies again and the
        # previous trees are released even if the next request has only hits.
        cache.begin_request()
        self.assertEqual(cache.max_entries, 2)
        self.assertEqual(len(cache._entries), 2)
        self.assertEqual(set(cache._by_path.values()), set(cache._entries))
        cache.parse('new.crk', 'fn g() -> i32 { return 1 }\n')
        self.assertEqual([key[0] for key in cache._entries], ['m0.crk', 'new.crk'])
        # Without a request boundary the cache still honors a larger floor.
        self.assertEqual(_ProgramParseCache(collect_identities=True).max_entries, 128)


if __name__ == '__main__':
    unittest.main()
