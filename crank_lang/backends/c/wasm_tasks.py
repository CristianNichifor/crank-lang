"""Opt-in Clang Wasm execution of nonnested task groups on Node workers."""
from collections import Counter
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
import re
import subprocess
import tempfile

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.shared.wasm_work import work_batch
from crank_lang.backends.shared.wasm_worker_launch import grant_arguments, run_granted
from crank_lang.frontend.frontend import NUMBERS, core_module_path, expression_children
from crank_lang.semantics.host_uses import HostUses
from crank_lang.semantics.ownership import affine
from crank_lang.semantics.task_report import report
from crank_lang.semantics.task_file_candidates import native_file_read_groups


RUNTIME = Path(__file__).resolve().parents[3] / "runtime"


class WasmTaskBackend(CBackend):
    # The worker header rejects builds without wasm32 atomics. Keep the
    # same translation unit usable as a plain scalar reference.
    atomic_guard = "#ifdef UNI_WASM_TASKS"

    def atomic_body(self, fn, signature):
        body = super().atomic_body(fn, signature)
        # Only the constructor operates on fresh storage. Never accept
        # plain accesses through a shared ref if an operation lacks lowering.
        if body is None and fn.attrs.get('base_atomic') and any(
                p.attrs.get('readonly') for p in fn.attrs['params']):
            raise ValueError(f'no shared atomic lowering for {fn.value}')
        return body

    def task_file_wait(self, frames, spawns, deadline=None):
        # The host grants distinct regular files and issues each handle once.
        # Checked source loans keep each FileAccess and output buffer exclusive.
        self.line("#if UNI_TASK_FILE_PAIR_ENABLED")
        group = self.fresh("task_group")
        tasks = ", ".join(f"&{frame}.task" for frame, _, _ in frames)
        self.line(f"uni_task *{group}[] = {{{tasks}}};")
        self.line(f"uni_task_group({group}, {len(frames)}, {frames[0][2]});")
        for frame, local, _ in frames:
            self.line(f"{local} = {frame}.result;")
        self.line("#endif")

    def runtime_text(self, name):
        text = super().runtime_text(name)
        if name == 'c_runtime.h':
            text += "\n" + super().runtime_text("c_wasm_tasks.h")
            if self.task_file_pair_experiment:
                text += "\n#ifdef UNI_WASM_TASKS\n#define UNI_TASK_FILE_PAIR_ENABLED 1\n#endif\n"
        return text


FILE_INTRINSICS = {
    "fs": {"host_path_open", "host_file_read_at", "host_file_close"},
    "file_read": {"host_file_read"},
}


def validate(ir, *, file_reads=False):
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
    read_calls = set()
    counts = Counter()
    if file_reads:
        for name in live:
            for group in native_file_read_groups(ir.functions[name].children, ir).values():
                counts[len(group) - 1] += 1
                read_calls.update(id(spawn.children[0]) for spawn in group[1:])
        if not read_calls:
            raise ValueError('--read-file requires a complete parallel join_all scope of direct fs.read or fs.read_at calls')
    for name in live:
        direct, edges = uses.direct(name)
        effects.update(direct)
        for edge in edges:
            if edge.node.attrs.get('task_spawn'):
                spawned.append(edge.target)
                if file_reads and id(edge.node) not in read_calls:
                    reached = uses.reachable([edge.target])
                    if any(uses.direct(callee)[0].keys() & {'anywhere', 'files'} for callee in reached):
                        raise ValueError('worker file operations require a complete group of independent direct reads')
        graph[name] = {edge.target for edge in edges}
    allowed = {'threads', 'files', 'anywhere'} if file_reads else {'threads'}
    if effects - allowed:
        raise ValueError('unsupported host effects: ' + ', '.join(sorted(effects - allowed)))
    if 'threads' not in effects:
        raise ValueError('main must reach task.parallel(host)')
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        raise ValueError('recursive calls are unsupported on the fixed worker stack') from error

    tasks = [entry for entry in report(ir) if entry['function'] in live]
    if not tasks or len(spawned) != len(tasks):
        raise ValueError('expected groups of direct task calls reachable from main')
    # The join words can be reused only after the previous group
    # returns. No generated thunk may reach a group, even via helpers.
    nested = uses.reachable(spawned) & {entry['function'] for entry in tasks}
    if nested:
        raise ValueError('nested task groups are unsupported in ' + ', '.join(sorted(nested)))
    # The report lists each group once per task, with every other handle
    # in beside. Check widths independently so mixed groups cannot mask a
    # missing thunk or a mis-sized compiler submission.
    compute_counts = Counter()
    for entry in tasks:
        if file_reads and entry.get('runs') != 'pool':
            continue
        if entry.get('runs') != 'pool' or not entry['beside']:
            raise ValueError(f"{entry['function']} line {entry['line']}: expected at least two adjacent pool-eligible spawns")
        compute_counts[len(entry['beside']) + 1] += 1
    if sum(compute_counts.values()) + len(read_calls) != len(tasks):
        raise ValueError('all spawned file reads require independent loans and implicit joins')
    if any(total % width for width, total in compute_counts.items()):
        raise ValueError('incomplete task group')

    scalar_fields = NUMBERS | {'bool'}

    def plain_record(ty):
        # Task frames may copy these records directly. Keep owners, nested
        # borrows and atomic storage out of the by-value representation.
        record = ir.records.get(ty.name)
        return (record is not None and record.kind == 'type'
                and all(field.attrs['type'].name in scalar_fields for field in record.children)
                and not affine(ty, ir.records))

    def check_type(ty):
        if ty is None:
            return
        if file_reads and ty.name == 'str':
            return
        if ty.name in {'error', 'array', 'slice', 'ref'}:
            check_type(ty.elem)
        elif ty.name in ir.records and ir.records[ty.name].attrs.get('base_atomic'):
            # The frontend marks only declarations from the bundled base:atomic
            # module. It checks cell widths, privacy and constant memory orders.
            return
        elif ty.name in ir.records and (ir.records[ty.name].attrs.get('error_enum')
                                        or work_batch(ir.records[ty.name], ir.records)):
            return
        elif ty.name in ir.records and core_module_path(ir.records[ty.name].token) == 'host':
            return  # The compiler constructs Host to mint the executor.
        elif ty.name not in NUMBERS and ty.name not in {'bool', 'void'} and not plain_record(ty):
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
                # The scalar reference body of atomic.wrapping_add uses this
                # intrinsic. The shared module emits one atomic fetch-add.
                scalar_add = fn.attrs.get('base_atomic') and target == 'int.wrapping_add'
                file_intrinsic = file_reads and target in FILE_INTRINSICS.get(core_module_path(fn.token), ())
                if target not in live and target != 'fail' and not scalar_add and not file_intrinsic and not (file_reads and target == 'view'):
                    raise ValueError(f'unsupported indirect call or intrinsic {target}')
            if node.kind not in {'bind', 'assign', 'expr', 'return', 'if', 'while', 'break', 'continue',
                                 'literal', 'name', 'binary', 'prefix', 'deref', 'index', 'array', 'slice', 'member',
                                 'cast', 'call', 'enum_take', 'enum_is', 'record', 'variant', *({'defer'} if file_reads else set())}:
                raise ValueError(f'unsupported operation {node.kind} at line {node.token.line}')
            check_type(node.attrs.get('resolved'))
            pending.extend(expression_children(node))
            for key in ('body', 'else'):
                pending.extend(node.attrs.get(key, ()))
    counts.update({width: total // width for width, total in compute_counts.items()})
    return counts


def command(*args, timeout=30):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise ValueError(result.stderr.strip() or f'{args[0]} exited with {result.returncode}')
    return result.stdout


def build(checker, output, *, worker_only=True, workers=1, file_reads=False):
    """Emit the shared module and optionally a matching scalar reference."""
    if type(workers) is not int or not 1 <= workers <= 8:
        raise ValueError('--workers must be between 1 and 8')
    checker.include_tests = False
    backend = WasmTaskBackend(checker)
    backend.task_file_pair_experiment = file_reads
    sites = validate(backend.ir, file_reads=file_reads)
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
        flags = ['-DUNI_WASM_TASKS', f'-DUNI_WASM_WORKERS={workers}', '-matomics', '-mbulk-memory'] if threaded else []
        # Match the hosted backend warning options for unused runtime functions and executor locals.
        command('clang', '--target=wasm32', '-std=c11', '-O2', '-ffreestanding', '-fstack-usage',
                '-Wall', '-Werror', '-Wno-unused-variable', '-Wno-unused-function',
                *flags, '-c', str(c_file), '-o', str(obj))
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


def run(checker, *, timeout_ms=30000, workers=1, read_files=(), write_files=(),
        read_dirs=(), write_dirs=(), stdin=False, stdout=False, stderr=False):
    """Compile and run the shared module once. A failed launch is terminal."""
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 30000:
        raise ValueError('--timeout-ms must be between 1 and 30000')
    grants = grant_arguments(read_files=read_files, write_files=write_files,
                             read_dirs=read_dirs, write_dirs=write_dirs,
                             stdin=stdin, stdout=stdout, stderr=stderr)
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory)
        build(checker, output, workers=workers, file_reads=bool(read_files),
              file_writes=bool(write_files), directory_ops=bool(read_dirs or write_dirs),
              streams=stdin or stdout or stderr, cancellation=True)
        launch = ('node', str(RUNTIME / 'js/wasm-task-run.mjs'), directory, str(workers))
        # Synchronous Wasm may never yield to a Node timer. Bound the process.
        try:
            if grants:
                return run_granted((*launch, *grants), report=output / 'report.json',
                                   timeout=timeout_ms / 1000, stdin=stdin,
                                   stdout=stdout, stderr=stderr)
            return command(*launch, timeout=timeout_ms / 1000)
        except subprocess.TimeoutExpired as error:
            raise ValueError(f'Wasm worker invocation exceeded {timeout_ms} ms') from error
