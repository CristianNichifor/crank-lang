"""Hashed-index config parser (docs/reference/operational-contract.md section 15).

The hashed program must be observationally identical to the frozen linear
parser: same grammar, UTF-8 rule, diagnostic order and digest. Its only
difference is a Map(usize) index over `section NUL key` (8 initial buckets),
which costs extra memory and therefore may fail with allocation failure where
the linear parser would not.
"""
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.c.backend import build
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Interpreter
from test_config_program import oracle, vectors, diagnostic
from tools.bench import benchmark_config_hashed as harness

ROOT = Path(__file__).resolve().parents[1]
HASHED = ROOT / 'benchmarks/config-hashed/config-hashed-report.crk'
LINEAR = ROOT / 'benchmarks/config/config-report.crk'
OOM = (1, b'allocation failed\n')


def map_hash(data):
    """Independent copy of core.text.hash_bytes_unstable (seeded multiply-mix)."""
    mask, k, h = 2**64 - 1, 11400714819323198485, 2611923443488327891
    n = len(data)
    h ^= n
    if n >= 8:
        words = [data[i:i + 8] for i in range(0, n - 8, 8)] + [data[n - 8:], bytes(8)]
    elif n >= 4:
        words = [data[:4] + data[n - 4:], bytes(8)]
    else:
        words = [bytes([data[n - 1], data[n // 2], data[0]]) if n else b'', bytes(8)]
    for word in words:
        h = ((h ^ int.from_bytes(word, 'little')) * k) & mask
        h ^= h >> 32
    return h


def colliding_keys(section, count, modulus=1024):
    """Key names whose index key `section NUL key` shares a hash residue."""
    keys, residue = [], None
    for n in itertools.count():
        key = b'k%05d' % n
        h = map_hash(section + b'\0' + key) % modulus
        residue = h if residue is None else residue
        if h == residue:
            keys.append(key)
            if len(keys) == count:
                return keys


def collision_documents(depth=300):
    keys = colliding_keys(b's', depth)
    body = b'[s]\n' + b''.join(b'%s = "v%d"\n' % (k, i) for i, k in enumerate(keys))
    docs = [body,
            # A duplicate of the first key after a long colliding prefix.
            body + keys[0] + b' = "again"\n',
            # A duplicate of the last key, and one written with CRLF and spacing.
            body + b'\t' + keys[-1] + b'\t=\t"x"\r\n',
            # A duplicate after a bad escape on an earlier line: the escape wins.
            body + keys[5] + b' = "\\q"\n' + keys[0] + b' = "x"\n',
            # Duplicate key line that also has a bad escape: decoding fails first.
            body + keys[0] + b' = "\\q"\n',
            # A syntax error later than a duplicate: the duplicate wins.
            body + keys[1] + b' = "x"\n!\n',
            # Invalid UTF-8 anywhere wins over everything.
            body + keys[0] + b' = "x"\n#\xff\n']
    # Reopened sections: the same key in other sections is distinct; reopening a
    # section keeps its earlier keys.
    other = colliding_keys(b'a', 40)
    reopened = (b'[a]\n' + b''.join(b'%s="1"\n' % k for k in other[:20]) +
                b'[b]\n' + b''.join(b'%s="2"\n' % k for k in other[:20]) +
                b'[a]\n' + b''.join(b'%s="3"\n' % k for k in other[20:]))
    docs += [reopened, reopened + b'[b]\n' + other[3] + b'="dup"\n', reopened + b'[a]\n' + other[3] + b'="dup"\n',
             # Keys before any header live in the empty section.
             b'x="1"\n[s]\nx="2"\n[]\n', b'x="1"\n[s]\ny="2"\n' + b'x="3"\n']
    return docs


class HashedConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        cls.hashed = checked(HASHED)
        cls.linear = checked(LINEAR)
        cls.cases = vectors()
        cls.cases += [(wire, oracle(wire)) for wire in collision_documents()]
        cls.cases += list(harness.collision_cases())
        # The interpreter is slow on 300-deep chains; it runs the same document
        # shapes at depth 40 (still one shared chain), the rest run full depth.
        cls.interpreted = vectors() + [(w, oracle(w)) for w in collision_documents(40)]
        cls.native = {}
        for name, ir in (('hashed', cls.hashed), ('linear', cls.linear)):
            out = cls.folder / f'native-{name}'
            build(ir, out, target='native', optimize=True)
            cls.native[name] = out / host_target().program_name

    def interpret(self, ir, wire):
        output = []
        vm = Interpreter(ir, lambda line: output.append((line + '\n').encode()),
                         input_reader=lambda limit: wire, byte_writer=output.append, limit=20000000)
        result = vm.run()
        self.assertIsNone(result.error)
        return (result.value, b''.join(output)), vm.live

    def test_oracle_cases_include_collisions_and_precedence(self):
        self.assertEqual(len(vectors()), 217)
        wires = collision_documents()
        expected = [oracle(w) for w in wires]
        self.assertEqual(expected[0][0], 0)
        self.assertEqual(expected[1], diagnostic('duplicate-key', len(wires[0]), len(wires[0]) + 6))
        self.assertEqual(expected[4][1].split()[1], b'invalid-escape')
        self.assertEqual(expected[5][1].split()[1], b'duplicate-key')
        self.assertEqual(expected[6][1].split()[1], b'invalid-utf8')
        self.assertEqual(expected[7][0], 0)
        self.assertEqual([e[1].split()[1] for e in expected[8:10]], [b'duplicate-key'] * 2)

    def test_interpreter_native_and_linear_agree_with_oracle(self):
        for wire, want in self.interpreted:
            with self.subTest(wire=wire[:60], length=len(wire)):
                self.assertEqual(self.interpret(self.hashed, wire), (want, 0))
        for wire, want in self.cases:
            with self.subTest(wire=wire[:60], length=len(wire)):
                for name in ('hashed', 'linear'):
                    run = subprocess.run([self.native[name]], input=wire, capture_output=True, timeout=60)
                    self.assertEqual((run.returncode, run.stdout), want, (name, run.stderr))
        for wire, want in self.cases[:2]:
            run = subprocess.run([sys.executable, ROOT / 'crank', 'run', HASHED], input=wire,
                                 capture_output=True, timeout=60)
            self.assertEqual((run.returncode, run.stdout), want, run.stderr)

    def test_bounded_guests_reused_and_oom_is_clean(self):
        script = """
            import assert from 'node:assert/strict';
            import {readFileSync as read} from 'node:fs';
            const {instantiate} = await import(process.argv[1]);
            const dir=process.argv[2], inputs=JSON.parse(read(0,'utf8'));
            let input, offset, output;
            const guest=await instantiate(read(dir+'/module.wasm'), s=>output.push(Buffer.from(s)),{
                read(dest) {
                    const n=Math.min(input.length-offset,dest.length,997);
                    dest.set(input.subarray(offset,offset+n)); offset+=n;
                    return n;
                },
                write(data) {output.push(Buffer.from(data)); return 0;}
            });
            const run=guest.exports[JSON.parse(read(dir+'/module.json')).__run.symbol];
            for(const [hex,allowed] of inputs) {
                input=Buffer.from(hex,'hex'); offset=0; output=[];
                const status=run();
                const got=[status, Buffer.concat(output).toString('hex')];
                assert(allowed.some(([s,t])=>s===got[0]&&t===got[1]),
                       'unexpected '+JSON.stringify(got)+' for '+hex.slice(0,80));
                assert.equal(offset,input.length);
            }
        """
        valid, duplicate = self.cases[:2]
        oracle_cases = self.cases[:217]
        large = b'a="one"\nb="' + b'x' * 24000 + b'"'
        collisions = collision_documents()
        exact = lambda w, e: (w, [e])
        for engine in ('clang', 'direct'):
            for pages in (2, 64):
                out = self.folder / f'{engine}-{pages}'
                if engine == 'clang':
                    build(self.hashed, out, target='wasm', optimize=True, wasm_memory_pages=pages)
                else:
                    build_direct(self.hashed, out, wasm_memory_pages=pages)

            def check(pages, rows):
                encoded = [(w.hex(), [[s, t.hex()] for s, t in allowed]) for w, allowed in rows]
                r = subprocess.run(['node', '--input-type=module', '-e', script,
                                    (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), self.folder / f'{engine}-{pages}'],
                                   input=json.dumps(encoded), text=True, capture_output=True, timeout=120)
                self.assertEqual(r.returncode, 0, (engine, pages, r.stderr[-600:]))
            with self.subTest(engine=engine):
                # Every oracle case on one reused two-page instance, like the linear parser.
                check(2, [exact(w, e) for w, e in oracle_cases])
                # The 300-key collision documents on one reused 64-page instance; the
                # non-coalescing allocators fragment across repeated runs.
                check(64, [exact(w, oracle(w)) for w in collisions] * 2)
                # Each collision document and the large input on a FRESH two-page
                # instance: only the oracle result or allocation failure, and the
                # same instance must stay exact afterwards. Freed blocks are reused
                # whole, without coalescing, so later large inputs may also fail.
                for wire in collisions + [large, large.replace(b'b="', b'a="', 1)]:
                    check(2, [exact(*valid), (wire, [oracle(wire), OOM]), exact(*valid), exact(*duplicate)])

    def test_harness_collision_cases_are_independently_colliding(self):
        cases = harness.collision_cases()
        self.assertEqual(len(cases), 3)
        wire = cases[0][0]
        lines = wire.split(b'\n')
        self.assertEqual(lines[0], b'[collision]')
        keys = [line.split(b'=')[0] for line in lines[1:]]
        self.assertEqual(len(keys), 240)
        self.assertTrue(all(map_hash(b'collision\0' + k) % 1024 == 0 for k in keys))
        self.assertEqual([oracle(w)[1].split()[:2] for w, _ in cases],
                         [[b'entries', b'240'], [b'error', b'duplicate-key'], [b'error', b'invalid-escape']])

    @unittest.skipUnless(os.environ.get('UNIFIED_PORT_TESTS') == '1',
                         'builds four toolchains; set UNIFIED_PORT_TESTS=1 (harness verify covers ports)')
    def test_ports_match_oracle_on_targeted_vectors(self):
        # The harness verify run covers the shared corpus; these are the
        # independent collision/precedence documents plus the harness cases.
        tools = harness.discover_tools()
        dest = self.folder / 'ports'
        commands = harness.build_commands(dest, tools)
        rows = [(w, oracle(w)) for w in collision_documents()] + list(harness.collision_cases()) + self.cases[:2]
        for key in ('c', 'rust', 'go', 'zig'):
            with self.subTest(port=key):
                if not tools.get({'c': 'clang', 'rust': 'rustc'}.get(key, key)):
                    self.skipTest(f'{key} toolchain missing')
                (dest / key).mkdir(parents=True, exist_ok=True)
                harness.command(commands[key], env=harness.environment(dest))
                program = dest / key / 'program'
                for wire, want in rows:
                    run = subprocess.run([program], input=wire, capture_output=True, timeout=60)
                    self.assertEqual((run.returncode, run.stdout), want, (key, wire[:40], run.stderr[-300:]))

    def test_only_duplicate_key_becomes_a_diagnostic(self):
        # Map.add's other errors must propagate as operational failures,
        # never be reported as duplicate-key. Read the parse body directly.
        source = (ROOT / 'benchmarks/config-hashed/config_hashed.crk').read_text()
        body = source[source.index('export fn parse'):]
        self.assertEqual(body.count('add(mut index'), 1)
        self.assertIn('if added == duplicate_key() {', body)
        self.assertIn('try added', body)
        self.assertNotIn('added catch', body)
        # A key that is not valid UTF-8 cannot reach the index: whole-input
        # validation runs first, and names are ASCII by grammar.
        self.assertEqual(oracle(b'[s]\nk="\xff"'), diagnostic('invalid-utf8', 0, 9))

    def test_example_and_linear_sources_unchanged_by_this_slice(self):
        # The frozen linear program and ports are compared by hash in the gate
        # manifest; here only check that the hashed program does not import them.
        source = HASHED.read_text()
        self.assertNotIn('config_linear', source)
        self.assertIn('import config_hashed.', source)


if __name__ == '__main__':
    unittest.main()
