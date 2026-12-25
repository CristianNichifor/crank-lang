#!/usr/bin/env python3
"""Random programs about SIMD vectors and masks, compared with a Python model of each lane.

    python3 tools/checks/simd_programs.py --seeds 0:40
    python3 tools/checks/simd_programs.py --seed 7 --show

Each program has a function for every shape. It takes slices, so that the values are not
constants of the program, and forms vectors at every position up to the last element. The lanes
are limits of the type, NaNs with a payload, infinities, subnormals and both zeros. Vectors go
through every operation of base:simd, core:simd_int, core:simd_float and core:simd_mask, and
through loops, branches, records, arrays, buffers, closures and calls. Floats are printed as bits; a
computed NaN has no fixed bits, so of such a lane only that it is a NaN is printed.
"""
import ctypes
import math
from pathlib import Path
import random
import struct
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from crank_lang.integer_types import INTEGER_TYPES  # noqa: E402
from tools.checks import number_programs  # noqa: E402

BACKENDS = ('native', 'vectors', 'release', 'clang-wasm', 'direct-wasm')
LANES = [*(name for name in INTEGER_TYPES if name != 'usize'), 'f32', 'f64']
STATEMENTS = 26
NAN = None  # a computed NaN: its sign and payload are not specified
PRELUDE = '''import "base:mem"
import "base:simd"
import "core:float"
import "core:simd_float" as vf
import "core:simd_int" as vi
import "core:simd_mask" as vm
error E { include mem.Error, Odd = "odd" }
'''


class Float:
    """The lanes of a float type as bits."""
    def __init__(self, name):
        self.bits = int(name == 'f64') * 32 + 32
        self.pack, self.code = ('<d', '<Q') if self.bits == 64 else ('<f', '<I')
        self.sign = 1 << self.bits - 1
        self.infinity = 0x7ff << 52 if self.bits == 64 else 0xff << 23

    def value(self, bits): return math.nan if bits is NAN else struct.unpack(self.pack, struct.pack(self.code, bits))[0]

    def store(self, value):
        """Round to the type; the products and quotients of two f32 are exact enough in f64 to round once more."""
        if value != value: return NAN
        if self.bits == 32: value = ctypes.c_float(value).value
        return struct.unpack(self.code, struct.pack(self.pack, value))[0]

    def nan(self, bits): return bits is NAN or bits & ~self.sign > self.infinity

    def binary(self, operation, a, b):
        x, y = self.value(a), self.value(b)
        if operation == 'add': return self.store(x + y)
        if operation == 'sub': return self.store(x - y)
        if operation == 'mul': return self.store(x * y)
        if operation == 'div':
            if y: return self.store(x / y)
            if x != x or not x: return NAN
            return self.infinity | (self.sign if math.copysign(1, x) != math.copysign(1, y) else 0)
        if operation == 'select_less': return b if y < x else a
        if x != x or y != y: return NAN
        if x == y: return a | b if operation == 'min' else a & b  # the same bits, or the two zeros
        return a if (x < y) == (operation == 'min') else b


class Integer:
    def __init__(self, name):
        row = INTEGER_TYPES[name]
        self.bits, self.signed = row.bits, row.signed
        self.low, self.high = (-(1 << self.bits - 1), (1 << self.bits - 1) - 1) if self.signed else (0, (1 << self.bits) - 1)

    def value(self, lane): return lane

    def binary(self, operation, a, b):
        exact = {'add': a + b, 'sub': a - b, 'mul': a * b}[operation.split('_')[1]]
        if operation.startswith('saturating'): return min(self.high, max(self.low, exact))
        exact %= 1 << self.bits
        return exact - (1 << self.bits) if exact > self.high else exact


INTEGER_OPERATIONS = {'wrapping_add': 'simd.wrapping_add', **{name: f'vi.{name}' for name in (
    'wrapping_sub', 'wrapping_mul', 'saturating_add', 'saturating_sub', 'saturating_mul')}}
FLOAT_OPERATIONS = {name: f'vf.{name}' for name in ('add', 'sub', 'mul', 'div', 'min', 'max', 'select_less')}
COMPARISONS = {'equal': lambda x, y: x == y, 'less': lambda x, y: x < y, 'less_equal': lambda x, y: x <= y}


class Shape:
    """The function of one shape: its text, its call and what it prints."""

    def __init__(self, rng, name):
        self.rng, self.name, self.float = rng, name, name[0] == 'f'
        self.lane = Float(name) if self.float else Integer(name)
        self.n, self.names, self.lines, self.printed = 128 // self.lane.bits, 0, [], []
        self.vector, self.array = f'simd.Vector({name}, {self.n})', f'[{self.n}]{name}'
        self.operations = FLOAT_OPERATIONS if self.float else INTEGER_OPERATIONS
        self.data = [self.element() for _ in range(self.n * 3)]
        self.vectors, self.masks = {}, {}
        for _ in range(3): self.load()
        self.mask_of(*rng.sample(list(self.vectors), 2))
        for _ in range(STATEMENTS): getattr(self, 'do_' + rng.choice((
            'binary', 'binary', 'binary', 'binary', 'unary', 'mask', 'mask', 'combine', 'select', 'select', 'lane', 'load', 'splat',
            'loop', 'branch', 'kept', 'ask', 'equality', 'reduce', 'call')))()
        for vector in self.vectors: self.show(vector)
        for mask in self.masks: self.say(f'vm.bitmask({mask})', self.masks[mask])

    # Values.
    def element(self):
        r = self.rng
        if not self.float:
            low, high, roll = self.lane.low, self.lane.high, r.random()
            if roll < .5: return r.choice([low, low + 1, high, high - 1, 0, 1, max(low, -1), high // 2, high // 2 + 1])
            if roll < .7: return min(high, max(low, r.randrange(-12, 13)))
            return r.randint(low, high)
        lane, roll = self.lane, r.random()
        sign = r.choice((0, lane.sign))
        if roll < .12: return sign
        if roll < .2: return sign | lane.infinity
        if roll < .3: return sign | lane.infinity | (r.choice((0, 1)) << (51 if lane.bits == 64 else 22)) | r.randint(1, 4000)  # quiet and signalling
        if roll < .38: return sign | r.randint(1, 9)  # subnormal
        if roll < .44: return sign | lane.infinity - r.randint(1, 3)  # near the largest
        if roll < .5: return sign | r.getrandbits(lane.bits - 1) % lane.infinity
        return lane.store(r.choice((1, -1)) * r.choice((1, 2, 3, .5, .1, 1.5, 7, 100, 1e10, 16777217, 1 / 3)))

    def literal(self, element):
        if not self.float: return f'{element}' if element != -(1 << 63) else '(-9223372036854775807 - 1)'
        return f'{self.name}_from_bits({element:#x})'

    def fresh(self, prefix):
        self.names += 1
        return f'{prefix}{self.names}'

    def new(self, text, lanes, kind='let'):
        name = self.fresh('v')
        self.lines.append(f'{kind} {name}: {self.vector} = {text}')
        self.vectors[name] = lanes
        return name

    def say(self, text, value):
        self.lines.append(f'print({text})')
        self.printed.append(str(value).lower() if type(value) is bool else str(value))

    def show(self, vector):
        lanes = self.vectors[vector]
        name = self.fresh('l')
        self.lines.append(f'let {name} = simd.to_array({vector})')
        self.say(', '.join(self.lane_text(f'{name}[{i}]', lane) for i, lane in enumerate(lanes)), ' '.join(map(self.lane_value, lanes)))

    def lane_text(self, text, lane):
        if not self.float: return text
        return f'{text} != {text}' if lane is NAN else f'{self.name}_to_bits({text})'

    def lane_value(self, lane): return 'true' if lane is NAN else str(lane)

    def pick(self): return self.rng.choice(list(self.vectors)[-6:] if self.rng.random() < .7 else list(self.vectors))

    def packed(self, flags): return sum(flag << i for i, flag in enumerate(flags))

    def compare(self, operation, a, b):
        return self.packed(COMPARISONS[operation](self.lane.value(x), self.lane.value(y)) for x, y in zip(self.vectors[a], self.vectors[b]))

    def apply(self, operation, a, b): return [self.lane.binary(operation, x, y) for x, y in zip(a, b)]

    def load(self):
        """From consecutive elements, at any position up to the last one."""
        at = self.rng.choice((0, 1, len(self.data) - self.n, self.rng.randint(0, len(self.data) - self.n)))
        base = self.fresh('at')
        self.lines.append(f'let {base} = from + {at}')
        return self.new(f'simd.from_array({self.array} {{ {", ".join(f"data[{base} + {i}]" for i in range(self.n))} }})', self.data[at:at + self.n])

    # Statements.
    def do_load(self): self.load()

    def do_binary(self):
        operation, a, b = self.rng.choice(list(self.operations)), self.pick(), self.pick()
        self.new(f'{self.operations[operation]}({a}, {b})', self.apply(operation, self.vectors[a], self.vectors[b]))

    def do_unary(self):
        a = self.pick()
        if not self.float: return self.do_binary()
        if self.rng.random() < .5:
            lanes = [NAN if x is NAN else x & ~self.lane.sign for x in self.vectors[a]]
            return self.new(f'vf.abs({a})', lanes)
        values = [self.lane.value(x) for x in self.vectors[a]]
        self.new(f'vf.square_root({a})', [self.lane.store(math.sqrt(x)) if x >= 0 else NAN for x in values])

    def mask_of(self, a, b):
        operation, name = self.rng.choice(list(COMPARISONS)), self.fresh('m')
        self.lines.append(f'let {name} = vm.{operation}({a}, {b})')
        self.masks[name] = self.compare(operation, a, b)
        return name

    def do_mask(self):
        if self.rng.random() < .75: return self.mask_of(self.pick(), self.pick())
        bits, name = self.rng.getrandbits(32), self.fresh('m')
        self.lines.append(f'let {name} = vm.Mask(V_{self.name}) {{ bits: {bits} }}')
        self.masks[name] = bits & self.full()

    def full(self): return (1 << self.n) - 1

    def do_combine(self):
        a, b, name = self.rng.choice(list(self.masks)), self.rng.choice(list(self.masks)), self.fresh('m')
        operation = self.rng.choice(('and', 'or', 'xor', 'not'))
        self.lines.append(f'let {name} = vm.bit_{operation}({a}{"" if operation == "not" else f", {b}"})')
        x, y = self.masks[a], self.masks[b]
        self.masks[name] = {'and': x & y, 'or': x | y, 'xor': x ^ y, 'not': ~x & self.full()}[operation]

    def do_select(self):
        m, a, b = self.rng.choice(list(self.masks)), self.pick(), self.pick()
        self.new(f'vm.select({m}, {a}, {b})', [x if self.masks[m] >> i & 1 else y for i, (x, y) in enumerate(zip(self.vectors[a], self.vectors[b]))])

    def scalar(self):
        """An element that is read at run time."""
        at = self.rng.randrange(len(self.data))
        return f'data[from + {at}]', self.data[at]

    def do_lane(self):
        a, i = self.pick(), self.rng.randrange(self.n)
        text, value = self.scalar()
        if self.rng.random() < .4:
            b, k = self.pick(), self.rng.randrange(self.n)
            text, value = f'simd.extract({b}, {k})', self.vectors[b][k]
        lanes = list(self.vectors[a])
        lanes[i] = value
        self.new(f'simd.replace({a}, {i}, {text})', lanes)

    def do_splat(self):
        text, value = self.scalar()
        self.new(f'simd.splat({self.name}, {self.n}, {text})', [value] * self.n)

    def do_loop(self):
        """A vector that goes round a loop; its other operand moves through the data, or it changes places with one."""
        a, b, rounds = self.pick(), self.pick(), self.rng.randint(1, 4)
        operation, other = self.rng.choice(list(self.operations)), self.rng.choice(list(self.operations))
        lanes, second = self.vectors[a], self.vectors[b]
        name = self.new(a, lanes, 'mut')
        if self.rng.random() < .5:
            for i in range(rounds): lanes = self.apply(operation, lanes, self.data[i:i + self.n])
            self.lines += [f'for i in 0..{rounds} {{', f'    let next = simd.from_array({self.array} {{ {", ".join(f"data[i + {i}]" for i in range(self.n))} }})',
                           f'    {name} = {self.operations[operation]}({name}, next)', '}']
        else:
            left = self.new(b, second, 'mut')
            for _ in range(rounds):
                lanes, second = second, self.apply(operation, lanes, second)
                lanes = self.apply(other, lanes, second)
            self.lines += [f'for _i in 0..{rounds} {{', f'    let kept = {name}', f'    {name} = {left}', f'    {left} = {self.operations[operation]}(kept, {left})',
                           f'    {name} = {self.operations[other]}({name}, {left})', '}']
            self.vectors[left] = second
        self.vectors[name] = lanes

    def do_branch(self):
        """One name with a value from two arms, chosen by a mask."""
        m, a, b, operation = self.rng.choice(list(self.masks)), self.pick(), self.pick(), self.rng.choice(list(self.operations))
        how = self.rng.choice(('any', 'all'))
        taken = self.masks[m] != 0 if how == 'any' else self.masks[m] == self.full()
        name = self.new(a, self.vectors[a], 'mut')
        self.lines += [f'if vm.{how}({m}) {{ {name} = {self.operations[operation]}({b}, {name}) }} else {{ {name} = {b} }}']
        self.vectors[name] = self.apply(operation, self.vectors[b], self.vectors[a]) if taken else self.vectors[b]

    def do_kept(self):
        """In a record, an array or a buffer, read at a place that is known at run time."""
        a, b, i, name = self.pick(), self.pick(), self.rng.randrange(2), self.fresh('k')
        how, both = self.rng.choice(('array', 'record', 'buffer', 'enum')), (self.vectors[a], self.vectors[b])
        kept = f'Kept_{self.name}'
        if how == 'array':
            self.lines.append(f'let {name} = [2]{self.vector} {{ {a}, {b} }}')
            self.new(f'{name}[from + {i}]', both[i])
        elif how == 'record':
            self.lines.append(f'let {name} = {kept} {{ flag: 1, one: {a}, more: [2]{self.vector} {{ {b}, {a} }} }}')
            self.new(f'{name}.more[from + {i}]', both[1 - i])
        elif how == 'buffer':
            self.lines += [f'mut {name} = try buffer.reserve({kept}, mut heap, 1)',
                           *(f'try buffer.push(mut {name}, {kept} {{ flag: 1, one: {x}, more: [2]{self.vector} {{ {a}, {b} }} }})' for x in (a, b))]
            self.new(f'{name}[from + {i}].one', both[i])
        else:
            made = self.new(a, both[0], 'mut')
            self.lines += [f'let {name} = One_{self.name}.Some({b})', f'match {name} {{ One_{self.name}.Some(x) {{ {made} = x }} One_{self.name}.None {{}} }}']
            self.vectors[made] = both[1]

    def do_ask(self):
        m = self.rng.choice(list(self.masks))
        bits = self.masks[m]
        self.say(f'vm.count({m}), vm.any({m}), vm.all({m}), vm.bitmask({m})',
                 f'{bits.bit_count()} {str(bits != 0).lower()} {str(bits == self.full()).lower()} {bits}')

    def do_equality(self):
        a = self.pick()
        b = a if self.rng.random() < .3 else self.pick()
        same = self.compare('equal', a, b) == self.full()
        self.say(f'{a} == {b}, {a} != {b}', f'{str(same).lower()} {str(not same).lower()}')

    def do_reduce(self):
        if not self.float: return self.do_ask()
        a, b, how = self.pick(), self.pick(), self.rng.choice(('add', 'mul', 'min', 'max', 'dot'))
        lanes = self.vectors[a] if how != 'dot' else self.apply('mul', self.vectors[a], self.vectors[b])
        text = f'vf.dot({a}, {b})' if how == 'dot' else f'vf.reduce_{how}({a})'
        while len(lanes) > 1:
            lanes = [self.lane.binary('add' if how == 'dot' else how, *lanes[i:i + 2]) for i in range(0, len(lanes), 2)]
        name = self.fresh('r')
        self.lines.append(f'let {name} = {text}')
        self.say(self.lane_text(name, lanes[0]), self.lane_value(lanes[0]))

    def do_call(self):
        """Through a function that may fail, a generic one, and a closure."""
        a, b, operation = self.pick(), self.pick(), self.rng.choice(list(self.operations))
        how, call = self.rng.choice(('fails', 'generic', 'closure')), self.operations[operation]
        lanes = self.apply(operation, self.vectors[a], self.vectors[b])
        if how == 'fails':
            odd = self.rng.random() < .5
            self.new(f'other_{self.name}({b}, {str(odd).lower()}) catch {a}', self.vectors[a] if odd else self.vectors[b])
        elif how == 'generic': self.new(f'swapped({a}, {b}, {self.rng.randrange(2)} == from)', self.vectors[a])
        else: self.new(f'use_{self.name}(fn [copy {a}](x) {{ return {call}({a}, x) }}, {b})', lanes)
        if how == 'generic':
            first = f', 0 == from)' in self.lines[-1]
            self.vectors[list(self.vectors)[-1]] = self.vectors[b] if first else self.vectors[a]

    def text(self):
        name, vector = self.name, self.vector
        return '\n'.join([
            f'type V_{name} = {vector}', f'type Kept_{name} {{ flag: u8, one: {vector}, more: [2]{vector} }}', f'enum One_{name} {{ Some({vector}), None }}',
            f'fn other_{name}(x: {vector}, odd: bool) -> E!{vector} {{', '    if odd { fail E.Odd }', '    return x', '}',
            f'fn use_{name}(f: ref fn({vector}) -> {vector}, x: {vector}) -> {vector} {{ return f(x) }}',
            f'fn case_{name}(data: []{name}, from: usize) -> E!void {{', '    mut heap = system_allocator()',
            *(f'    {line}' for line in self.lines), '}', ''])

    def call_lines(self):
        return [f'    let d_{self.name} = [{len(self.data)}]{self.name} {{ {", ".join(map(self.literal, self.data))} }}',
                f'    print("{self.name}")', f'    try case_{self.name}(view(d_{self.name}), 0)']


def generate(seed, lanes=LANES):
    """(source, output)."""
    rng = random.Random(f'simd:{seed}')
    shapes = [Shape(rng, name) for name in lanes]
    source = '\n'.join([PRELUDE, '''fn swapped(comptime T: Type, comptime N: usize, a: simd.Vector(T, N), b: simd.Vector(T, N), swap: bool) -> simd.Vector(T, N) {
    if swap { return b }
    return a
}
''', *(shape.text() for shape in shapes), 'fn main() -> E!void {', *(line for shape in shapes for line in shape.call_lines()), '}', ''])
    return source, ''.join(line + '\n' for shape in shapes for line in (shape.name, *shape.printed))


if __name__ == '__main__':
    raise SystemExit(number_programs.whole_programs(generate, __doc__, backends=BACKENDS))
