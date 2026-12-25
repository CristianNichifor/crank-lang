"""Independent byte grammar, output protocol, and two-page rollback checks."""
import json
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Interpreter


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / 'benchmarks/config/config-report.crk'
SAMPLES = ROOT / 'examples/config'
GOLDEN = b'entries 5 section-bytes 20 key-bytes 27 value-bytes 34 digest 59794\n'
DUPLICATE = b'error duplicate-key bytes 41 45\n'
SPACE = re.compile(rb'[ \t]*')
NAME = re.compile(rb'[A-Za-z_][A-Za-z_0-9-]*')
TEXT = re.compile(rb'[^\x00-\x1f\x7f"\\]+')
ESCAPES = {b'\\':b'\\', b'"':b'"', b'n':b'\n', b'r':b'\r', b't':b'\t'}


def diagnostic(kind, start, end):
    return 1, f'error {kind} bytes {start} {end}\n'.encode()


def summary(entries):
    counts = [sum(len(row[i]) for row in entries) for i in range(3)]
    digest = 1
    for entry in entries:
        for field in entry:
            for byte in field + b'\0':
                digest = (digest * 257 + byte) % 65521
    return (0, f'entries {len(entries)} section-bytes {counts[0]} key-bytes {counts[1]} '
               f'value-bytes {counts[2]} digest {digest}\n'.encode())


def oracle(data):
    try:
        data.decode('utf-8', errors='strict')
    except UnicodeDecodeError:
        return diagnostic('invalid-utf8', 0, len(data))
    entries, seen, section = [], set(), b''
    offset = 0
    lines = data.split(b'\n')
    for index, raw in enumerate(lines):
        start = offset
        offset += len(raw) + 1
        line = raw.removesuffix(b'\r') if index < len(lines)-1 else raw
        def syntax(pos):
            return diagnostic('syntax', start+pos, start+min(pos+1,len(line)))
        if b'\r' in line:
            return syntax(line.index(b'\r'))
        i = SPACE.match(line).end()
        if i == len(line) or line[i:i+1] == b'#':
            continue
        header = line[i:i+1] == b'['
        if header:
            i = SPACE.match(line, i+1).end()
        name = NAME.match(line, i)
        if not name:
            return syntax(i)
        i = SPACE.match(line, name.end()).end()
        if header:
            if line[i:i+1] != b']':
                return syntax(i)
            i = SPACE.match(line, i+1).end()
            if i != len(line):
                return syntax(i)
            section = name.group()
            continue
        if line[i:i+1] != b'=':
            return syntax(i)
        i = SPACE.match(line,i+1).end()
        if line[i:i+1] != b'"':
            return syntax(i)
        i += 1
        value = bytearray()
        while line[i:i+1] != b'"':
            text = TEXT.match(line, i)
            if text:
                value.extend(text.group())
                i = text.end()
            elif line[i:i+1] == b'\\':
                escaped = line[i+1:i+2]
                if escaped not in ESCAPES:
                    return diagnostic('invalid-escape',start+i,start+min(i+2,len(line)))
                value.extend(ESCAPES[escaped])
                i += 2
            else:
                return syntax(i)
        i = SPACE.match(line,i+1).end()
        if i != len(line):
            return syntax(i)
        identity = section,name.group()
        if identity in seen:
            return diagnostic('duplicate-key', start+name.start(), start+name.end())
        seen.add(identity)
        entries.append((*identity,bytes(value)))
    return summary(entries)


def vectors():
    cases = [(p.read_bytes(), expected) for p, expected in
             [(SAMPLES/'sample.cfg',(0,GOLDEN)), (SAMPLES/'malformed.cfg',(1,DUPLICATE))]]
    # These manually anchored spans check the oracle as well as the engines.
    for wire,kind,start,end in [
        (b'\xef\xbb\xbfkey="ok"', 'syntax',0,1), (b'bad =  \r\n', 'syntax',7,7),
        (b'bad =  ', 'syntax',7,7), (b'[name \n', 'syntax',6,6),
        (b'x="\\', 'invalid-escape',3,4), (b'x="\\\xc3\xa9"', 'invalid-escape',3,5),
        (b'x="abc\t"', 'syntax',6,7), (b'x="abc\x7f"', 'syntax',6,7),
        (b'!\rno', 'syntax',1,2), (b'!\n#\rignored', 'syntax',0,1),
        (b'#\xff\n!', 'invalid-utf8',0,4), (b'!\n#\xc0\x80', 'invalid-utf8',0,5),
        (b'x=""\nx="bad\\q"', 'invalid-escape',11,13),
        (b'x=""\nx="" #', 'syntax',10,11), (b'x=""\nx=""', 'duplicate-key',5,6),
        (b'k="ok"\r', 'syntax',6,7), (b'[  ]', 'syntax',3,4),
        (b'x="\0"', 'syntax',3,4), (b'k="\n"', 'syntax',3,3),
    ]:
        cases.append((wire,diagnostic(kind,start,end)))
    extra = [b'', b'  \t\r\n', b'#\0\x01\x7f\n', b' # comment\r\r\n', b'x=""\ny=""',
             b'_7-k=""\r\n[\tA-0 ]\r\nK = "v"\n[ A-0 ]\nk="v"\n',
             b'[a]\nx=""\n[A]\nx=""\n[a]\nx=""', b'x="\xc2\x80\xef\xbf\xbf"',
             b'x="\xe2\x82\xac"\r\nkey = "ok"\r\nkey="\x7f"', b'a.b="v"',
             b'[a] #comment', b'[]', b'3k=""', b'abc', b'[abc', b'x=1', b'x="',
             b'k="ok"\r\n!\x80', b'[s]\nx="ok"\n[s]\nx="\\z"\rX',
             b'x="\\n\\r\\t\\\\\\""']
    # Every byte after an escape is tested independently. Multi-byte scalar
    # escapes and whole-input invalidity are covered by separate vectors.
    extra.extend(b'# h\r\n_k="prefix\\' + bytes([b]) + b'end"\r\n' for b in range(128))
    # Deterministic generated documents vary spacing, sections, UTF-8 byte
    # lengths, escapes, CRLF and final terminators; mutate each final token.
    rng = random.Random(977)
    for n in range(12):
        lines = []
        for j in range(1+n%5):
            lines.append(rng.choice([b'[ s-1 ]',b'[S_2]',b'# control\x00']))
            parts = [rng.choice([b'#',b' ',b'\\n',b'\\t',b'\\\\',b'\\"','🙂'.encode()])
                     for _ in range(4)]
            lines.append(b'\tK'+str(j).encode()+b' = "' + b''.join(parts) + b'"')
        document = rng.choice([b'\n',b'\r\n']).join(lines)
        extra.extend((document,document[:-1],document+b'\t#',document+b'\n#\xff'))
    cases.extend((wire,oracle(wire)) for wire in dict.fromkeys(extra))
    return cases


class ConfigProgramTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        cls.ir = checked(PROGRAM)
        cls.cases = vectors()

    def test_interpreter_and_native_report_against_oracle(self):
        out = self.folder/'native'
        build(self.ir,out,target='native',optimize=True)
        executable = out / host_target().program_name
        for wire, expected in self.cases:
            with self.subTest(wire=wire):
                self.assertEqual(oracle(wire),expected)
                output = []
                vm = Interpreter(self.ir, lambda line: output.append((line+'\n').encode()),
                                 input_reader=lambda limit:wire,byte_writer=output.append)
                result = vm.run()
                self.assertIsNone(result.error)
                self.assertEqual((result.value,b''.join(output)), expected)
                self.assertEqual(vm.live,0)
                run = subprocess.run([executable],input=wire,capture_output=True,timeout=60)
                self.assertEqual((run.returncode,run.stdout),expected,run.stderr)
        for wire, expected in self.cases[:2]:
            run = subprocess.run([sys.executable,ROOT/'crank','run',PROGRAM],input=wire,
                                 capture_output=True,timeout=60)
            self.assertEqual((run.returncode,run.stdout),expected,run.stderr)

    def test_bounded_guests_reused_for_valid_diagnostics_and_real_oom(self):
        script = """
            import assert from 'node:assert/strict';
            import {readFileSync as read} from 'node:fs';
            const {instantiate} = await import(process.argv[1]);
            const dir=process.argv[2], inputs=JSON.parse(read(0,'utf8'));
            let input, offset, output, atEOF;
            const guest=await instantiate(read(dir+'/module.wasm'), s=>output.push(Buffer.from(s)),{
                read(dest) {
                    const n=Math.min(input.length-offset,dest.length,997);
                    dest.set(input.subarray(offset,offset+n)); offset+=n;
                    if(n===0) atEOF=true;
                    return n;
                },
                write(data) {output.push(Buffer.from(data)); return 0;}
            });
            const run=guest.exports[JSON.parse(read(dir+'/module.json')).__run.symbol];
            for(const [hex,status,text] of inputs) {
                input=Buffer.from(hex,'hex'); offset=0; output=[]; atEOF=false;
                assert.equal(run(),status,'status for '+hex.slice(0,100));
                assert.equal(Buffer.concat(output).toString('hex'),text,'stdout for '+hex.slice(0,100));
                assert.equal(offset,input.length);
                assert(atEOF,'must finish reading before parse OOM');
            }
        """
        for engine in ('clang','direct'):
            with self.subTest(engine=engine):
                out=self.folder/engine
                if engine=='clang':
                    build(self.ir,out,target='wasm',optimize=True,wasm_memory_pages=2)
                else:
                    build_direct(self.ir,out,wasm_memory_pages=2)
                def check(cases):
                    encoded=[(wire.hex(),status,text.hex()) for wire,(status,text) in cases]
                    r=subprocess.run(['node','--input-type=module','-e',script,
                                      (ROOT/'runtime/js/wasm-runtime.mjs').as_uri(),out],
                                     input=json.dumps(encoded),text=True,capture_output=True,timeout=40)
                    self.assertEqual(r.returncode,0,r.stderr)
                check(self.cases)
                # The input slab fits; copying the large second value cannot
                # coexist with the still-live input in the two-page guest.
                large=b'a="one"\nb="'+b'x'*24000+b'"'
                self.assertEqual(oracle(large)[0],0)
                valid, duplicate = self.cases[:2]
                shadowed = large.replace(b'b="', b'a="', 1)
                bad_escape = shadowed[:-1] + b'\\q"'
                self.assertEqual(oracle(shadowed), diagnostic('duplicate-key',8,9))
                self.assertEqual(oracle(bad_escape), diagnostic('invalid-escape',24011,24013))
                # Give each large candidate the same heap history. The
                # allocator uses unsplit free blocks; a second large input
                # need not fit after prior smaller calls reuse those blocks.
                for wire, expected in [(large,(1,b'allocation failed\n')),
                                       (shadowed,oracle(shadowed)), (bad_escape,oracle(bad_escape))]:
                    check([valid,duplicate,(wire,expected),valid,duplicate,valid])
