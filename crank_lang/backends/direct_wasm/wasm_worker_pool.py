"""Opt-in Direct Wasm lowering for bounded, compute-only task_scope groups.

The host owns scheduling and waits. The guest owns the call ABI, frame
allocation, ticket claims and result publication. Only the experimental
worker runner selects this backend. Ordinary Wasm modules stay single-threaded.
"""
from collections import Counter
from pathlib import Path
import re
import subprocess
import tempfile

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter, load
from crank_lang.backends.direct_wasm.wasm_abi import STACK_BOTTOM, STACK_TOP, value_type
from crank_lang.backends.direct_wasm.wasm_binary import (
    BLOCK_VOID, OP, call, const, global_get, global_set, local_get, local_set,
    local_tee, memory_op,
)
from crank_lang.backends.direct_wasm.wasm_worker_stack import WorkerStacks
from crank_lang.backends.shared.wasm_work import work_batch
from crank_lang.backends.shared.wasm_worker_launch import grant_arguments, run_granted
from crank_lang.frontend.frontend import NUMBERS, TASK_EXECUTOR, Ty, core_module_path, expression_children
from crank_lang.integer_types import FIXED_WIDTH_INTEGERS, INTEGER_TYPES
from crank_lang.semantics.ownership import affine
from crank_lang.semantics.task_report import report


WORKER_ATOMICS = frozenset(name for name in FIXED_WIDTH_INTEGERS if INTEGER_TYPES[name].bits in (32, 64))


def i32(n):
    return const(n, 'i32')


def validate_groups(ir, graph):
    """Use only the groups the loan, effects and eligibility passes approved."""
    if 'main' not in ir.functions or ir.functions['main'].attrs['return'].name != 'i32':
        raise ValueError('expected main(host: Host) -> i32')
    if ir.foreign_functions or ir.native_providers or ir.exports or ir.tests:
        raise ValueError('foreign functions, providers, C exports and tests are unsupported')
    live = graph.reachable(['main'])
    effects, spawned = set(), []
    for name in sorted(live):
        uses, edges = graph.direct(name)
        effects.update(uses)
        spawned.extend(edge.target for edge in edges if edge.node.attrs.get('task_spawn'))
    if effects - {'threads'}:
        raise ValueError('unsupported host effects: ' + ', '.join(sorted(effects - {'threads'})))
    if 'threads' not in effects:
        raise ValueError('main must reach task.parallel(host)')
    tasks = [entry for entry in report(ir) if entry['function'] in live]
    if not tasks or len(tasks) != len(spawned):
        raise ValueError('expected groups of direct task calls reachable from main')
    worker_functions = graph.reachable(spawned)
    if worker_functions & {entry['function'] for entry in tasks}:
        raise ValueError('nested task groups are unsupported')
    widths = Counter()
    for task in tasks:
        if task.get('runs') != 'pool' or not task['beside']:
            raise ValueError('expected at least two adjacent pool-eligible spawns')
        widths[len(task['beside']) + 1] += 1

    def check_type(ty, worker):
        if ty is None or ty.name in NUMBERS or ty.name in {'bool', 'void'}:
            return
        if ty.name in {'error', 'array', 'slice', 'ref'}:
            return check_type(ty.elem, worker)
        record = ir.records.get(ty.name)
        if record is not None:
            if record.attrs.get('base_atomic') or record.attrs.get('error_enum'):
                return
            if work_batch(record, ir.records):
                return
            if core_module_path(record.token) == 'host':
                # The caller mints Host to select an executor. Even a
                # borrowed, unused capability must stay out of task frames.
                if worker:
                    raise ValueError(f'unsupported worker host capability {ty}')
                return
            if (record.kind == 'type' and not affine(ty, ir.records)
                    and all(f.attrs['type'].name in NUMBERS | {'bool'} for f in record.children)):
                return
        raise ValueError(f'unsupported task program type {ty}')

    for name in sorted(live):
        fn = ir.functions[name]
        worker = name in worker_functions
        check_type(fn.attrs['return'], worker)
        for param in fn.attrs['params']:
            check_type(param.attrs['type'], worker)
        pending = list(fn.children)
        while pending:
            node = pending.pop()
            if node.kind == 'call':
                target, _ = ir.call_parts(node)
                if target not in live and target not in {'fail', 'assert', 'assert_equal', 'view', 'int.wrapping_add'}:
                    raise ValueError(f'unsupported indirect call or intrinsic {target}')
            if node.kind not in {'bind', 'assign', 'expr', 'return', 'if', 'while', 'break', 'continue',
                                 'literal', 'name', 'binary', 'prefix', 'deref', 'index', 'array', 'slice', 'member',
                                 'cast', 'call', 'enum_take', 'enum_is', 'record', 'variant'}:
                raise ValueError(f'unsupported operation {node.kind} at line {node.token.line}')
            check_type(node.attrs.get('resolved'), worker)
            pending.extend(expression_children(node))
            for key in ('body', 'else'):
                pending.extend(node.attrs.get(key, ()))
    return {name: index for index, name in enumerate(sorted(set(spawned)), 1)}, widths


def invoke(backend, name, frame):
    """The first ABI word is always the caller-owned error-union address."""
    params, result = backend.signature(backend.ir.functions[name])
    if result is not None or not params or params[0] != 'i32':
        raise ValueError('task must return through the shared result address')
    return (b''.join(frame + memory_op(ty + '.load', offset=8 * (i + 1))
                     for i, ty in enumerate(params)) + call(backend.functions[name]))


class TaskEmitter(MemoryEmitter):
    def generate(self):
        if self.fn.attrs.get('base_atomic') and any(p.attrs.get('readonly') for p in self.params):
            code = self.atomic_body()
            if code is None:
                raise ValueError(f'no shared atomic lowering for {self.fn.value}')
            return code
        self.pending_tasks = {}
        code = super().generate()
        if self.pending_tasks:
            raise ValueError('task frames left unjoined')
        return code

    def statement(self, node):
        # Wait before *any* work on the next statement, including cached
        # element addresses or an argument that can leave through try.
        waited = node.attrs.get('task_wait')
        before = self.group(waited) if waited else b''
        return before + super().statement(node)

    def statement_body(self, node):
        if node.kind != 'bind' or not node.attrs.get('task_parallel'):
            return super().statement_body(node)
        source = node.children[0]
        if not source.attrs.get('task_spawn') or node.attrs['resolved'].name != 'error':
            raise ValueError('expected an error-valued task spawn')
        executor = node.attrs['task_parallel']
        if self.pending_tasks and self.executor != executor:
            raise ValueError('inconsistent task group executors')
        self.executor = executor
        result = self.slot(node.attrs['resolved'])
        code = self.invoke_call(source, into=result)
        self.env[node.value] = result
        return code

    def plain_call(self, n, name, parts, into):
        if not n.attrs.get('task_spawn'):
            return super().plain_call(n, name, parts, into)
        # Each argument is evaluated once, at its spawn. Keep the existing
        # snapshots of aggregates and the actual addresses of borrowed data.
        params, _ = self.backend.signature(self.backend.ir.functions[name])
        if into is None or len(params) != len(parts) + 1:
            raise ValueError('unsupported task frame signature')
        frame = self.slot(Ty('array', Ty('u64'), len(params) + 1))
        code = frame + i32(self.backend.worker_targets[name]) + memory_op('i32.store')
        for index, (ty, value) in enumerate(zip(params, [into, *parts]), 1):
            code += frame + value + memory_op(ty + '.store', offset=8 * index)
        handle = n.attrs['task_spawn'][0]
        self.pending_tasks[handle] = (name, frame)
        # A library accepting an executor can be called both ways in one
        # run. A sequential executor finishes the task at its own spawn.
        code += self.enabled() + OP['i32.eqz'] + OP['if'] + BLOCK_VOID
        code += self.flush_params(self.param_caches) + invoke(self.backend, name, frame)
        return code + self.reload_params() + OP['end']

    def enabled(self):
        executor = self.name_storage(self.executor)
        return local_get(executor) if isinstance(executor, int) else executor + load(TASK_EXECUTOR)

    def reload_params(self):
        return b''.join(local_get(param) + self.backend.load(ty) + local_set(cache)
                        for cache, (param, ty) in self.param_caches.items())

    def group(self, handles):
        if list(self.pending_tasks) != list(handles) or len(handles) < 2:
            raise ValueError('mismatched task wait')
        tasks = [self.pending_tasks.pop(handle) for handle in handles]
        if not self.backend.emitted:
            self.backend.define_dispatch()
        self.backend.emitted[len(tasks)] += len(tasks)
        width = min(len(tasks) - 1, self.backend.workers)
        # The prefix reserves one task per peer. The caller runs the first
        # task and everyone competes for the remaining frame pointers.
        queued = tasks[1:-width]
        frames = self.slot(Ty('array', Ty('u32'), width + len(queued)))
        code = self.enabled() + OP['if'] + BLOCK_VOID + self.flush_params(self.param_caches)
        for i, (_, frame) in enumerate(tasks[-width:][::-1] + queued):
            code += frames + frame + memory_op('i32.store', offset=4 * i)
        active = self.local(Ty('u32'))
        code += i32(width) + global_get(self.backend.stack_global) + frames + i32(len(queued))
        code += call(self.backend.begin) + local_set(active)
        code += invoke(self.backend, *tasks[0])
        code += local_get(active) + OP['if'] + BLOCK_VOID
        if queued:
            code += call(self.backend.drain)
        code += call(self.backend.join) + OP['else']
        # A zero response is permitted only before publication (ticket
        # exhaustion). After any publication all failures are terminal.
        for name, frame in tasks[1:]:
            code += invoke(self.backend, name, frame)
        return code + OP['end'] + self.reload_params() + OP['end']

    def atomic_body(self):
        """Use SC Wasm ops for both relaxed and SC requests, never plain accesses."""
        params = self.fn.attrs['params']
        match = re.search(r'__(load|store|swap|compare_exchange|wrapping_add)__ct_\d+$', self.fn.value)
        if not match or not params[0].attrs.get('readonly'):
            raise ValueError(f'no shared atomic lowering for {self.fn.value}')
        operation = match[1]
        target = params[0].attrs['type']
        cell = self.backend.ir.records[target.name]
        if len(cell.children) != 1:
            raise ValueError(f'unsupported worker atomic layout {target}')
        ty = cell.children[0].attrs['type']
        if ty.name not in WORKER_ATOMICS or self.layout(target).offset('f_value') != 0:
            raise ValueError(f'unsupported worker atomic cell {ty}')
        width = value_type(ty)
        wide = int(width == 'i64')
        op = {'load': 0x10, 'store': 0x17, 'wrapping_add': 0x1e, 'swap': 0x41, 'compare_exchange': 0x48}
        instruction = bytes([0xfe, op[operation] + wide, 2 + wide, 0])
        if operation != 'compare_exchange':
            return local_get(0) + (local_get(1) if operation != 'load' else b'') + instruction
        result = self.layout(self.fn.attrs['return'])
        observed = self.local(ty)
        code = local_get(1) + local_get(2) + local_get(3) + instruction + local_set(observed)
        code += local_get(0) + local_get(observed) + local_get(2) + OP[width + '.eq']
        code += memory_op('i32.store8', offset=result.offset('f_swapped'))
        return code + local_get(0) + local_get(observed) + memory_op(width + '.store', offset=result.offset('f_observed'))


class DirectTaskBackend(DirectWasmBackend):
    """Compile the private group ABI only for trusted, admitted programs."""

    def __init__(self, checker, workers):
        if type(workers) is not int or not 1 <= workers <= 8:
            raise ValueError('expected 1 to 8 Direct Wasm workers')
        # The dispatch function calls the task bodies after language emission.
        # Keep their indices stable and their complete bodies available.
        super().__init__(checker, inline_calls=False)
        self.workers = workers

    def validate(self):
        if self.left_out is not None:
            return super().validate()  # Keep the ordinary, unshared diagnostic module.
        # Report disallowed effects even when the scalar backend cannot
        # lower the corresponding host intrinsic.
        self.worker_targets, self.expected = validate_groups(self.program, self.graph)
        super().validate()
        # Do not reserve pages for workers no checked group can ever use.
        self.workers = min(self.workers, max(self.expected) - 1)
        if (not self.memory or self.needs_allocator or self.arena_enabled or self.region_enabled
                or self.strings or self.tables or self.dyn_tables or self.identity_global is not None
                or self.io_calls):
            raise ValueError('Direct task groups require stack storage only')
        self.begin = self.module.import_function('env', 'begin_group', ('i32',) * 4, 'i32')
        self.join = self.module.import_function('env', 'join_group', (), None)
        self.worker_stacks = WorkerStacks(self.module, self.workers + 1, initial=self.workers.to_bytes(4, 'little'))
        self.worker_emitter = TaskEmitter
        self.emitted = Counter()

    def generate(self):
        super().generate()
        if self.left_out is not None:
            return
        if self.expected != self.emitted:
            raise ValueError('emitted task groups differ from the checked groups')
        self.define_entries()
        return self.module.encode(), self.manifest

    def define_entries(self):
        """No entry can reset an existing stack, reuse a trapped frame or run main twice."""
        sp = global_get(self.stack_global)
        bottom = global_get(self.worker_stacks.bottom)
        trap = OP['if'] + BLOCK_VOID + OP['unreachable'] + OP['end']
        ran = self.module.declare_global('i32', 0)
        main = self.module.declare_function((), 'i32', export='uni_run')
        code = sp + i32(STACK_TOP) + OP['i32.ne'] + global_get(ran) + OP['i32.or'] + trap
        code += i32(1) + global_set(ran) + call(self.functions['main'])
        code += sp + i32(STACK_TOP) + OP['i32.ne'] + trap
        self.module.define_function(main, (), code)
        self.manifest['__run'] = {'symbol': 'uni_run', 'params': [], 'return': 'i32'}

        # ticket = generation:16 | aligned frame on page zero:13 | phase:3
        # The ticket word lives at byte four of this instance's own page.
        peer = self.module.declare_function(('i32',), 'i32', export='run_peer')
        ticket = local_get(0)
        word = bottom + i32(STACK_BOTTOM - 4) + OP['i32.sub']
        top = bottom + i32(STACK_TOP - STACK_BOTTOM) + OP['i32.add']
        reject = OP['if'] + BLOCK_VOID + i32(0) + OP['return'] + OP['end']
        # A trap before a frame reservation can leave sp == top. Latch
        # entry until a successful completion, even for a frameless task.
        busy = self.module.declare_global('i32', 0)
        code = bottom + i32(STACK_BOTTOM) + OP['i32.le_u'] + reject
        code += sp + top + OP['i32.ne'] + global_get(busy) + OP['i32.or'] + reject
        code += ticket + i32(65536) + OP['i32.lt_u'] + reject
        code += ticket + i32(7) + OP['i32.and'] + reject
        frame = local_get(1)
        code += ticket + i32(65535) + OP['i32.and'] + local_tee(1) + i32(STACK_BOTTOM) + OP['i32.lt_u'] + reject
        code += frame + i32(STACK_TOP - 16) + OP['i32.gt_u'] + reject

        def transition(before, after):
            def state(phase):
                return ticket + i32(phase) + OP['i32.or']
            return word + state(before) + state(after) + b'\xfe\x48\x02\x00' + state(before) + OP['i32.ne']

        code += transition(0, 1) + reject + i32(1) + global_set(busy)
        # Never inspect the frame until the exact generation and address have
        # been claimed. The owner can recycle it immediately after completion.
        code += frame + call(self.dispatch)
        if self.drain is not None:
            code += call(self.drain)
        code += sp + top + OP['i32.ne'] + trap
        code += transition(1, 2) + reject + i32(0) + global_set(busy) + i32(1)
        self.module.define_function(peer, ('i32',), code)

    def define_dispatch(self):
        # The first group is emitted after reserving every language function
        # index, before the scalar emitter checks all defined bodies.
        self.dispatch = self.module.declare_function(('i32',), None)
        self.drain = self.module.declare_function((), None) if max(self.expected) > self.workers + 1 else None
        frame = local_get(0)
        code = frame + memory_op('i32.load') + local_set(1) + OP['block'] + BLOCK_VOID
        for name, selector in self.worker_targets.items():
            code += local_get(1) + i32(selector) + OP['i32.eq'] + OP['if'] + BLOCK_VOID
            code += invoke(self, name, frame) + OP['br'] + b'\x01' + OP['end']
        code += OP['unreachable'] + OP['end']
        self.module.define_function(self.dispatch, ('i32',), code)

        if self.drain is not None:
            # Page zero bytes 12 and 16 hold the next and exclusive end
            # addresses. The host sets both before publishing any tickets.
            # At most nine final fetches can overshoot the page boundary.
            code = i32(16) + memory_op('i32.load') + local_tee(0) + OP['if'] + BLOCK_VOID
            code += OP['block'] + BLOCK_VOID + OP['loop'] + BLOCK_VOID
            code += i32(12) + i32(4) + b'\xfe\x1e\x02\x00' + local_tee(1)  # i32.atomic.rmw.add
            code += local_get(0) + OP['i32.ge_u'] + OP['br_if'] + b'\x01'
            code += local_get(1) + memory_op('i32.load') + call(self.dispatch)
            code += OP['br'] + b'\x00' + OP['end'] * 3
            self.module.define_function(self.drain, ('i32', 'i32'), code)


def build(checker, *, workers=1):
    """Return one admitted module and its fixed number of peer pages."""
    checker.include_tests = False
    backend = DirectTaskBackend(checker, workers)
    binary, _ = backend.generate()
    return binary, backend.workers


def run(checker, *, workers=1, timeout_ms=30000, read_files=(), write_files=(),
        read_dirs=(), write_dirs=(), stdin=False, stdout=False, stderr=False):
    """Run once. Only the guest can choose a pre-publication caller path."""
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 30000:
        raise ValueError('--timeout-ms must be between 1 and 30000')
    grants = grant_arguments(read_files=read_files, write_files=write_files,
                             read_dirs=read_dirs, write_dirs=write_dirs,
                             stdin=stdin, stdout=stdout, stderr=stderr)
    binary, slots = build(checker, workers=workers, io=bool(grants))
    host = Path(__file__).resolve().parents[3] / 'runtime/js/wasm-direct-task-run.mjs'
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'direct.wasm'
        path.write_bytes(binary)
        launch = ('node', host, path, str(slots), str(workers))
        try:
            # Synchronous Wasm may never yield to a Node timer. Bound the
            # whole process, including startup and all worker exits.
            if grants:
                return run_granted((*launch, *grants), report=path.with_name('report.json'),
                                   timeout=timeout_ms / 1000, stdin=stdin,
                                   stdout=stdout, stderr=stderr)
            result = subprocess.run(launch, capture_output=True, text=True, timeout=timeout_ms / 1000)
        except subprocess.TimeoutExpired as error:
            raise ValueError(f'Direct Wasm worker invocation exceeded {timeout_ms} ms') from error
        if result.returncode:
            raise ValueError(result.stderr.strip() or f'node exited with {result.returncode}')
        if not result.stdout.strip():
            raise ValueError('missing Direct Wasm worker report')
        return result.stdout
