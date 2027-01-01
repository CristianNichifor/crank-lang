"""Opt-in Clang Wasm execution of nonnested task groups on Node workers."""
from collections import Counter
from functools import partial
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
import re
import subprocess
import tempfile

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.shared.backend_arena import reached_program
from crank_lang.backends.shared.wasm_work import check_io_workers, require_worker_program, work_batch, work_owner
from crank_lang.backends.shared.wasm_worker_launch import grant_arguments, run_granted
from crank_lang.frontend.frontend import HOST_NETWORK_GRANT_INTRINSICS, FLOAT_BITS_INTRINSICS, NUMBERS, TASK_CANCEL, TIME_CLOCK, core_module_path, expression_children
from crank_lang.frontend.traits import source_name
from crank_lang.semantics.host_uses import HostUses
from crank_lang.semantics.function_effects import (
    _KNOWN_INTRINSICS, _KNOWN_NODES, check_compute_worker_effects, check_worker_host_effects,
)
from crank_lang.semantics.ownership import affine
from crank_lang.semantics.task_report import report
from crank_lang.semantics.task_io import (
    require_worker_network_peers, validate_worker_network, worker_grant_rounds, worker_io_groups, worker_io_right, worker_io_site,
)
from crank_lang.semantics.task_file_candidates import native_file_read_groups


RUNTIME = Path(__file__).resolve().parents[3] / "runtime"


class WasmTaskBackend(CBackend):
    # The worker header rejects builds without wasm32 atomics. Keep the
    # same translation unit usable as a plain scalar reference.
    atomic_guard = "#ifdef UNI_WASM_TASKS"

    def emission_program(self, ir):
        # Admission and the fixed stack budget cover the command entry's
        # reachable functions. Only those functions may emit worker frames.
        return reached_program(ir)

    def atomic_body(self, fn, signature):
        body = super().atomic_body(fn, signature)
        # Only the constructor operates on fresh storage. Never accept
        # plain accesses through a shared ref if an operation lacks lowering.
        if body is None and fn.attrs.get('base_atomic') and any(
                p.attrs.get('readonly') for p in fn.attrs['params']):
            raise ValueError(f'no shared atomic lowering for {fn.value}')
        return body

    worker_file_io = False
    worker_cancellation = False
    worker_streams = False
    worker_network = False

    def task_file_groups(self, fn):
        if self.worker_file_io:
            return worker_io_groups(fn.children, self.ir, cancellation=self.worker_cancellation,
                                    streams=self.worker_streams, network=self.worker_network)
        return super().task_file_groups(fn)

    def task_file_wait(self, frames, spawns, deadline=None, *, pipe_steps=()):
        if pipe_steps:
            raise AssertionError("native pipe steps cannot run on Wasm workers")
        # The host grants distinct regular files and issues each handle once.
        # Checked source loans keep each FileAccess and output buffer exclusive.
        self.line("#if UNI_TASK_FILE_PAIR_ENABLED")
        group = self.fresh("task_group")
        tasks = ", ".join(f"&{frame}.task" for frame, _, _ in frames)
        self.line(f"uni_task *{group}[] = {{{tasks}}};")
        executor = frames[0][2]
        if self.worker_file_io:
            files = [(f"{frame}.a{index}", worker_io_right(spawn, self.ir))
                     for (frame, _, _), spawn in zip(frames, spawns, strict=True)
                     if (index := worker_io_site(spawn, self.ir)[1]) is not None]
            if files:
                guards = [f"(({file}->f_rights & {right}u) == {right}u)" for file, right in files if right]
                handles = ", ".join(f"{file}->f_handle" for file, _ in files)
                guards.append(f"uni_worker_file_group_safe((int[]){{{handles}}}, {len(files)})")
                executor = "(" + " && ".join([executor, *guards]) + ")"
        if self.worker_network == 'slots' and worker_grant_rounds(spawns, self.ir, self.worker_count):
            # A refused file guard serializes every round on the caller.
            # Keep turn wrappers for this fallback so completed reads are
            # never repeated and a waiting socket yields to later tasks.
            enabled = self.fresh("grant_parallel")
            self.line(f"uni_u8 {enabled} = {executor};")
            executor = enabled
            turns = self.fresh("grant_turns")
            self.line(f"uni_worker_turn {turns}[{len(frames)}];")
            for i in range(len(frames)):
                self.line(f"{turns}[{i}] = (uni_worker_turn){{{{uni_worker_step, 0}}, {group}[{i}]}};")
                self.line(f"if ({frames[0][2]}) {group}[{i}] = &{turns}[{i}].task;")
            self.line("for (;;) {")
            self.line(f"uni_task_group({group}, {len(frames)}, {executor});")
            pending = " || ".join(f"{turns}[{i}].task.state == 1" for i in range(len(frames)))
            self.line(f"if (!({pending})) break;")
            self.line("uni_worker_grant_turn(2);")
            self.line("}")
        else:
            self.line(f"uni_task_group({group}, {len(frames)}, {executor});")
        for frame, local, _ in frames:
            self.line(f"{local} = {frame}.result;")
        self.line("#endif")

    def runtime_text(self, name):
        text = super().runtime_text(name)
        if name == 'c_runtime.h':
            text += "\n" + super().runtime_text("c_wasm_tasks.h")
            if self.worker_network == 'slots':
                text += """
#ifdef UNI_WASM_TASKS
__attribute__((import_module("env"), import_name("net_grant_turn")))
extern int uni_worker_grant_turn(int);
typedef struct { uni_task task; uni_task *target; } uni_worker_turn;
static void uni_worker_step(uni_task *task) {
    if (task->state == 2) return;
    uni_task *target = ((uni_worker_turn *)task)->target;
    uni_worker_grant_turn(1);
    target->run(target);
    task->state = uni_worker_grant_turn(0);
}
#endif
"""
            if self.worker_file_io:
                text += """
#ifdef UNI_WASM_TASKS
__attribute__((import_module("env"), import_name("file_group_safe")))
extern int uni_worker_file_group_safe(const int *, unsigned);
#endif
"""
            if self.task_file_pair_experiment:
                text += "\n#ifdef UNI_WASM_TASKS\n#define UNI_TASK_FILE_PAIR_ENABLED 1\n#endif\n"
        return text


FILE_INTRINSICS = {
    "fs": {"host_path_open", "host_file_read_at", "host_file_close"},
    "file_read": {"host_file_read"},
}


IO_INTRINSICS = {
    "fs": FILE_INTRINSICS["fs"] | {"host_file_write", "host_file_sync", "host_file_modified_ns", "host_file_size",
                                  "host_file_writeback", "host_file_sync_data",
                                  "host_file_kind", "host_file_truncate"},
    "file_read": FILE_INTRINSICS["file_read"],
    "file_lock": {"host_dir_lock"},
    "dir": {"host_path_open", "host_file_close", "host_file_sync", "host_dir_open",
            "host_dir_open_file", "host_dir_create", "host_dir_change", "host_dir_rename",
            "host_dir_mode", "host_dir_list"},
    "io": {"host_stdin_read", "write_stdout", "write_stderr", "allocator_read_stdin"},
}


CANCEL_INTRINSICS = {
    "fs": {"host_file_read_cancel", "host_file_read_at_cancel", "host_file_write_cancel"},
    "io": {"host_stdin_read_cancel", "host_stream_write_cancel"},
}


def validate(ir, *, file_reads=False, file_writes=False, directory_ops=False,
             streams=False, cancellation=False, network=False, workers=1, effect_ir=None):
    """Restrict the bridge to nonrecursive, allocation-free task groups."""
    if 'main' not in ir.functions or ir.functions['main'].attrs['return'].name != 'i32':
        raise ValueError('expected main(host: Host) -> i32')
    require_worker_program(ir)
    uses = HostUses(ir)
    live = uses.reachable(['main'])
    if network:
        validate_worker_network(ir, live, network)
    graph = {}
    spawned, compute = [], []
    cancellation = cancellation or network
    extended = file_writes or directory_ops or streams or cancellation
    file_io = file_reads or file_writes or directory_ops
    effects = {effect for name in live for effect in uses.direct(name)[0]}
    allowed = {'threads', 'files', 'anywhere'} if file_io else {'threads'}
    if streams: allowed.update(('input', 'output'))
    if cancellation or network: allowed.add('clock')
    if network: allowed.add('network')
    if effects - allowed:
        check_worker_host_effects(
            uses, ['main'], effects - allowed,
            'unsupported host effects: ' + ', '.join(sorted(effects - allowed)))
    user_workers = {}
    io_calls = set()
    host_calls = set()
    counts = Counter()
    grouped_report_entries = Counter()
    if file_io or streams or network:
        groups = (partial(worker_io_groups, cancellation=cancellation, streams=streams, network=network)
                  if extended else native_file_read_groups)
        for name in live:
            for group in groups(ir.functions[name].children, ir).values():
                if network:
                    require_worker_network_peers(group, ir, workers)
                counts[len(group) - 1] += 1
                for spawn in group[1:]:
                    identity = id(spawn.children[0])
                    io_calls.add(identity)
                    operation = worker_io_site(spawn, ir)[0]
                    if operation == 'user_file' or operation.startswith('net.user_'):
                        family = 'files' if operation == 'user_file' else 'network'
                        user_workers.setdefault(family, set()).add(ir.call_parts(spawn.children[0])[0])
                    if operation != 'compute':
                        host_calls.add(identity)
                    grouped_report_entries[name, spawn.token.line, spawn.value] += 1
        if not extended and not io_calls:
            raise ValueError('--read-file requires a complete parallel join_all scope of direct fs.read or fs.read_at calls')
    for name in live:
        _, edges = uses.direct(name)
        for edge in edges:
            if edge.node.attrs.get('task_spawn'):
                spawned.append(edge.target)
                if id(edge.node) not in host_calls:
                    compute.append(edge.target)
                    if extended:
                        check_worker_host_effects(
                            uses, [edge.target], allowed - {'threads'},
                            'worker host operations require a complete parallel join_all scope of independent direct I/O calls')
                    elif file_reads:
                        check_worker_host_effects(
                            uses, [edge.target], {'anywhere', 'files'},
                            'worker file operations require a complete group of independent direct reads')
        graph[name] = {edge.target for edge in edges}
    if 'threads' not in effects:
        raise ValueError('main must reach task.parallel(host)')
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        raise ValueError('recursive calls are unsupported on the fixed worker stack') from error

    io_functions = check_io_workers(uses, user_workers)
    check_compute_worker_effects(ir if effect_ir is None else effect_ir, compute)
    tasks = [entry for entry in report(ir) if entry['function'] in live]
    if not tasks or len(spawned) != len(tasks):
        raise ValueError('expected groups of direct task calls reachable from main')
    # The join words can be reused only after the previous group
    # returns. No generated thunk may reach a group, even via helpers.
    worker_functions = uses.reachable(spawned)
    nested = worker_functions & {entry['function'] for entry in tasks}
    if nested:
        raise ValueError('nested task groups are unsupported in ' + ', '.join(sorted(nested)))
    # The report lists each group once per task, with every other handle
    # in beside. Check widths independently so mixed groups cannot mask a
    # missing thunk or a mis-sized compiler submission.
    compute_counts = Counter()
    for entry in tasks:
        key = entry['function'], entry['line'], entry['task']
        if grouped_report_entries[key]:
            grouped_report_entries[key] -= 1
            continue
        if entry.get('runs') != 'pool' or not entry['beside']:
            raise ValueError(f"{entry['function']} line {entry['line']}: expected at least two adjacent pool-eligible spawns")
        compute_counts[len(entry['beside']) + 1] += 1
    if any(grouped_report_entries.values()) or sum(compute_counts.values()) + len(io_calls) != len(tasks):
        raise ValueError('all spawned file operations require independent loans and implicit joins')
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

    def check_type(ty, worker):
        if ty is None or owner_io:
            return
        if (network == 'slots' and ty.name in ir.records
                and core_module_path(ir.records[ty.name].token) == 'net'
                and source_name(ir.records[ty.name].value) in {'Grants', 'GrantedConnection', 'GrantReady'}):
            return
        if (cancellation or network) and ty in (TASK_CANCEL, TIME_CLOCK):
            return
        if (file_io or streams or network) and ty.name == 'str':
            return
        if ty.name in {'error', 'array', 'slice', 'ref'}:
            check_type(ty.elem, worker)
        elif ty.name in ir.records and ir.records[ty.name].attrs.get('base_atomic'):
            # The frontend marks only declarations from the bundled base:atomic
            # module. It checks cell widths, privacy and constant memory orders.
            return
        elif ty.name in ir.records and (ir.records[ty.name].attrs.get('error_enum')
                                        or work_batch(ir.records[ty.name], ir.records)):
            return
        elif ty.name in ir.records and work_owner(ir.records[ty.name], ir.records):
            if worker:
                raise ValueError(f'work team ownership must stay on the caller: {ty}')
        elif ty.name in ir.records and core_module_path(ir.records[ty.name].token) == 'host':
            return  # The compiler constructs Host to mint the executor.
        elif (extended and ty.name in ir.records
              and core_module_path(ir.records[ty.name].token) == 'fs'
              and source_name(ir.records[ty.name].value) == 'Kind'):
            return  # fs.kind returns a payload-free metadata tag.
        elif (network and ty.name in ir.records
              and core_module_path(ir.records[ty.name].token) == 'net'
              and source_name(ir.records[ty.name].value) in {'Connection', 'Reader', 'Writer', 'CancelSignal'}):
            return
        elif ty.name not in NUMBERS and ty.name not in {'bool', 'void'} and not plain_record(ty):
            raise ValueError(f'unsupported task program type {ty}')

    for name in sorted(live):
        fn = ir.functions[name]
        worker = name in worker_functions
        owner_io = extended and not worker
        check_type(fn.attrs['return'], worker)
        for param in fn.attrs['params']:
            check_type(param.attrs['type'], worker)
        pending = list(fn.children)
        while pending:
            node = pending.pop()
            if node.kind == 'call':
                target, _ = ir.call_parts(node)
                # The scalar reference body of atomic.wrapping_add uses this
                # intrinsic. The shared module emits one atomic fetch-add.
                scalar_add = fn.attrs.get('base_atomic') and target == 'int.wrapping_add'
                module = core_module_path(fn.token)
                intrinsics = IO_INTRINSICS if extended else FILE_INTRINSICS
                host_intrinsic = (target in intrinsics.get(module, ())
                                  or cancellation and target in CANCEL_INTRINSICS.get(module, ()))
                network_intrinsic = network and module == 'net' and target in {
                    'host_net_take', 'host_net_close', 'host_net_read', 'host_net_write',
                    'host_net_read_cancel', 'host_net_write_cancel'}
                if network == 'slots' and module == 'net' and target in HOST_NETWORK_GRANT_INTRINSICS:
                    network_intrinsic = True
                clock_intrinsic = ((cancellation or network) and fn.attrs.get('compiler_helper')
                                   and target == '__time_monotonic_ns')
                builtin = ((file_io or streams or network) and target == 'view') or (streams and target == 'print')
                if (network and target in {'int.wrapping_add', 'int.wrapping_mul'}
                        or network == 'slots' and target == 'int.wrapping_shift_left'):
                    builtin = True
                owner_builtin = (owner_io and target in _KNOWN_INTRINSICS
                                 and target not in {'read_stdin', 'allocator_read_file'})
                if node.attrs.get('indirect') or (
                        target not in live and target not in FLOAT_BITS_INTRINSICS and target != 'fail' and not scalar_add
                        and not builtin and not host_intrinsic and not owner_builtin and not clock_intrinsic
                        and not network_intrinsic):
                    raise ValueError(f'unsupported indirect call or intrinsic {target}')
            if not ((owner_io or name in io_functions) and node.kind in _KNOWN_NODES) and node.kind not in {'bind', 'assign', 'expr', 'return', 'if', 'while', 'break', 'continue',
                                 'literal', 'name', 'binary', 'prefix', 'deref', 'index', 'array', 'slice', 'member',
                                 'cast', 'call', 'enum_take', *(['enum_borrow'] if 'layouts' in node.attrs else ()), 'enum_is', 'record', 'variant', *({'defer', 'enum', 'enum_tag'} if file_io or streams or network else set())}:
                raise ValueError(f'unsupported operation {node.kind} at line {node.token.line}')
            check_type(node.attrs.get('resolved'), worker)
            pending.extend(expression_children(node))
            for key in ('body', 'else', 'arms'):
                pending.extend(node.attrs.get(key, ()))
    counts.update({width: total // width for width, total in compute_counts.items()})
    return counts


def command(*args, timeout=30):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise ValueError(result.stderr.strip() or f'{args[0]} exited with {result.returncode}')
    return result.stdout


def build(checker, output, *, worker_only=True, workers=1, file_reads=False,
          file_writes=False, directory_ops=False, streams=False, cancellation=False, network=False):
    """Emit the shared module and optionally a matching scalar reference."""
    if type(workers) is not int or not 1 <= workers <= 8:
        raise ValueError('--workers must be between 1 and 8')
    checker.include_tests = False
    backend = WasmTaskBackend(checker)
    backend.worker_cancellation = cancellation or network
    backend.worker_streams = streams
    backend.worker_network = network
    backend.worker_count = workers
    backend.worker_file_io = file_writes or directory_ops or streams or cancellation or network
    backend.task_file_pair_experiment = file_reads or file_writes or directory_ops or streams or network
    sites = validate(backend.ir, file_reads=file_reads, file_writes=file_writes,
                     directory_ops=directory_ops, streams=streams, cancellation=cancellation,
                     network=network, workers=workers, effect_ir=backend.program)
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


def run(checker, *, timeout_ms=30000, workers=1, read_files=(),
        read_dirs=(), write_dirs=(), stdin=False, stdout=False, stderr=False):
    """Compile and run the shared module once. A failed launch is terminal."""
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 30000:
        raise ValueError('--timeout-ms must be between 1 and 30000')
    grants = grant_arguments(read_files=read_files,
                             read_dirs=read_dirs, write_dirs=write_dirs,
                             stdin=stdin, stdout=stdout, stderr=stderr)
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory)
        build(checker, output, workers=workers, file_reads=bool(read_files),
              file_writes=bool(write_dirs), directory_ops=bool(read_dirs or write_dirs),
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
