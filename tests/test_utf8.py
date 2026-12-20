"""Strict scalar-value UTF-8 recognition and byte-exact hosted echo."""
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Cell, Interpreter


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/pass/utf8-validation.crk'
ECHO = ROOT / 'examples/utf8-echo.crk'
GOLDEN = bytes.fromhex('ef bb bf 48 00 c2 a2 e2 82 ac f0 9f 98 80 f4 8f bf bf')
INVALID = b'invalid UTF-8\n'


def accepted(data):
    try:
        data.decode('utf-8', errors='strict')
        return True
    except UnicodeDecodeError:
        return False


def scalar_vectors():
    vectors = {b''}
    for lead in range(256):
        for size in range(1, 5):
            vectors.add(bytes([lead]) + b'\x80' * (size - 1))
    # All second-byte values for leads with exceptional ranges, plus ordinary
    # two-, three- and four-byte leads. The expected answer comes from Python.
    for lead, suffix in [(0xc0,b''), (0xc1,b''), (0xc2,b''), (0xdf,b''),
                         (0xe0,b'\xbf'), (0xe1,b'\xa0'), (0xed,b'\xbf'),
                         (0xf0,b'\x80\xbf'), (0xf1,b'\xbf\x80'), (0xf4,b'\xbf\xbf')]:
        for second in range(256):
            vectors.add(bytes([lead, second]) + suffix)
    # Exercise every non-initial byte position; incomplete prefixes, inserted
    # ASCII, forbidden continuation ranges and adjacent encoded scalars.
    rng = random.Random(1773)
    points = [0,1,0x7f,0x80,0x7ff,0x800,0xd7ff,0xe000,0xfdd0,0xfdef,
              0xfeff,0xfffe,0xffff,0x10000,0x10fffe,0x10ffff]
    points.extend(rng.randrange(0x110000) for _ in range(180))
    for point in points:
        wire = chr(point).encode('utf-8', errors='surrogatepass')
        vectors.add(wire)
        for i in range(1, len(wire)):
            vectors.add(wire[:i])
            for byte in (0x00,0x7f,0x80,0xbf,0xc0,0xff):
                vectors.add(wire[:i] + bytes([byte]) + wire[i+1:])
        if len(wire) < 4:
            vectors.add(b'A' + wire)
    return sorted(vectors)


def native_results(out, symbol, vectors):
    # The child owns the DLL for the whole sweep. On Windows the OS keeps
    # the file locked until the last process using the DLL unloads it.
    script = """
import ctypes
import json
import sys
probe = getattr(ctypes.CDLL(sys.argv[1]), sys.argv[2])
probe.argtypes = [ctypes.c_uint32, ctypes.c_uint64]
probe.restype = ctypes.c_int32
json.dump([probe(word, length) for word, length in json.load(sys.stdin)], sys.stdout)
"""
    inputs = [(word, length) for word, length, _ in vectors]
    run = subprocess.run([sys.executable, '-I', '-S', '-c', script, out / 'module.so', symbol],
                         input=json.dumps(inputs), text=True, capture_output=True, timeout=30, check=True)
    return json.loads(run.stdout)


def echo_vectors():
    prefix = b'x' * 4095 + '🙂'.encode() + b'\0'
    return [b'', GOLDEN, b'\xef\xbb\xbf'*2, 'e\u0301\u00e9'.encode(),
            '\ufdd0\ufffe\U0010ffff'.encode(), prefix, prefix+b'\xe2\x82',
            b'A\0\xc0\x80', b'\xed\xa0\x80', b'\xf4\x90\x80\x80',
            b'\xf1\x80A\x80', b'\x80', b'\x00\n']


class Utf8Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        cls.validation = checked(FIXTURE)
        cls.vectors = [(int.from_bytes(w,'little'), len(w), int(accepted(w))) for w in scalar_vectors()]

    def test_strict_oracle_interpreter_and_optimized_native(self):
        vm = Interpreter(self.validation, limit=5000000)
        fn = self.validation.functions[self.validation.exports['probe']]
        out = self.folder/'native-validator'
        _, manifest = build(self.validation, out, optimize=True, target='native')
        results = native_results(out, manifest['probe']['symbol'], self.vectors)
        for (word, length, expected), native in zip(self.vectors, results, strict=True):
            result = vm.invoke(fn, {'word':Cell(word), 'length':Cell(length)})
            self.assertEqual((result,native), (expected,expected), (hex(word),length))
        self.assertEqual(vm.live, 0)

    def test_strict_oracle_both_freestanding_guests(self):
        self.check_guests(self.validation, self.vectors, 'validator')

    def test_stream_counts_and_offsets_at_every_split(self):
        ir = checked(ROOT / 'tests/pass/utf8-stream.crk')
        vectors = []
        for wire in scalar_vectors():
            try:
                expected = len(wire.decode('utf-8'))
            except UnicodeDecodeError as error:
                expected = -1 - error.start
            vectors.append((int.from_bytes(wire, 'little'), len(wire), expected))
        out = self.folder / 'native-stream'
        _, manifest = build(ir, out, optimize=True, target='native')
        actual = native_results(out, manifest['probe']['symbol'], vectors)
        for (word, length, expected), result in zip(vectors, actual, strict=True):
            self.assertEqual(result, expected, (hex(word), length))
        self.check_guests(ir, vectors, 'stream')

    def check_guests(self, ir, vectors, label):
        script = """
            import assert from 'node:assert/strict';
            import {readFileSync as read} from 'node:fs';
            const dir = process.argv[1];
            const mod = new WebAssembly.Module(read(dir+'/module.wasm'));
            assert.deepEqual(WebAssembly.Module.imports(mod), []);
            const guest = new WebAssembly.Instance(mod, {});
            const call = guest.exports[JSON.parse(read(dir+'/module.json')).probe.symbol];
            for (const [word,n,expected] of JSON.parse(read(0,'utf8'))) {
                assert.equal(call(word,BigInt(n)),expected,word.toString(16)+' length '+n);
            }
        """
        for engine in ('clang','direct'):
            with self.subTest(engine=engine):
                out = self.folder / (engine+'-'+label)
                if engine == 'clang':
                    build(ir, out, target='wasm', optimize=True, profile='freestanding')
                else:
                    build_direct(ir, out, profile='freestanding')
                evidence = json.loads((out/'module.profile.json').read_text())['wasm']
                self.assertEqual((evidence['imports'],evidence['memory_grow'],evidence['allocator']), (0,0,False))
                result = subprocess.run(['node','--input-type=module','-e',script,out],
                                        input=json.dumps(vectors), text=True, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_echo_exact_status_bytes_and_errors_on_reused_guests(self):
        ir = checked(ECHO)
        native = self.folder/'native-echo'
        clang, direct = self.folder/'clang-echo', self.folder/'direct-echo'
        build(ir, native, target='native', optimize=True)
        build(ir, clang, target='wasm', optimize=True, wasm_memory_pages=2)
        build_direct(ir, direct, wasm_memory_pages=2)
        wires = echo_vectors()
        for command in ([sys.executable, ROOT/'crank','run',ECHO,'--steps','1000000'], [native / host_target().program_name]):
            for wire in wires:
                with self.subTest(command=command, wire=wire[:10], length=len(wire)):
                    result = subprocess.run(command, input=wire, capture_output=True, timeout=30)
                    expected = (0,wire) if accepted(wire) else (1,INVALID)
                    self.assertEqual((result.returncode,result.stdout), expected, result.stderr)
        script = """
            import assert from 'node:assert/strict';
            import {readFileSync as read} from 'node:fs';
            const {instantiate} = await import(process.argv[1]);
            const dir = process.argv[2];
            let wire, pos, output, error, writes;
            const guest = await instantiate(read(dir+'/module.wasm'), s=>output.push(Buffer.from(s)),{
                read(dest) {
                    if(error==='read' && pos) return -1;
                    const count = Math.min(7,dest.length,wire.length-pos);
                    dest.set(wire.subarray(pos,pos+count)); pos+=count;
                    return count;
                },
                write(bytes) {
                    writes++;
                    if(error==='write') return -1;
                    output.push(Buffer.from(bytes)); return 0;
                }
            });
            const run = guest.exports[JSON.parse(read(dir+'/module.json')).__run.symbol];
            for (const [hex, mode, status, stdout] of JSON.parse(read(0,'utf8'))) {
                wire=Buffer.from(hex,'hex'); error=mode; pos=0; output=[]; writes=0;
                assert.equal(run(),status);
                assert.equal(Buffer.concat(output).toString('hex'),stdout);
                if (status===1 && mode!=='write') assert.equal(writes,0,'unexpected write_stdout');
            }
        """
        cases = [(w.hex(),'',0 if accepted(w) else 1,(w if accepted(w) else INVALID).hex()) for w in wires]
        cases += [(GOLDEN.hex(),'read',1,b'input read failed\n'.hex()),
                  (GOLDEN.hex(),'write',1,b'output write failed\n'.hex()),
                  ((b'A'*40000).hex(),'oom',1,b'allocation failed\n'.hex()), cases[1]]
        for out in (clang,direct):
            with self.subTest(backend=out.name):
                result = subprocess.run(['node','--input-type=module','-e',script,
                                         (ROOT/'runtime/js/wasm-runtime.mjs').as_uri(),out],
                                        input=json.dumps(cases),text=True,capture_output=True,timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
