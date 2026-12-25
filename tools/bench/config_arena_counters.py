"""Clock-free structural counters for the config-arena index workload.

Runs examples/config-arena-report.crk in the reference interpreter of a given
source tree and counts library work by Crank function, not by time:
index growths, key hashes, UTF-8 validations and bytes written into u8
buffers. Run as a child process with the tree to inspect:

    python3 -I config_arena_counters.py --root TREE --input FILE

It prints one JSON record of raw events; summarize() derives the per-entry
metrics against the oracle summary in the parent harness.
"""
import argparse
import importlib
import json
import re
import sys
from collections import Counter
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

PROGRAM = 'examples/config-arena-report.crk'
HASH = 'core.text.hash_bytes_unstable'
VALIDATE = 'core.utf8.validate'
# The parser was core:config_arena before it was core:config; an older tree has the first name.
MODULES = ('core.config', 'core.config_arena')
PARSE = frozenset(f'{module}.parse' for module in MODULES)
VALUES = frozenset(f'{module}.decode_value' for module in MODULES)
INDEX_MODULES = ('core.map', 'core.key_map')
MANGLED = re.compile(r'^(?:m\d+__)?(.*?)(?:__ct_\d+)?$')
FORMAT = 'unified.config-arena-counters.v1'


def qualified(fn, root):
    """Module-qualified name: mangled module ids and instantiations removed."""
    base = MANGLED.match(fn.value).group(1)
    path = Path(fn.token.file).resolve()
    try:
        module = path.relative_to(root).with_suffix('')
    except ValueError:
        module = Path(path.stem)
    return '.'.join(module.parts) + '.' + base


def growth(name):
    module, _, base = name.rpartition('.')
    return module in INDEX_MODULES and (base == 'rebuild_index' or base.startswith('rehash'))


def counting_interpreter(interpreter, root):
    class Counting(interpreter):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.stack, self.names = [], {}
            self.calls = Counter()
            self.validations = Counter()
            self.hashes = Counter()
            self.u8_by_function = Counter()
            self.u8_by_phase = Counter()
            self.index_sizes = []

        def invoke(self, fn, bindings=None, mapping=None):
            name = self.names.get(id(fn))
            if name is None:
                name = self.names[id(fn)] = qualified(fn, root)
            self.calls[name] += 1
            if name == VALIDATE:
                self.validations[len(bindings['bytes'].get())] += 1
            elif name == HASH:
                self.hashes['growth' if any(map(growth, self.stack)) else 'lookup'] += 1
            elif name.rpartition('.')[0] in INDEX_MODULES and name.rpartition('.')[2] == 'new':
                self.index_sizes.append(bindings['keys'].get())
            self.stack.append(name)
            try:
                return super().invoke(fn, bindings, mapping)
            finally:
                self.stack.pop()

        def wrote(self, count):
            if not count:
                return
            self.u8_by_function[self.stack[-1] if self.stack else '<entry>'] += count
            if PARSE.isdisjoint(self.stack):
                phase = 'outside_parse'
            else:
                phase = 'parse_keys' if VALUES.isdisjoint(self.stack) else 'parse_values'
            self.u8_by_phase[phase] += count

        def call(self, n):
            name, args = self.checker.call_parts(n)
            if name == 'buffer.push':
                element = args[0].children[0].attrs['resolved'].elem
                result = super().call(n)
                if getattr(element, 'name', None) == 'u8' and getattr(result, 'error', None) is None:
                    self.wrote(1)
                return result
            if name == 'byte_builder.append_slice':
                destination = self.ref(args[0].children[0]).get()
                before = len(destination)
                result = super().call(n)
                self.wrote(len(destination) - before)
                return result
            result = super().call(n)
            if name == 'clone':
                value = getattr(result, 'value', None)
                if getattr(value, 'element_type', None) is not None and value.element_type.name == 'u8':
                    self.wrote(len(value))
            return result
    return Counting


def count(root, wire, program=None):
    """Run the report (or program) once over wire in root's interpreter; return raw counts."""
    root = Path(root).resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    if (root / 'crank_lang').is_dir():
        from tools.checks.conformance import checked
        from crank_lang.interpreter.runtime import Interpreter
    else:  # a tree from before the packages
        checked = importlib.import_module('conformance').checked
        Interpreter = importlib.import_module('runtime').Interpreter
    ir = checked(Path(program) if program else root / PROGRAM)
    lines = []
    vm = counting_interpreter(Interpreter, root)(
        ir, lambda line: lines.append((line + '\n').encode()),
        limit=10**12, input_reader=lambda limit: wire, byte_writer=lines.append)
    result = vm.run()
    if getattr(result, 'error', None) is not None:
        raise RuntimeError('interpreter failed: ' + str(result.error))
    return {'format': FORMAT, 'status': result.value, 'stdout_hex': b''.join(lines).hex(),
            'input_bytes': len(wire), 'steps': vm.steps, 'live': vm.live,
            'calls': dict(sorted(vm.calls.items())),
            'validations_by_length': {str(k): v for k, v in sorted(vm.validations.items())},
            'hashes': dict(vm.hashes), 'index_initial_buckets': vm.index_sizes,
            'u8_bytes_by_function': dict(sorted(vm.u8_by_function.items())),
            'u8_bytes_by_phase': dict(vm.u8_by_phase)}


SUMMARY = re.compile(rb'^entries (\d+) section-bytes (\d+) key-bytes (\d+) value-bytes (\d+) digest \d+\n$')


def summarize(raw, expected):
    """Derive per-entry work counts; raw output must equal the oracle exactly."""
    status, stdout = expected
    if (raw['status'], bytes.fromhex(raw['stdout_hex'])) != (status, stdout) or raw['live']:
        raise AssertionError('counted interpreter run differs from the oracle')
    match = SUMMARY.match(stdout)
    if not match:
        raise ValueError('expected a parsed summary, not a diagnostic')
    entries, section, key, value = map(int, match.groups())
    lengths = {int(k): v for k, v in raw['validations_by_length'].items()}
    whole = lengths.get(raw['input_bytes'], 0)
    inserts = sum(lengths.values()) - whole
    composite = section + entries + key
    keys = raw['u8_bytes_by_phase'].get('parse_keys', 0)
    calls = raw['calls']
    growths = sum(v for k, v in calls.items() if growth(k))
    hashes = raw['hashes']
    per = (lambda x: x / entries) if entries else (lambda x: None)
    return {
        'entries': entries, 'section_bytes': section, 'key_bytes': key, 'value_bytes': value,
        'composite_key_bytes': composite,
        'index_initial_buckets': raw['index_initial_buckets'],
        'index_growths': growths,
        'key_hashes': hashes.get('growth', 0) + hashes.get('lookup', 0),
        'key_hashes_in_growth': hashes.get('growth', 0),
        'key_hashes_outside_growth': hashes.get('lookup', 0),
        'key_hashes_outside_growth_per_entry': per(hashes.get('lookup', 0)),
        'utf8_validations_whole_input': whole,
        'utf8_validations_other': inserts,
        'utf8_validations_per_insert': per(inserts),
        'utf8_validated_bytes_other': sum(k * v for k, v in lengths.items() if k != raw['input_bytes']),
        'key_bytes_copied': keys,
        'key_bytes_copied_per_entry': per(keys),
        'key_copies_per_composite_byte': keys / composite if composite else None,
        'value_bytes_copied': raw['u8_bytes_by_phase'].get('parse_values', 0),
        'u8_bytes_by_function': raw['u8_bytes_by_function'],
        'interpreter_steps': raw['steps'],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--input', type=Path, required=True)
    args = parser.parse_args(argv)
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 20000))
    print(json.dumps(count(args.root, args.input.read_bytes())))


if __name__ == '__main__':
    main()
