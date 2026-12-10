"""Differential smoke of the self-hosted scalar emitter against direct_wasm.py.

Generates random programs in the self-hosted parser's scalar subset, runs a
natively built selfhost/emit-driver.uni on each and compares its module with
'uni.py build --target wasm --wasm-backend direct'. Programs either side
rejects are counted, not compared.

    python3 tests/selfhost_emit_fuzz.py --driver <built program> --scratch <dir> [--count N] [--seed S]
"""
import argparse
from pathlib import Path
import random
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
INTS = ['i32', 'i64', 'u8', 'u32', 'u64', 'usize']
FLOATS = ['f32', 'f64']
SIGNED = {'i32', 'i64', 'f32', 'f64'}
LIMIT = {'i32': 2**31 - 1, 'i64': 2**63 - 1, 'u8': 255, 'u32': 2**32 - 1, 'u64': 2**64 - 1, 'usize': 2**64 - 1}


class Generator:
    def __init__(self, rng):
        self.rng = rng
        self.functions = []

    def literal(self, ty):
        if ty == 'bool':
            return self.rng.choice(['true', 'false'])
        if ty in FLOATS:
            return self.rng.choice(['0.0', '1.5', '2.0', '0.1', '3.14159', '1e3', '2.5e-3', '100.25'])
        pick = self.rng.random()
        if ty in SIGNED and pick < 0.15:
            return '-' + str(self.rng.randint(0, min(LIMIT[ty], 300)))
        if pick < 0.6:
            return str(self.rng.randint(0, min(LIMIT[ty], 300)))
        return str(self.rng.randint(0, LIMIT[ty]))

    def expr(self, ty, names, depth):
        rng = self.rng
        candidates = [name for name, t in names if t == ty]
        if depth <= 0 or rng.random() < 0.3:
            if candidates and rng.random() < 0.6:
                return rng.choice(candidates)
            return self.literal(ty)
        if ty == 'bool':
            kind = rng.random()
            typed = [t for _, t in names if t != 'bool']
            if kind < 0.5 and typed:
                operand = rng.choice(typed)
                op = rng.choice(['==', '!=', '<', '<=', '>', '>='])
                left = rng.choice([n for n, t in names if t == operand])
                return f'({left} {op} {self.expr(operand, names, depth - 1)})'
            if kind < 0.85:
                op = rng.choice(['and', 'or'])
                return f'({self.expr("bool", names, depth - 1)} {op} {self.expr("bool", names, depth - 1)})'
            return f'!({self.expr("bool", names, depth - 1)})'
        callees = [fn for fn in self.functions if fn[2] == ty]
        kind = rng.random()
        if callees and kind < 0.2:
            name, params, _ = rng.choice(callees)
            args = ', '.join(self.expr(t, names, depth - 1) for t in params)
            return f'{name}({args})'
        if ty in SIGNED and kind < 0.3 and candidates:
            return f'-({rng.choice(candidates)})'
        if not candidates:
            return self.literal(ty)
        ops = ['+', '-', '*', '/'] + ([] if ty in FLOATS else ['%'])
        op = rng.choice(ops)
        # One side names a typed value, so literals take its type.
        left = rng.choice(candidates)
        right = self.expr(ty, names, depth - 1)
        if rng.random() < 0.5:
            left, right = right, left
        return f'({left} {op} {right})'

    def function(self, name, result):
        rng = self.rng
        count = 0 if name == 'main' else rng.randint(1, 3)
        params = [rng.choice(INTS + FLOATS + ['bool']) for _ in range(count)]
        names = [(f'p{i}', t) for i, t in enumerate(params)]
        lines = []
        for i in range(rng.randint(0, 4)):
            ty = rng.choice(INTS + FLOATS + ['bool'])
            lines.append(f'    let v{i}: {ty} = {self.expr(ty, names, 2)}')
            names.append((f'v{i}', ty))
        if result == 'void':
            lines.append('    return')
        else:
            lines.append(f'    return {self.expr(result, names, 3)}')
        signature = ', '.join(f'p{i}: {t}' for i, t in enumerate(params))
        arrow = '' if result == 'void' else f' -> {result}'
        self.functions.append((name, params, result))
        return f'fn {name}({signature}){arrow} {{\n' + '\n'.join(lines) + '\n}\n'

    def program(self):
        parts = []
        for i in range(self.rng.randint(1, 4)):
            parts.append(self.function(f'f{i}', self.rng.choice(INTS + FLOATS + ['bool'])))
        main = self.function('main', self.rng.choice(['i32', 'void']))
        # Call every function from main so inlining and dead-code removal run.
        calls = []
        for i, (name, params, _) in enumerate(self.functions[:-1]):
            if self.rng.random() < 0.8:
                args = ', '.join(self.literal(t) for t in params)
                calls.append(f'    let c{i} = {name}({args})')
        head, rest = main.split('\n', 1)
        parts.append(head + '\n' + ''.join(c + '\n' for c in calls) + rest)
        return '\n'.join(parts)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--driver', required=True)
    parser.add_argument('--scratch', required=True)
    parser.add_argument('--count', type=int, default=50)
    parser.add_argument('--seed', type=int, default=1)
    args = parser.parse_args()
    scratch = Path(args.scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    counts = {'identical': 0, 'differ': 0, 'self_rejects': 0, 'unported': 0, 'python_rejects': 0}
    for index in range(args.count):
        source = Generator(random.Random(args.seed * 100003 + index)).program()
        path = scratch / f'fuzz{index}.uni'
        path.write_text(source)
        mine = subprocess.run([args.driver], input=source.encode(), capture_output=True, timeout=60)
        out = scratch / f'fuzz{index}.py'
        theirs = subprocess.run([sys.executable, str(ROOT / 'uni.py'), 'build', '--target', 'wasm',
                                 '--wasm-backend', 'direct', '-o', str(out), str(path)],
                                capture_output=True, cwd=ROOT, timeout=120)
        if theirs.returncode != 0:
            counts['python_rejects'] += 1
            if mine.returncode == 0:
                print(f'{path}: python rejects, self-hosted emits')
            continue
        if mine.returncode == 3:
            counts['unported'] += 1
            continue
        if mine.returncode != 0:
            counts['self_rejects'] += 1
            print(f'{path}: self-hosted exit {mine.returncode}')
            continue
        if mine.stdout == (out / 'module.wasm').read_bytes():
            counts['identical'] += 1
        else:
            counts['differ'] += 1
            print(f'{path}: modules differ')
    print(counts)
    return 1 if counts['differ'] or counts['self_rejects'] else 0


if __name__ == '__main__':
    sys.exit(main())
