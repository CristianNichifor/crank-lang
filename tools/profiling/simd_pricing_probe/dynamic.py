"""Review-only execution counts. Never install candidate prices in the gate."""
import importlib.util
import sys

from crank_lang.backends.direct_wasm.wasm_binary import Module, uleb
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
    return review


def loop_module():
    """Each round executes all 51 candidates, with v128.const also supplying operands."""
    def simd(op):
        return b'\xfd' + uleb(op)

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

    module = Module()
    module.uses_simd128 = True
    module.declare_memory(1, 1, export='memory')
    verify = module.declare_function(('i64',), 'i64', export='verify')
    code = (b'\x02\x40\x03\x40'                    # block, loop
            b'\x20\x00\x50\x0d\x01'              # stop when rounds == 0
            + payload +
            b'\x20\x00\x42\x01\x7d\x21\x00'      # decrement rounds
            b'\x20\x01\x42\x01\x7c\x21\x01'      # increment completed
            b'\x0c\x00\x0b\x0b\x20\x01')         # repeat, end loop/block, return completed
    module.define_function(verify, ('i64',), code)
    return module.encode()


def measure(review, binary, *, checksum=False):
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
            # One f32x4.div and one f64x2.div, with 24 and 16 candidate units.
            if (raw, weighted) != (count, count + n * (23 + 15)):
                raise ValueError(f'Unexpected candidate totals for {n} rounds: {raw}, {weighted}')
        if record['rounds'] != n or value != expected:
            raise ValueError(f'Incorrect result for {n} rounds: {value}, expected {expected}')
        rows.append(dict(rounds=n, value=value, raw=raw, weighted=weighted))
    if rows[:2] != rows[-2:][::-1]:
        raise ValueError('Repeated calls changed counts or results')
    return rows
