"""Review-only execution counts. Never install candidate prices in the gate."""
from functools import partial
import importlib.util
import struct
import sys

from crank_lang.backends.direct_wasm.wasm_binary import Module, OP, uleb
from tools.profiling import wasm_instruction_profile as profile


def candidate_profiler(prices):
    # A fresh module owns its globals, including every function's weight lookup.
    # No patching or restoration of the shared production dictionary is needed.
    spec = importlib.util.spec_from_file_location('_simd_review', profile.__file__)
    review = importlib.util.module_from_spec(spec)
    path = sys.path[:]
    try:
        spec.loader.exec_module(review)
    finally:
        sys.path[:] = path  # The standalone profiler prepends the repository root.
    review.OP_WEIGHTS.update({(0xfd, op): weight for op, (_, _, weight) in prices.items()})
    for entry in ("instrument", "run", "run_main"):
        setattr(review, entry, partial(getattr(review, entry), simd_model=None))
    return review


def simd(op):
    return b'\xfd' + uleb(op)


def loop_module():
    """Each round executes all 51 candidates, with v128.const also supplying operands."""
    vector = simd(0x0c) + bytes(range(16))
    address = b'\x41\x00'
    drop = b'\x1a'
    payload = bytearray()
    for op in (0x00, 0x07, 0x08, 0x09, 0x0a):
        payload += address + simd(op) + bytes(2) + drop
    payload += address + vector + simd(0x0b) + bytes(2)
    payload += vector * 2 + simd(0x0d) + bytes(range(16)) + drop

    i32, i64 = b'\x41\x01', b'\x42\x01'
    f32, f64 = b'\x43' + bytes(4), b'\x44' + bytes(8)
    for op, scalar in enumerate((i32, i32, i32, i64, f32, f64), 0x0f):
        payload += scalar + simd(op) + drop
    for op in (0x15, 0x16, 0x18, 0x19, 0x1b, 0x1d, 0x1f, 0x21):
        payload += vector + simd(op) + b'\x00' + drop
    for op, scalar in zip((0x17, 0x1a, 0x1c, 0x1e, 0x20, 0x22), (i32, i32, i32, i64, f32, f64)):
        payload += vector + scalar + simd(op) + b'\x00' + drop
    for op in (0x53, 0xa9, 0xc9):
        payload += vector + simd(op) + drop
    for op in (0x23, 0x24, 0x2d, 0x2e, 0x37, 0x38, 0x41, 0x42, 0x47, 0x48,
               0x6e, 0x8e, 0xae, 0xb5, 0xce, 0xd5, 0xd6, 0xd7, 0xe7, 0xf3):
        payload += vector * 2 + simd(op) + drop

    return _countdown(payload + b'\x20\x01\x42\x01\x7c\x21\x01')  # increment completed


def division_module():
    """Accumulate lane quotients. Odd rounds use f32x4 and even rounds use f64x2."""
    # The all-candidate loop cannot distinguish exchanged division prices.
    # A branch also tests whether the untaken arm contributes to totals.
    single = (simd(0x0c) + struct.pack('<4f', 1, 2, 3, 21)
              + simd(0x0c) + struct.pack('<4f', 1, 1, 1, 3)
              + simd(0xe7) + simd(0x1f) + b'\x03' + OP['i64.trunc_f32_u'])
    double = (simd(0x0c) + struct.pack('<2d', 1, 20)
              + OP['f64.const'] + struct.pack('<d', 4) + simd(0x14)
              + simd(0xf3) + simd(0x21) + b'\x01' + OP['i64.trunc_f64_u'])
    return _countdown(b'\x20\x01\x20\x00\x42\x01' + OP['i64.and'] + OP['i32.wrap_i64']
                      + b'\x04\x7e' + single + OP['else'] + double + OP['end']
                      + OP['i64.add'] + b'\x21\x01')


def _countdown(payload):
    """Run payload on each positive remaining count, then return local 1."""
    module = Module()
    module.uses_simd128 = True
    module.declare_memory(1, 1, export='memory')
    verify = module.declare_function(('i64',), 'i64', export='verify')
    code = (b'\x02\x40\x03\x40'                    # block, loop
            b'\x20\x00\x50\x0d\x01'              # stop when rounds == 0
            + payload +
            b'\x20\x00\x42\x01\x7d\x21\x00'      # decrement rounds
            b'\x0c\x00\x0b\x0b\x20\x01')         # repeat, end loop/block, return accumulator
    module.define_function(verify, ('i64',), code)
    return module.encode()


def measure_divisions(review, binary):
    rounds = [0, 1, 2, 3, 257, 2, 1, 0]
    rows = []
    for n, record in zip(rounds, review.run(binary, 'verify', rounds), strict=True):
        totals = review.totals(review.whole_run(record))
        even, odd = n // 2, (n + 1) // 2
        # Six fixed operations and sixteen per iteration outside the arms.
        # The double arm adds one splat to the five-operation single arm.
        raw = 6 + 16 * n + 5 * odd + 6 * even
        weighted = raw + 23 * odd + 15 * even
        if record['rounds'] != n or int(record['value']) != 7 * odd + 5 * even:
            raise ValueError(f'Incorrect division checksum for {n} rounds')
        expected = dict(total=raw, op_weight=weighted - raw, arithmetic=4 * n,
                        compare=n + 1, control=3 * n + 3, local=6 * n + 2,
                        const=4 * n, conversion=2 * n, other=n + even)
        for key, count in expected.items():
            if totals[key] != count:
                raise ValueError(f'Division {key} at rounds={n}: {totals[key]}, expected {count}')
        rows.append(dict(rounds=n, value=int(record['value']), raw=int(totals['total']),
                         weighted=int(totals['total'] + totals['op_weight'])))
    return rows


def measure(review, binary, *, checksum=False):
    rows = _samples(review, binary, checksum)
    if not checksum:
        for row in rows:
            n, raw, weighted = row['rounds'], row['raw'], row['weighted']
            # One f32x4.div and one f64x2.div, with 24 and 16 candidate units.
            if weighted != raw + n * (23 + 15):
                raise ValueError(f'Unexpected candidate totals for {n} rounds: {raw}, {weighted}')
    return rows


def _samples(review, binary, checksum):
    rounds = [0, 1, 257, 1, 0]
    records = review.run(binary, 'verify', rounds)
    rows = []
    for n, record in zip(rounds, records, strict=True):
        totals = review.totals(review.whole_run(record))
        raw = int(totals['total'])
        weighted = raw + int(totals['op_weight'])
        value = int(record['value'])
        if checksum:
            steps = (1, 3, 7, 11, 23, 71, 4097, 32769)
            expected = sum(i * ((32768 + n * step) % 65536) for i, step in enumerate(steps, 1))
        else:
            expected = n
            # 6 fixed instructions. Each round has 12 control/counter instructions,
            # 50 tested operations, 60 vector operands, 18 scalar inputs and 49 drops.
            count = 6 + n * (12 + 50 + 60 + 18 + 49)
            if raw != count:
                raise ValueError(f'Unexpected candidate totals for {n} rounds: {raw}, {weighted}')
        if record['rounds'] != n or value != expected:
            raise ValueError(f'Incorrect result for {n} rounds: {value}, expected {expected}')
        rows.append(dict(rounds=n, value=value, raw=raw, weighted=weighted))
    if rows[:2] != rows[-2:][::-1]:
        raise ValueError('Repeated calls changed counts or results')
    return rows


def measure_loop(review, binary, inventory, prices):
    """Check each price independently, including instructions never emitted by this compiler."""
    labels = {f'{opcode:#04x} {name}': 60 if opcode == 0x0c else 1
              for opcode, (name, _, _) in prices.items()}
    difference = labels.keys() ^ inventory['opcodes'].keys()
    if difference:
        raise ValueError(f'Candidate loop and price table disagree: {sorted(difference)}')
    rows = _attribute(review, inventory, prices, lambda profiler: _samples(profiler, binary, False))
    for row in rows:
        n = row['rounds']
        for label, per_round in labels.items():
            observed = row['simd_executions'][label]
            if observed != n * per_round:
                raise ValueError(f'Candidate loop {label}: {observed} executions, expected {n * per_round}')
        # The remaining scalar instructions all have unit price.
        if (row['simd_raw'], row['simd_weighted'], row['weighted'] - row['raw']) != (110 * n, 148 * n, 38 * n):
            raise ValueError(f'Candidate loop costs disagree for {n} rounds')
    return rows


def measure_ambient(review, binary, inventory, prices):
    """Check mixed vector and scalar division costs in Clang's ordinary C loops."""
    def sample(profiler):
        rounds = [0, 1, 3, 8, 63, 64, 65, 1, 0]
        rows = []
        records = profiler.run(binary, 'ambient_verify_divisions', rounds)
        for n, record in zip(rounds, records, strict=True):
            totals = profiler.totals(profiler.whole_run(record))
            value = int(record['value'])
            if record['rounds'] != n or value != 3 * n + 5 * ((n + 1) // 2):
                raise ValueError(f'Incorrect ambient division sum for {n} elements')
            rows.append(dict(rounds=n, value=value, raw=int(totals['total']),
                             weighted=int(totals['total'] + totals['op_weight'])))
        if rows[:2] != rows[-2:][::-1]:
            raise ValueError('Repeated ambient calls changed counts')
        return rows

    ambient = {'opcodes': [label for label, item in inventory['opcodes'].items() if item['ambient']]}
    rows = _attribute(review, ambient, prices, sample)
    for row in rows:
        n = row['rounds']
        # Each vector divide replaces four f32 or two f64 scalar divisions.
        # The scalar remainder is compiler dependent. Account for the exact
        # surcharge on top of raw cost, which already includes each divide.
        f32 = row['simd_executions'].get('0xe7 f32x4.div', 0)
        f64 = row['simd_executions'].get('0xf3 f64x2.div', 0)
        tail32, tail64 = n - 4 * f32, (n + 1) // 2 - 2 * f64
        extra = 23 * f32 + 15 * f64 + 5 * tail32 + 7 * tail64
        if min(tail32, tail64) < 0 or row['weighted'] - row['raw'] != extra:
            raise ValueError(f'Ambient division costs disagree for {n} elements')
        row.update(scalar_f32_div=tail32, scalar_f64_div=tail64)
    return rows


def measure_checksum(review, binary, inventory, prices):
    """Attribute dynamic SIMD work in a compiler-built narrow checksum."""
    return _attribute(review, inventory, prices, lambda profiler: measure(profiler, binary, checksum=True))


def measure_matrix(review, binary, inventory, prices):
    """Run the Crank operation matrix with zero, single and repeated iterations."""
    def sample(profiler):
        rounds = [0, 1, 17, 1, 0]
        rows = []
        for n, record in zip(rounds, profiler.run(binary, 'verify', rounds), strict=True):
            totals = profiler.totals(profiler.whole_run(record))
            if record['rounds'] != n or int(record['value']) != n:
                raise ValueError(f'Incorrect Direct matrix result for {n} rounds')
            rows.append(dict(rounds=n, value=n, raw=int(totals['total']),
                             weighted=int(totals['total'] + totals['op_weight'])))
        if rows[:2] != rows[-2:][::-1]:
            raise ValueError('Repeated matrix calls changed counts')
        return rows

    rows = _attribute(review, inventory, prices, sample)
    # The driver calls each compiled operation once per iteration. Compare each
    # subopcode independently so two incorrect counts cannot cancel each other.
    for row in rows:
        for label, item in inventory['opcodes'].items():
            expected = row['rounds'] * item['explicit']
            observed = row['simd_executions'][label]
            if observed != expected:
                raise ValueError(f'Direct matrix {label}: {observed} executions, expected {expected}')
    return rows


def _attribute(review, inventory, prices, sample):
    """Attribute SIMD cost in a compiler-built workload.

    Counter blocks aggregate instruction classes. To isolate one opcode even
    when several share a class, increase its weight by one in a private copy.
    The increase in total cost is its execution count. The binary, inputs,
    scalar weights and normal candidate profiler all remain unchanged.
    """
    missing = [label for label in inventory['opcodes'] if int(label.split()[0], 16) not in prices]
    if missing:
        raise ValueError('Emitted opcodes missing candidate prices: ' + ', '.join(missing))
    rows = sample(review)
    for row in rows:
        row.update(simd_executions={}, simd_raw=0, simd_weighted=0)
    isolated = candidate_profiler(prices)
    for label in inventory['opcodes']:
        opcode = int(label.split()[0], 16)
        key = (0xfd, opcode)
        weight = prices[opcode][2]
        isolated.OP_WEIGHTS[key] = weight + 1
        replay = sample(isolated)
        isolated.OP_WEIGHTS[key] = weight
        for row, other in zip(rows, replay, strict=True):
            if any(row[k] != other[k] for k in ('rounds', 'value', 'raw')):
                raise ValueError(f'Workload execution changed while pricing {label}')
            count = other['weighted'] - row['weighted']
            if count < 0:
                raise ValueError(f'Negative execution count for {label}')
            row['simd_executions'][label] = count
            row['simd_raw'] += count
            row['simd_weighted'] += count * weight

    # Give every candidate a unit surcharge independently of the inventory.
    # This catches a missing executed opcode even when its review price is 1.
    for opcode in prices:
        isolated.OP_WEIGHTS[0xfd, opcode] = 2
    for row, double in zip(rows, sample(isolated), strict=True):
        if (any(row[k] != double[k] for k in ('rounds', 'value', 'raw'))
                or row['simd_raw'] > row['raw']
                or double['weighted'] != row['weighted'] - row['simd_weighted'] + 2 * row['simd_raw']):
            raise ValueError('SIMD execution counts disagree with workload total')
    return rows
