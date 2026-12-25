#!/usr/bin/env python3
"""Untimed standalone-runtime checks against Wasmtime; see docs/guides/portability.md."""
import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path
import platform
import subprocess
import sys
import tempfile

import wasmtime

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

from check_wasi import wasi_command  # noqa: E402


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def leb(data, at):
    value = shift = 0
    while True:
        byte = data[at]
        at += 1
        value |= (byte & 0x7f) << shift
        if not byte & 0x80:
            return value, at
        shift += 7


def memory_limits(path):
    """Decode the module's memory section without executing it: [(initial, maximum or None)]."""
    data = path.read_bytes()
    if data[:8] != b'\0asm\1\0\0\0':
        raise AssertionError('not a version 1 Wasm module')
    at, limits = 8, []
    while at < len(data):
        section = data[at]
        size, at = leb(data, at + 1)
        end = at + size
        if section == 5:
            count, cursor = leb(data, at)
            for _ in range(count):
                flag = data[cursor]
                minimum, cursor = leb(data, cursor + 1)
                maximum = None
                if flag & 1:
                    maximum, cursor = leb(data, cursor)
                limits.append((minimum, maximum))
        at = end
    return limits


class Guest:
    """Small synchronous integer/byte host for this explicit fixture corpus."""
    def __init__(self, path):
        self.store = wasmtime.Store()
        module = wasmtime.Module.from_file(self.store.engine, str(path / 'module.wasm'))
        self.abi = json.loads((path / 'module.json').read_text())
        self.input = b''
        self.offset = 0
        self.output = bytearray()
        self.errors = bytearray()
        self.active = False
        self.consumed = 0
        self.memory_limits = memory_limits(path / 'module.wasm')

        def span(caller, ptr, length):
            memory = caller.get('memory')
            ptr, length = ptr & 0xffffffff, length & 0xffffffff
            if memory is None or ptr + length > memory.data_len(caller):
                raise RuntimeError('invalid host memory range')
            return memory, ptr, length

        def write(caller, ptr, length):
            memory, ptr, length = span(caller, ptr, length)
            self.output.extend(memory.read(caller, ptr, ptr + length))

        def write_bytes(caller, ptr, length):
            write(caller, ptr, length)
            return 0

        def write_error(caller, ptr, length):
            memory, ptr, length = span(caller, ptr, length)
            self.errors.extend(memory.read(caller, ptr, ptr + length))
            return 0

        def read(caller, ptr, length):
            memory, ptr, length = span(caller, ptr, length)
            chunk = self.input[self.offset:self.offset + min(length, 257)]
            memory.write(caller, chunk, ptr)
            self.offset += len(chunk)
            return len(chunk)

        def integer(caller, value, unsigned):
            if unsigned:
                value &= (1 << 64) - 1
            self.output.extend(str(value).encode('ascii'))

        handlers = {'read': read, 'write': write, 'write_bytes': write_bytes,
                    'write_error': write_error, 'integer': integer}
        imports = []
        for item in module.imports:
            if item.module != 'env' or item.name not in handlers:
                raise RuntimeError(f'unhandled import {item.module}.{item.name}')
            imports.append(wasmtime.Func(self.store, item.type, handlers[item.name],
                                         access_caller=True))
        self.instance = wasmtime.Instance(self.store, module, imports)

    def call(self, name='__run', args=(), data=b''):
        if self.active:
            raise RuntimeError('reentrant invocation')
        self.input, self.offset, self.output, self.errors = data, 0, bytearray(), bytearray()
        self.active = True
        try:
            value = self.instance.exports(self.store)[self.abi[name]['symbol']](self.store, *args)
            return value, bytes(self.output)
        finally:
            self.consumed = self.offset
            self.active = False


TRAP_SOURCE = """module t.trap

export extern "C" fn at(i: usize) -> i32 {
    let values = [3]i32 { 1, 2, 3 }
    return values[i]
}
export extern "C" fn ok() -> i32 { return 7 }
"""

GROUPS = ('growable', 'bounded', 'bounded-oom', 'foundation', 'fixed-region', 'readonly', 'trap', 'wasi-files', 'showcase',
          'component')
SAMPLE = b'entries 5 section-bytes 20 key-bytes 27 value-bytes 34 digest 59794\n'
MALFORMED = b'error duplicate-key bytes 41 45\n'
CONFIG_FILES = [('sample.cfg', 0, SAMPLE), ('malformed.cfg', 1, MALFORMED)]
ALLOCATION_FAILED = (1, b'allocation failed\n')

# Exact stdout/status pinned from the reference interpreter when the corpus was written.
GROWABLE = [
    ('examples/storage-collections.crk', b'123\n'),
    ('examples/owning-rows.crk',
     b'rows 3 capacity 4 live 4\npass 1 score 40\npass 2 score 40\nrefused, live 0\n'
     b'popped live 4\npopped group cells 3 name 7\nremaining rows 1 capacity 4\n'),
    ('examples/record-destructure.crk',
     b'bytes 4 live 1\nsplit 17 live 0\nfailed, live 0\npair 3 4 99 live 0\n'),
    ('examples/scoped-alias.crk',
     b'scalars 16\nnested 81 live 0\nrows 310 live 0\ndeferred 1007\n'),
    ('examples/text-validate.crk',
     b'len 14 first 72 live 1\neq true false false\nrange error, live 1\nslice rejected, live 1\n'
     b'bytes rejected, live 1\nempty 0 true\nfrom_bytes 2 75\nround trip 14 0 live 1\n'),
    ('examples/map-words.crk',
     b'grow sum 1226 live 0\ncollisions sum 36 live 0\nduplicate, live same true\n'
     b'invalid key, live same true\nowning len 6 live 0\nempty 0\ntoo large\n'),
    ('benchmarks/config/config-report.crk', CONFIG_FILES),
    ('benchmarks/config-hashed/config-hashed-report.crk', CONFIG_FILES),
]
# A fixed linear-memory ceiling (--wasm-memory-pages). Kept apart from the growable corpus.
BOUNDED = [
    ('examples/bounded-memory.crk', 2, [('__run', 0, b''), ('arena_probe', 7, b''), ('live', 0, b'')]),
]
BOUNDED_OOM = ('benchmarks/config-hashed/config-hashed-report.crk', 6)
FOUNDATIONS = [
    ('tests/pass/fixed-region.crk', b'47\n', 47),
    ('tests/pass/key-policy.crk', b'38\n', 38),
    ('tests/pass/allocator-authority.crk', b'43\n', 43),
    ('examples/owning-key-policies.crk', b'42\n', 42),
]
# Read-only descriptors/results use the existing internal ABI. These examples
# assert zero live allocations before emitting their exact CLI output.
READONLY = [
    ('examples/readonly-views.crk', b'readonly 42\n'),
    ('examples/borrowed-lookup.crk', b'borrowed lookup 5\n'),
    ('examples/owning-slices.crk', b'owning slices 9\n'),
]
READONLY_INPUT = bytes(range(256)) * 3
READONLY_INPUT_OUTPUT = b'readonly input 768 32399\n'
READONLY_INPUT_SOURCE = '''import "base:mem"
import "core:io"
error Error { include mem.Error, include io.Error, Empty = "empty" }
fn reserve(comptime T:Type,n:usize)->mem.Error!Buffer(T){ mut heap = system_allocator() return buffer.reserve(T,mut heap,n)}
fn head(values:[]Buffer(u8))->Error!ref Buffer(u8){
    if values.len==0 {fail Error.Empty}
    return ref values[0]
}
fn forward(values:[]Buffer(u8))->Error!ref Buffer(u8){return head(values)}
fn bytes(value:ref Buffer(u8))->[]u8{return view(value)}
type Summary{length:usize,digest:u32}
fn work()->Error!Summary using IO {
    mut heap = system_allocator()
    let input=try io.read_all(mut heap)
    mut items=try reserve(Buffer(u8),1) try buffer.push(mut items,move input)
    let view=view(items) let first=try forward(view[0..1])
    let borrowed=bytes(first)
    mut sum:u32=0
    for byte in borrowed {sum=(sum+byte as u32)%65521}
    return Summary{length:borrowed.len,digest:sum}
}
export extern "C" fn live()->usize{return live_allocations()}
fn main(host:Host)->Error!void {
    with IO=stdio(host) {
        let result=try work()
        assert_equal(live_allocations(),0)
        print("readonly input",result.length,result.digest)
    }
    return
}
'''

FIXED_NESTED_SOURCE = '''import "core:map"
import "core:owned_list"
import "core:set"
import "core:text"
import "core:text" as core_text
import "base:mem"
error Error { include mem.ArenaError, include mem.PopError, include map.Error, include core_text.Error }
fn work()->Error!i32 {
    mut raw=BACKING mut a=try arena_from_slice(mut raw)
    mut table=try map.new(i32,mut a,1)
    mut key:u8=0 while key<3 {
        try map.add(i32,mut table,view([1]u8{97+key}),key as i32)
        key+=1
    }
    assert_equal(try map.get(i32,table,view([1]u8{99})),2)
    mut list=try owned_list.with_capacity(Buffer(u8),mut a,0)
    mut child=try buffer.reserve(u8,mut a,1) try buffer.push(mut child,11 as u8)
    try owned_list.push(Buffer(u8),mut list,move child)
    let item=try owned_list.pop(Buffer(u8),mut list) assert_equal(item[0],11 as u8)
    mut words=try set.new(mut a,1)
    assert(try set.insert(mut words,view([1]u8{120})))
    assert(set.contains(words,view([1]u8{120})))
    let word=try text.from_slice(mut a,view([2]u8{65,66}))
    let bytes=core_text.into_bytes(move word) assert_equal(bytes[1],66 as u8)
    mut bb=try byte_builder.with_capacity(mut a,0)
    try byte_builder.append_slice(mut bb,view([1]u8{42}))
    let out=byte_builder.into_bytes(move bb) let answer=out[0] as i32
    arena_reset(mut a) return answer
}
export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
export extern "C" fn live()->usize {return live_allocations()}
'''.replace('BACKING', '[1024]u8{' + ','.join(['85'] * 1024) + '}')


# Arguments for the --wasi fixture, each run on a fresh tree (wasi_tree) with only its
# inner directory given to the module, and the exact output.
WASI_FILES = 'tests/fixtures/wasi-files.crk'
WASI_CASES = [
    ('rplain.txt', b'plain\n\n'), ('fsub/deep.txt', b'deep\n\n'), ('dsub', b'deep\n\n'), ('lsub', b'fdeep.txt\nlup\n\n'),
    ('cplain.txt', b'new\n\n'), ('csub/made', b'new\n\n'), ('nmade', b'new\n\n'), ('nplain.txt', b'Failure.AlreadyExists\n'),
    ('rmissing', b'Failure.NotFound\n'), ('rsub', b'Failure.IsDirectory\n'), ('rplain.txt/x', b'Failure.NotDirectory\n'),
    ('r../outside/secret', b'Failure.NotGranted\n'), ('r/etc/passwd', b'Failure.NotGranted\n'),
    ('c../outside/secret', b'Failure.PathEscapes\n'), ('rlink', b'Failure.SymbolicLink\n'), ('flink', b'Failure.SymbolicLink\n'),
    ('clink', b'Failure.SymbolicLink\n'), ('rsub/up/secret', b'Failure.SymbolicLink\n'), ('dsub/up', b'Failure.SymbolicLink\n'),
    ('pplain.txt', b'next\n\n'), ('plink', b'Failure.SymbolicLink\n'), ('psub/up/secret', b'Failure.SymbolicLink\n'), ('knew', b'\n'),
    ('xplain.txt', b'\n'), ('xsub/up', b'\n'), ('xsub/up/secret', b'Failure.SymbolicLink\n'), ('zsub', b'Failure.NotEmpty\n'),
    ('mplain.txt>sub/deep.txt', b'\n'), ('mplain.txt>sub/up/secret', b'Failure.SymbolicLink\n'), ('s', b'Failure.SyncUnsupported\n'),
    ('aplain.txt', b'plain\nmore\n\n'), ('amade', b'more\n\n'),
]


# Programs that get their sample folder in the first round and no folder in the second.
SHOWCASES = {'applications/link_check/main.crk': ([], 1), 'applications/search/main.crk': (['pump'], 0),
             'applications/kv/main.crk': (['plants.kv', 'list'], 0)}


def showcase_rounds(root, source):
    """Arguments, folder, and the expected status, output and errors of each round."""
    application = (root / source).parent
    words, status = SHOWCASES[source]
    return [(words, application / 'sample', status, (application / 'sample.txt').read_bytes(), b''),
            (words, None, 2, b'', f'{application.name}: the host gives the program no file access\n'.encode())]


def wasi_tree(folder):
    root = folder / 'given'
    (root / 'sub').mkdir(parents=True)
    (folder / 'outside').mkdir()
    (folder / 'outside/secret').write_bytes(b'secret\n')
    (root / 'plain.txt').write_bytes(b'plain\n')
    (root / 'sub/deep.txt').write_bytes(b'deep\n')
    (root / 'link').symlink_to('../outside/secret')
    (root / 'sub/up').symlink_to('../../outside')
    return root


def big_config():
    return b''.join(b'k%06d = "v"\n' % i for i in range(40000))


COMPONENT_SOURCE = '''extern "C" type Wide { tag: u8, size: usize, half: f32 }
error ParseError { Empty = "empty", TooLong = "too long" }

export extern "C" fn checksum(data: []u8) -> u32 {
    mut low: u32 = 1
    mut high: u32 = 0
    for byte in data {
        low = (low + (byte as u32)) % 65521
        high = (high + low) % 65521
    }
    return high * 65536 + low
}

export extern "C" fn grow(w: Wide, by: usize) -> Wide { return Wide { tag: w.tag + 1, size: w.size + by, half: w.half / 2.0 } }

export extern "C" fn parse(text: []u8) -> ParseError!u32 {
    if text.len == 0 { fail ParseError.Empty }
    if text.len > 4 { fail ParseError.TooLong }
    return text.len as u32
}
'''
COMPONENT_ERRORS = (('Empty', 'empty'), ('TooLong', 'too-long'))  # in Crank, in the world
# (export, arguments, result): the one table that the interpreter, native through module.h and both components answer to.
# A list is bytes, a record a dict, and an E!T ('ok', value) or ('error', case), the case being the code minus 1.
COMPONENT_CASES = (
    ('checksum', (b'Wikipedia',), 300286872), ('checksum', (b'',), 1),
    ('grow', ({'tag': 7, 'size': 1 << 40, 'half': 3.0}, 2), {'tag': 8, 'size': (1 << 40) + 2, 'half': 1.5}),
    ('parse', (b'abc',), ('ok', 3)), ('parse', (b'',), ('error', 0)), ('parse', (b'toolong',), ('error', 1)))


def component_line(value):
    """One result as the text that every side is compared by."""
    if isinstance(value, dict): return ' '.join(format(item, 'g') if isinstance(item, float) else str(item) for item in value.values())
    return ' '.join(map(str, value)) if isinstance(value, tuple) else str(value)


def component_crank_tests():
    """The table as tests of the source, for the interpreter."""
    tests = []
    for number, (name, arguments, expected) in enumerate(COMPONENT_CASES):
        if name == 'checksum': body = f'assert_equal(checksum("{arguments[0].decode()}"), {expected} as u32)'
        elif name == 'grow':
            record, by = arguments
            body = (f'let before: usize = {record["size"]}\n    let after: usize = {expected["size"]}\n'
                    f'    let w = grow(Wide {{ tag: {record["tag"]}, size: before, half: {record["half"]} }}, {by})\n'
                    f'    assert_equal(w.tag, {expected["tag"]} as u8)\n    assert_equal(w.size, after)\n'
                    f'    assert_equal(w.half, {expected["half"]} as f32)')
        elif expected[0] == 'ok':
            body = f'assert_equal(parse("{arguments[0].decode()}") catch |e| {{ assert(false) return }}, {expected[1]} as u32)'
        else:
            body = (f'let value = parse("{arguments[0].decode()}") catch |e| {{ assert(e == ParseError.{COMPONENT_ERRORS[expected[1]][0]}) return }}\n'
                    '    assert(false)')
        tests.append(f'test "case {number}" {{\n    {body}\n}}\n')
    return '\n'.join(tests)


def component_host_link(native):
    """Return the host path and linker inputs for the generated shared library."""
    if sys.platform != 'win32':
        return native.parent / 'host', [str(native / 'module.so'), f'-Wl,-rpath,{native}']
    # The COFF build deliberately publishes a DLL without an import library.
    # Link the C consumer to its named exports and put it next to the DLL.
    machine = {'amd64': 'x64', 'x86_64': 'x64', 'arm64': 'arm64', 'aarch64': 'arm64'}[platform.machine().lower()]
    exports = sorted({name for name, _, _ in COMPONENT_CASES})
    (native / 'host.def').write_text('LIBRARY module.so\nEXPORTS\n' + '\n'.join(exports) + '\n', encoding='ascii')
    subprocess.run(['lld-link', '/lib', f'/machine:{machine}', '/def:host.def', '/out:host.lib'],
                   cwd=native, check=True, timeout=60)
    return native / 'host.exe', ['-fuse-ld=lld', str(native / 'host.lib')]


def component_c_host():
    """The table as a C program over module.h that prints one line per case."""
    lines = ['#include <inttypes.h>', '#include <stdio.h>', '#include "module.h"', 'int main(void) {']
    for name, arguments, _ in COMPONENT_CASES:
        if name == 'grow':
            record, by = arguments
            lines.append(f'    {{ struct Wide w = grow((struct Wide){{{record["tag"]}, {record["size"]}u, {record["half"]}f}}, {by}); '
                         'printf("%u %zu %g\\n", (unsigned)w.tag, w.size, (double)w.half); }')
            continue
        text = f'(const uint8_t *)"{arguments[0].decode()}", {len(arguments[0])}'
        if name == 'checksum': lines.append(f'    printf("%" PRIu32 "\\n", checksum({text}));')
        else: lines.append(f'    {{ uint32_t value = 0; int32_t code = parse({text}, &value); '
                           'if (code) printf("error %d\\n", (int)code - 1); else printf("ok %" PRIu32 "\\n", value); }')
    return '\n'.join([*lines, '    return 0;', '}', ''])


class ComponentGuest:
    """One instance of module.component.wasm; call gives a result in the form of COMPONENT_CASES."""
    def __init__(self, path):
        from wasmtime import component
        engine = wasmtime.Engine()
        self.store = wasmtime.Store(engine)
        self.instance = component.Linker(engine).instantiate(self.store, component.Component.from_file(engine, str(path / 'module.component.wasm')))

    def call(self, name, arguments):
        import types
        function = self.instance.get_func(self.store, name)
        try: value = function(self.store, *(types.SimpleNamespace(**a) if isinstance(a, dict) else a for a in arguments))
        finally: function.post_return(self.store)
        if name == 'parse':
            labels = [label for _, label in COMPONENT_ERRORS]
            return ('error', labels.index(value)) if value in labels else ('ok', value)
        return value if isinstance(value, int) else dict(vars(value))


def build(root, source, backend, out, pages=None, profile=None, wasi=False, component=False):
    command = [sys.executable, str(root / 'crank'), 'build', str(source),
               '--target', 'wasm', '--wasm-backend', backend, '-o', str(out)]
    if profile != 'freestanding':
        command.append('--release')
    if wasi:
        command.append('--wasi')
    if component:
        command.append('--component')
    if pages:
        command += ['--wasm-memory-pages', str(pages)]
    if profile:
        command += ['--profile', profile]
    result = subprocess.run(command, cwd=root, capture_output=True, timeout=180)
    if result.returncode:
        raise RuntimeError(f'build failed ({result.returncode}): {command!r}\n'
                           + result.stdout.decode(errors='replace')
                           + result.stderr.decode(errors='replace'))
    return command


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check(label, actual, expected):
    if actual != expected:
        raise AssertionError((label, actual, expected))


def git(root, *args):
    return subprocess.run(['git', *args], cwd=root, check=True, capture_output=True, text=True).stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler-root', type=Path, default=ROOT)
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'outputs/wasmtime-check-v4')
    parser.add_argument('--group', action='append', choices=GROUPS,
                        help='validate only selected groups; repeat to select several')
    args = parser.parse_args()
    selected = set(args.group or GROUPS)
    root, dest = args.compiler_root.resolve(), args.output_dir.resolve()
    if (dest / 'report.json').exists():
        raise SystemExit(f'{dest} already holds evidence; choose a fresh --output-dir')
    sources = sorted(root.glob('crank_lang/**/*.py')) + sorted((root / 'core').glob('*.crk')) + sorted(root.glob('runtime/c/c_*runtime*.h'))
    sources += [root / 'scripts/check_wasmtime.py', root / 'docs/guides/portability.md']
    sources += [root / name for name, _ in GROWABLE] + [root / name for name, _, _ in BOUNDED]
    sources += [root / name for name, _, _ in FOUNDATIONS]
    sources += [root / name for name, _ in READONLY]
    sources += [root / 'tests/test_wasmtime_runner.py', root / 'scripts/check_wasi.py', root / WASI_FILES]
    sources += [path for name in SHOWCASES for path in (root / name).parent.rglob('*') if path.is_file()]
    sources += [root / 'examples/config' / name for name, _, _ in CONFIG_FILES]
    sources = sorted(set(sources))
    pins = {str(p.relative_to(root)): sha(p) for p in sources}
    tracked = [str(p.relative_to(root)) for p in sources]
    dirty = git(root, 'status', '--porcelain', '--', *tracked).splitlines()
    head = git(root, 'rev-parse', 'HEAD').strip()
    big = big_config()
    evidence = {'format': 'unified.wasmtime-check.v4',
                'compiler_commit': head,
                'sources_dirty_vs_commit': dirty,
                'wasmtime': importlib.metadata.version('wasmtime'),
                'wasmtime_module': wasmtime.__file__,
                'oom_input': {'bytes': len(big), 'sha256': digest(big)},
                'host': platform.platform(), 'machine': platform.machine(), 'python': sys.version,
                'unsupported': ['floating-point host formatting', 'WASI beyond files and standard streams', 'post-trap recovery',
                                'real ARM64 hardware (deferred to published GitHub Actions)'],
                'sources': pins, 'selected_groups': sorted(selected), 'variants': []}
    config_inputs = [(name, status, out, (root / 'examples/config' / name).read_bytes())
                     for name, status, out in CONFIG_FILES]

    def run_group(group, backend, source, pages, schedule, profile=None):
        out = dest / backend / group / Path(source).stem
        command = build(root, root / source, backend, out, pages, profile)
        guest = Guest(out)
        # Growable modules declare no maximum; bounded ones declare exactly the requested ceiling.
        wanted = [(pages, pages)] if pages else None
        proof = None
        if profile == 'freestanding':
            sys.path.insert(0, str(root))
            from crank_lang.backends.shared.resource_profile import verify_freestanding_wasm
            proof = verify_freestanding_wasm((out / 'module.wasm').read_bytes(), fixed_memory=True)
            if len(guest.memory_limits) != 1 or guest.memory_limits[0][0] != guest.memory_limits[0][1]:
                raise AssertionError((backend, source, 'fixed memory', guest.memory_limits))
        elif pages:
            check((backend, source, 'memory'), guest.memory_limits, wanted)
        else:
            if len(guest.memory_limits) != 1 or guest.memory_limits[0][1] is not None:
                raise AssertionError((backend, source, 'growable maximum', guest.memory_limits))
        calls = []
        for repeat in range(3):  # same instance, three rounds
            for name, data, expected in schedule:
                actual = guest.call(name, data=data)
                check((backend, source, name, repeat), actual, expected)
                record = {'export': name, 'status': actual[0], 'output_sha256': digest(actual[1]),
                          'input_bytes': len(data), 'input_sha256': digest(data),
                          'consumed_bytes': guest.consumed, 'round': repeat, 'args': []}
                if expected == ALLOCATION_FAILED:
                    # An incomplete read is evidence of a read-phase failure; a complete read
                    # does not show which phase ran out of memory, so none is claimed.
                    record['failed_phase'] = 'read' if guest.consumed < len(data) else 'unknown'
                elif guest.consumed != len(data):
                    raise AssertionError((backend, source, name, repeat, guest.consumed, len(data)))
                calls.append(record)
        evidence['variants'].append({'group': group, 'backend': backend, 'source': source,
                                     'pages': pages, 'profile': profile or 'hosted', 'binary_proof': proof,
                                     'memory_limits': guest.memory_limits,
                                     'command': command,
                                     'sha256': sha(out / 'module.wasm'), 'checked_calls': len(calls),
                                     'calls': calls})
        print(f'{group}/{backend}/{Path(source).stem}: {len(calls)} checked calls')

    for backend in ('direct', 'clang'):
        for source, expected in (GROWABLE if 'growable' in selected else []):
            if isinstance(expected, bytes):
                schedule = [('__run', b'', (0, expected))]
            else:
                schedule = [('__run', data, (status, out)) for _, status, out, data in config_inputs]
            run_group('growable', backend, source, None, schedule)
        for source, pages, probes in (BOUNDED if 'bounded' in selected else []):
            run_group('bounded', backend, source, pages,
                      [(name, b'', (value, out)) for name, value, out in probes])
        # Language-level allocation failure inside a fixed budget, then recovery on the SAME instance.
        source, pages = BOUNDED_OOM
        small, bad = config_inputs[0][3], config_inputs[1][3]
        if 'bounded-oom' in selected: run_group('bounded-oom', backend, source, pages,
                  [('__run', small, (0, SAMPLE)), ('__run', big_config(), ALLOCATION_FAILED),
                   ('__run', small, (0, SAMPLE)), ('__run', bad, (1, MALFORMED)),
                   ('__run', small, (0, SAMPLE))])

        if 'foundation' in selected:
            for source, expected, probe in FOUNDATIONS:
                run_group('foundation', backend, source, None,
                          [('__run', b'', (0, expected)), ('probe', b'', (probe, b''))])
        if 'readonly' in selected:
            for source, expected in READONLY:
                run_group('readonly', backend, source, None,
                          [('__run', b'', (0, expected))])
            fixture = dest / 'readonly-input.crk'
            fixture.parent.mkdir(parents=True, exist_ok=True)
            fixture.write_text(READONLY_INPUT_SOURCE)
            evidence['readonly_input_source_sha256'] = sha(fixture)
            run_group('readonly', backend, str(fixture), 3,
                      [('__run', b'', (0, b'readonly input 0 0\n')),
                       ('__run', READONLY_INPUT, (0, READONLY_INPUT_OUTPUT)),
                       ('__run', big, ALLOCATION_FAILED),
                       ('__run', READONLY_INPUT, (0, READONLY_INPUT_OUTPUT)),
                       ('live', b'', (0, b''))])
        if 'fixed-region' in selected:
            fixture = dest / 'fixed-region-nested.crk'
            fixture.parent.mkdir(parents=True, exist_ok=True)
            fixture.write_text(FIXED_NESTED_SOURCE)
            evidence['fixed_region_source_sha256'] = sha(fixture)
            run_group('fixed-region', backend, str(fixture), None,
                      [('probe', b'', (42, b'')), ('live', b'', (0, b''))], 'freestanding')

    for backend in (('direct', 'clang') if 'wasi-files' in selected else ()):
        out = dest / backend / 'wasi-files'
        command = build(root, root / WASI_FILES, backend, out, wasi=True)
        calls = []
        for case, expected in WASI_CASES:
            with tempfile.TemporaryDirectory(prefix='crank-wasi-files-') as folder:
                given = wasi_tree(Path(folder))
                run = subprocess.run(wasi_command(out / 'module.wasm', [case], folder=given), stdin=subprocess.DEVNULL,
                                     capture_output=True, timeout=60)
                check((backend, case), (run.returncode, run.stdout), (0, expected))
                check((backend, case, 'outside'), {p.name: p.read_bytes() for p in (Path(folder) / 'outside').iterdir()},
                      {'secret': b'secret\n'})
            calls.append({'export': '_start', 'args': [case], 'status': run.returncode, 'output_sha256': digest(run.stdout),
                          'input_bytes': 0, 'input_sha256': digest(b''), 'round': 0})
        evidence['variants'].append({'group': 'wasi-files', 'backend': backend, 'source': WASI_FILES,
                                     'command': command, 'sha256': sha(out / 'module.wasm'),
                                     'checked_calls': len(calls), 'calls': calls})
        print(f'wasi-files/{backend}: {len(calls)} checked calls')

    for source, backend in ([(s, b) for s in SHOWCASES for b in ('direct', 'clang')] if 'showcase' in selected else ()):
        name = Path(source).parent.name
        out = dest / backend / name
        command = build(root, root / source, backend, out, wasi=True)
        calls = []
        for number, (words, given, *expected) in enumerate(showcase_rounds(root, source)):
            run = subprocess.run(wasi_command(out / 'module.wasm', words, folder=given), stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=60)
            check((backend, source, number), [run.returncode, run.stdout, run.stderr], expected)
            calls.append({'export': '_start', 'args': words, 'status': run.returncode, 'output_sha256': digest(run.stdout),
                          'folder': given and str(given.relative_to(root)),
                          'input_bytes': 0, 'input_sha256': digest(b''), 'round': number})
        evidence['variants'].append({'group': 'showcase', 'backend': backend, 'source': source,
                                     'command': command, 'sha256': sha(out / 'module.wasm'),
                                     'checked_calls': len(calls), 'calls': calls})
        print(f'showcase/{name}/{backend}: {len(calls)} checked calls')

    # Fresh-instance trap parity: one trapping call per instance; nothing runs after a trap.
    trap_dir = dest / 'trap'
    trap_dir.mkdir(parents=True, exist_ok=True)
    trap_source = trap_dir / 'trap.crk'
    trap_source.write_text(TRAP_SOURCE)
    evidence['trap_source_sha256'] = sha(trap_source)
    for backend in (('direct', 'clang') if 'trap' in selected else ()):
        out = trap_dir / backend
        command = build(root, trap_source, backend, out)
        calls = []
        guest = Guest(out)
        actual = guest.call('ok'); check((backend, 'ok'), actual, (7, b''))
        calls.append({'export':'ok','args':[],'status':actual[0],'output_sha256':digest(actual[1]),
                      'input_bytes':0,'input_sha256':digest(b''),'round':0})
        actual = guest.call('at', (2,)); check((backend, 'in-bounds'), actual, (3, b''))
        calls.append({'export':'at','status':actual[0],'output_sha256':digest(actual[1]),
                      'input_bytes':0,'input_sha256':digest(b''),'round':0,'args':[2]})
        try:
            guest.call('at', (3,))
        except wasmtime.Trap as trap:
            check((backend, 'trap-code'), trap.trap_code, wasmtime.TrapCode.UNREACHABLE)
            calls.append({'export':'at','trap_code':'UNREACHABLE','input_bytes':0,
                          'input_sha256':digest(b''),'round':0,'args':[3]})
        else:
            raise AssertionError((backend, 'out-of-bounds index did not trap'))
        evidence['variants'].append({'group': 'trap', 'backend': backend, 'source': 'trap.crk',
                                     'command': command, 'sha256': sha(out / 'module.wasm'),
                                     'checked_calls': 3, 'calls': calls,
                                     'trap_code': 'UNREACHABLE'})
        print(f'trap/{backend}: 3 checked calls')

    # The component world: one table of calls answered alike by the interpreter, native through module.h and both components.
    if 'component' in selected:
        folder = dest / 'component'
        folder.mkdir(parents=True, exist_ok=True)
        component_source = folder / 'component.crk'
        component_source.write_text(COMPONENT_SOURCE)
        expected = [component_line(value) for _, _, value in COMPONENT_CASES]
        tested = folder / 'tested.crk'
        tested.write_text(COMPONENT_SOURCE + '\n' + component_crank_tests())
        run = subprocess.run([sys.executable, str(root / 'crank'), 'test', str(tested)], cwd=root, capture_output=True, text=True, timeout=180)
        check(('component', 'interpreter'), (run.returncode, run.stdout + run.stderr if run.returncode else ''), (0, ''))
        native = folder / 'native'
        run = subprocess.run([sys.executable, str(root / 'crank'), 'build', str(component_source), '--target', 'native', '-o', str(native)],
                             cwd=root, capture_output=True, text=True, timeout=180)
        if run.returncode: raise RuntimeError('component: the native build failed\n' + run.stdout + run.stderr)
        (folder / 'host.c').write_text(component_c_host())
        host, link = component_host_link(native)
        run = subprocess.run(['clang', '-std=c11', '-Wall', '-Werror', f'-I{native}', str(folder / 'host.c'),
                              *link, '-o', str(host)], capture_output=True, text=True, timeout=180)
        if run.returncode: raise RuntimeError('component: the C host failed to build\n' + run.stdout + run.stderr)
        run = subprocess.run([str(host)], capture_output=True, text=True, timeout=60)
        check(('component', 'native'), (run.returncode, run.stdout.splitlines()), (0, expected))
        evidence['component'] = {'source_sha256': sha(component_source), 'expected': expected, 'interpreter_tests': len(COMPONENT_CASES),
                                 'native_lines': run.stdout.splitlines()}
        for backend in ('direct', 'clang'):
            out = folder / backend
            command = build(root, component_source, backend, out, component=True)
            guest, calls = ComponentGuest(out), []
            for number, (name, arguments, value) in enumerate(COMPONENT_CASES):
                actual = guest.call(name, arguments)
                check((backend, 'component', number), actual, value)
                calls.append({'export': name, 'args': [], 'input_bytes': 0, 'input_sha256': digest(b''), 'round': number,
                              'value': component_line(value)})
            evidence['variants'].append({'group': 'component', 'backend': backend, 'source': 'component.crk', 'command': command,
                                         'sha256': sha(out / 'module.component.wasm'), 'checked_calls': len(calls), 'calls': calls})
            print(f'component/{backend}: {len(calls)} checked calls')

    if pins != {str(p.relative_to(root)): sha(p) for p in sources}:
        raise RuntimeError('compiler or fixture sources changed during validation')
    after = {'head': git(root, 'rev-parse', 'HEAD').strip(),
             'dirty': git(root, 'status', '--porcelain', '--', *tracked).splitlines()}
    if after != {'head': head, 'dirty': dirty}:
        raise RuntimeError(f'repository state changed during validation: {after}')
    evidence['post_run_git'] = after
    evidence['post_hashes_verified'] = True
    dest.mkdir(parents=True, exist_ok=True)
    (dest / 'report.json').write_text(json.dumps(evidence, indent=2) + '\n')


if __name__ == '__main__':
    main()
