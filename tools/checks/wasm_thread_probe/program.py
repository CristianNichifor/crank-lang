#!/usr/bin/env python3
"""Compare trusted local Crank task groups on scalar and experimental threaded Wasm."""
import argparse
from collections import Counter
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
import re
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.frontend import Fault, core_module_path, expression_children
from crank_lang.frontend.modules import compile_path
from crank_lang.integer_types import LANGUAGE_INTEGERS
from crank_lang.semantics.host_uses import HostUses
from crank_lang.semantics.task_report import report


class ProbeBackend(CBackend):
    def runtime_text(self, name):
        text = super().runtime_text(name)
        if name == 'c_runtime.h':
            text += '\n#include "spawn_group.h"\n'
        return text


def validate(ir):
    """Restrict the bridge to nonrecursive, allocation-free task groups."""
    if 'main' not in ir.functions or ir.functions['main'].attrs['return'].name != 'i32':
        raise ValueError('expected main(host: Host) -> i32')
    if ir.foreign_functions or ir.native_providers or ir.exports:
        raise ValueError('foreign functions, providers and C exports are unsupported')
    uses = HostUses(ir)
    live = uses.reachable(['main'])
    graph = {}
    effects = set()
    spawned = []
    for name in live:
        direct, edges = uses.direct(name)
        effects.update(direct)
        spawned.extend(edge.target for edge in edges if edge.node.attrs.get('task_spawn'))
        graph[name] = {edge.target for edge in edges}
    if effects - {'threads'}:
        raise ValueError('unsupported host effects: ' + ', '.join(sorted(effects - {'threads'})))
    if 'threads' not in effects:
        raise ValueError('main must reach task.parallel(host)')
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        raise ValueError('recursive calls are unsupported on the fixed worker stack') from error

    tasks = [entry for entry in report(ir) if entry['function'] in live]
    if not tasks or len(spawned) != len(tasks):
        raise ValueError('expected groups of direct task calls reachable from main')
    # The single join word can be reused only after the previous group
    # returns. No generated thunk may reach a group, even via helpers.
    nested = uses.reachable(spawned) & {entry['function'] for entry in tasks}
    if nested:
        raise ValueError('nested task groups are unsupported in ' + ', '.join(sorted(nested)))
    # The report lists each group once per task, with every other handle
    # in beside. Check widths independently so mixed groups cannot mask a
    # missing thunk or a mis-sized compiler submission.
    counts = Counter()
    for entry in tasks:
        if entry.get('runs') != 'pool' or not entry['beside']:
            raise ValueError(f"{entry['function']} line {entry['line']}: expected at least two adjacent pool-eligible spawns")
        counts[len(entry['beside']) + 1] += 1
    if any(total % width for width, total in counts.items()):
        raise ValueError('incomplete task group')

    def check_type(ty):
        if ty is None:
            return
        if ty.name in {'error', 'array', 'slice', 'ref'}:
            check_type(ty.elem)
        elif ty.name in ir.records and core_module_path(ir.records[ty.name].token) == 'host':
            return  # The compiler constructs Host to mint the executor.
        elif ty.name not in LANGUAGE_INTEGERS and ty.name not in {'bool', 'void'}:
            raise ValueError(f'unsupported task program type {ty}')

    for name in sorted(live):
        fn = ir.functions[name]
        check_type(fn.attrs['return'])
        for param in fn.attrs['params']:
            check_type(param.attrs['type'])
        pending = list(fn.children)
        while pending:
            node = pending.pop()
            if node.kind == 'call':
                target, _ = ir.call_parts(node)
                if target not in live:
                    raise ValueError(f'unsupported indirect call or intrinsic {target}')
            if node.kind not in {'bind', 'assign', 'expr', 'return', 'if', 'while', 'break', 'continue',
                                 'literal', 'name', 'binary', 'prefix', 'index', 'array', 'slice', 'member',
                                 'cast', 'call', 'enum_take', 'enum_is', 'record'}:
                raise ValueError(f'unsupported operation {node.kind} at line {node.token.line}')
            check_type(node.attrs.get('resolved'))
            pending.extend(expression_children(node))
            for key in ('body', 'else'):
                pending.extend(node.attrs.get(key, ()))
    return {width: total // width for width, total in counts.items()}


def command(*args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError(result.stderr.strip() or f'{args[0]} exited with {result.returncode}')
    return result.stdout


def build(path, output, *, worker_only=False):
    _, checker, diagnostics, _ = compile_path(path, target='wasm')
    if diagnostics:
        raise ValueError('\n'.join(f'{d.code} line {d.token.line}: {d.message}' for d in diagnostics))
    backend = ProbeBackend(checker)
    sites = validate(backend.ir)
    source, _ = backend.generate()
    widths = Counter(map(int, re.findall(r'uni_task_group\(u_task_group_\w+, (\d+),', source)))
    thunks = sum(width * count for width, count in sites.items())
    if source.count('static void uni_task_run_') != thunks or widths != sites:
        raise ValueError(f'expected {thunks} compiler-emitted task thunks and group counts by width {sites}')
    c_file = output / 'tasks.c'
    c_file.write_text(source, encoding='utf-8')
    modes = ('threaded',) if worker_only else ('scalar', 'threaded')
    for mode in modes:
        obj = output / f'spawn-{mode}.o'
        binary = obj.with_suffix('.wasm')
        threaded = mode == 'threaded'
        flags = ['-DPROBE_TASKS', '-matomics', '-mbulk-memory'] if threaded else []
        # Match the hosted backend warning options for unused runtime functions and executor locals.
        command('clang', '--target=wasm32', '-std=c11', '-O2', '-ffreestanding', '-fstack-usage',
                '-Wall', '-Werror', '-Wno-unused-variable', '-Wno-unused-function',
                '-I', str(HERE), *flags, '-c', str(c_file), '-o', str(obj))
        # No recursion or indirect source calls. Conservatively charge all emitted frames.
        usage = obj.with_suffix('.su').read_text().splitlines()
        if not usage or any(not row.endswith('\tstatic') for row in usage):
            raise ValueError('fixed stack usage could not be established')
        if sum(int(row.split('\t')[-2]) for row in usage) > 16384:
            raise ValueError('generated frames exceed the 16 KiB stack budget')
        memory = ['-Wl,--shared-memory', '-Wl,--import-memory'] if threaded else ['-Wl,--export-memory']
        command('clang', '--target=wasm32', '-nostdlib', '-Wl,--no-entry', '-Wl,--initial-memory=262144',
                '-Wl,--max-memory=262144', '-Wl,-z,stack-size=16384', '-Wl,--export=__stack_pointer',
                '-Wl,--export=__heap_base', '-Wl,--export=uni_run', *memory, str(obj), '-o', str(binary))
        text = command('llvm-objdump', '-d', str(binary))
        binary.with_suffix('.disassembly.txt').write_text(text)
        if threaded and 'call_indirect' not in text:
            raise ValueError('missing task thunk invocation')
        if ('atomic.' in text) != threaded:
            raise ValueError(f'unexpected atomic instruction selection in {mode} build')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--run', action='store_true',
                        help='compile and execute only the threaded module once and print its i32 result as JSON')
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory() as directory:
            build(args.source.resolve(), Path(directory), worker_only=args.run)
            print(command('node', str(HERE / 'program.mjs'), directory, 'run' if args.run else 'compare'), end='')
    except (ValueError, Fault, OSError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f'Wasm task probe refused {args.source}: {error}\n')


if __name__ == '__main__':
    main()
