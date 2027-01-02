"""Experimental typed IR -> core Wasm, without C or external compilers.

Every emitted function is checked against the supported subset, including dead
branches and unused functions. W001 means unsupported lowering, never fallback.
"""
from dataclasses import replace
from pathlib import Path
import copy
import json
import math
import struct
from tempfile import TemporaryDirectory
from crank_lang.frontend.builtin_registry import having
from crank_lang.frontend.frontend import expression_children, HOST_NETWORK_GRANT_INTRINSICS, HOST_NETWORK_SERVE, BUFFER_TYPE_OPERANDS, Fault, Ty, VOID, BOOL, NUMERIC_INTRINSICS, INT_CHECKED_INTRINSICS, INT_COUNT_INTRINSICS, INT_WIDE_INTRINSICS, entry_result, error_messages
from crank_lang.ir.ir import lower, _lower_owned_fresh
from crank_lang.backends.shared.backend_ops import report_path
from crank_lang.backends.shared.backend_cleanup import owners_after
from crank_lang.backends.shared.destruction_functions import with_destruction_functions
from crank_lang.backends.shared.backend_sequence import plan_eager, plan_assignment, plan_return, StepKind
from crank_lang.backends.shared.wasm_binary import memory_init, memory_op, Module, OP, BLOCK_VOID, VALTYPE, uleb, local_get, local_set, local_tee, global_get, global_set, const, call, call_indirect
from crank_lang.backends.shared.backend_arena import direct_heap_calls, uses_arena, uses_fixed_regions, reached_program
from crank_lang.semantics.host_uses import HostUses
from crank_lang.backends.shared.backend_layouts import BackendLayouts, niche_tag
from crank_lang.integer_types import INTEGER_TYPES, LANGUAGE_INTEGERS
from crank_lang.backends.direct_wasm.wasm_abi import SCALARS, is_aggregate, value_type, signature, align, MEMORY_PAGES
from crank_lang.backends.shared.resource_profile import (MEMORY_ARTIFACT, PROFILE_ARTIFACT, STACK_TOP, WASM_PAGE_BYTES,
                              check_base_modules, emitted_profile, has_wasm_evidence, prepare_freestanding,
                              validate_memory_bound, validate_profile, validate_wasm_memory_pages,
                              write_bounded_evidence, validate_memory_limit, resolve_wasm_memory_pages, memory_limit_pages, static_pages,
                              verify_freestanding_wasm, verify_wasm_memory, write_memory_evidence,
                              write_profile_evidence)
from crank_lang.backends.direct_wasm import wasm_error_data, wasm_numeric
from crank_lang.backends.direct_wasm.wasm_frame import forward_frame_cells, merge_frames, promote_frame_cells
from crank_lang.backends.direct_wasm.wasm_bulk import expand_small_bulk, repeated_functions
from crank_lang.backends.direct_wasm.wasm_cells import reuse_cells
from crank_lang.backends.direct_wasm.wasm_code import (_remember, branch_and_exits, complement_tests, drop_masked_range_checks, flatten_or, fold_offsets, forward_loads, mask_tests,
                       remove_local_copies, reuse_checked_byte_loads, tee_pairs, thread_width_chains)
from crank_lang.backends.direct_wasm.wasm_ranges import drop_decided_checks
from crank_lang.backends.direct_wasm.wasm_temps import float_offsets, forward_temporaries, join_temporaries, narrow_extended_locals
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.direct_wasm import wasm_inline
from crank_lang.backends.c.native_freestanding import (NO_TRAP_ARTIFACT, literal_count, masked_count, proven_floor_divisor,
                                                       no_trap_wasm_evidence, proven_no_trap_operator, proven_operator)
from crank_lang.ir.call_count_sums import module_call_count_additions
from crank_lang.ir.loop_accumulators import module_bounded_accumulator_operations
from crank_lang.ir.monotone_offsets import module_monotone_offsets
from crank_lang.ir.stable_names import function_order

IO_INTRINSICS = {"print", "read_stdin", "write_stdout", "write_stderr", "host_path_open", "host_file_sync", "host_file_modified_ns", "host_file_size", "host_file_kind", "host_file_truncate", "host_dir_create", "host_dir_change", "host_dir_rename", "host_dir_mode", "host_file_read", "host_file_read_at", "host_file_write", "host_file_close", "host_stdin_read", "host_dir_open", "host_dir_open_file", "host_dir_lock", "host_dir_list", "__time_monotonic_ns", "__time_wall_ns", "__time_sleep_ns",
                 "host_net_take", "host_net_read", "host_net_write", "host_net_close",
                 "host_net_read_cancel", "host_net_write_cancel",
                 "host_file_writeback", "host_file_sync_data",
                 "host_file_read_cancel", "host_file_read_at_cancel", "host_file_write_cancel",
                 "host_stdin_read_cancel", "host_stream_write_cancel",
                 "allocator_read_stdin", "allocator_read_file", "host_random_fill",
                 "os.args", "os.env", "host_net_listen"} | HOST_NETWORK_GRANT_INTRINSICS | HOST_NETWORK_SERVE
FLOAT_FORMATTER_MODULE = "core.format_float"
PARSE_MODULE = Path(__file__).resolve().parents[3] / "core" / "parse.crk"


def drop_unused_parsers(ir):
    """Keep only the core/parse functions the rest of the program reaches.

    Its trait impls are ordinary functions, one per type, so without this a
    program that parses an i32 carries the float parsers and their tables.
    """
    owned = {name for name, fn in ir.functions.items() if Path(fn.token.file or "") == PARSE_MODULE}
    if not owned:
        return ir
    roots = [name for name in ir.functions if name not in owned]
    pending, reached = list(roots), set(roots)
    while pending:
        nodes = list(ir.functions[pending.pop()].children)
        while nodes:
            node = nodes.pop()
            name = ir.call_parts(node)[0] if node.kind == "call" else node.value if node.kind == "function_ref" else None
            if name in ir.functions and name not in reached:
                reached.add(name)
                pending.append(name)
            nodes.extend([*expression_children(node), *node.attrs.get("body", ()), *node.attrs.get("else", ())])
    return replace(ir, functions={name: fn for name, fn in ir.functions.items() if name in reached})


class FloatFormatterRequired(Exception):
    """The program prints floats on a host that has no float formatter.

    The caller recompiles with core/format_float as an implicit module
    (see modules.ModuleLoader.discover) and builds again.
    """


# Where a failed check copies its report: the words below STACK_BOTTOM, which
# nothing else uses. A WASI build puts its iovec in front.
TRAP_TEXT, TRAP_TEXT_BYTES = 16, 1000
from crank_lang.backends.shared.wasm_binary import LINE_MARK, LINE_MARK_BYTES, LINE_MARK_TAIL, LOCATION_MARK_BIT


def _rewritten(code, local_count, function_arity, debug_frames=(), *, verify=None, repeated=None):
    """Apply the Wasm instruction passes in order, returning code and added locals.

    repeated says whether the function may run many times, which decides where
    small copies and fills are expanded; None expands none."""
    code = fold_offsets(code)
    if verify:
        verify("fold_offsets", code, 0)
    added = ()
    if repeated is not None:
        code, added = expand_small_bulk(code, local_count, repeated, function_arity)
        if verify:
            verify("expand_small_bulk", code, len(added))
        local_count += len(added)
    code = forward_frame_cells(code)
    if verify:
        verify("forward_frame_cells", code, len(added))
    code, cells = promote_frame_cells(code, local_count, function_arity, debug_frames)
    if verify:
        verify("promote_frame_cells", code, len(added) + len(cells))
    for rewrite in (merge_frames, forward_loads, flatten_or, mask_tests, drop_masked_range_checks,
                    tee_pairs, reuse_checked_byte_loads, thread_width_chains, branch_and_exits,
                    complement_tests):
        before = code
        code = rewrite(code)
        if verify:
            verify(rewrite.__name__, code, len(added) + len(cells),
                   masked_before=before if rewrite is drop_masked_range_checks else None)
    return code, added + cells


def _line_mark_id(code, at=0):
    return (code[at + 1] & 127 | (code[at + 2] & 127) << 7 | (code[at + 3] & 127) << 14
            | (code[at + 4] & 127) << 21 | (code[at + 5] & 15) << 28)


def _split_line_marks(code):
    """(code without its line marks, [(offset in it of the instruction a mark
    stood in front of, line id)]).

    A mark is found by its bytes rather than by decoding: the tail of its
    constant and the drop, behind i64.const and four LEB bytes that go on.
    Inside another instruction those eleven bytes could only be part of an
    f64 constant, whose bits would have to match 56 of them."""
    parts, marks, start, removed = [], [], 0, 0
    find, size = code.find, LINE_MARK_BYTES
    found = find(LINE_MARK_TAIL)
    while found >= 0:
        at = found - 6
        if (at >= start and code[at] == 0x42 and code[at + 1] & code[at + 2] & code[at + 3] & code[at + 4] & 0x80
                and code[at + 5] & 0xf0 == 0xc0):
            parts.append(code[start:at])
            marks.append((at - removed, _line_mark_id(code, at)))
            start, removed = at + size, removed + size
        found = find(LINE_MARK_TAIL, found + 1)
    if not marks: return code, marks
    parts.append(code[start:])
    return b"".join(parts), marks


class DirectWasmBackend:
    no_trap = False
    export_source = (None, ())  # the folder of the root file and the collections, for the file names of the surface
    _surface = None
    @property
    def surface(self):
        """The exports, described once for the entry points, the manifest and module.wit."""
        if self._surface is None:
            from crank_lang.backends.shared.build_files import release_source_name
            from crank_lang.frontend.export_surface import export_surface
            self._surface = export_surface(self.ir, checked=not self.no_trap,
                                           source_name=lambda file: release_source_name(file, *self.export_source))
        return self._surface
    component = False  # exports follow the canonical ABI
    _world = None
    @property
    def world(self):
        """The surface as a component: module.wit, the canonical entry points and module.component.wasm; E217 when it has none."""
        if self._world is None:
            from crank_lang.frontend.export_surface import component_world
            self._world = component_world(self.surface, freestanding=self.profile == "freestanding")
        return self._world
    c_bools = None  # whether a bool in memory may hold another byte than 0 and 1
    # Debug builds name the code and source line of a failed check (HOST-ABI.md,
    # "Trap reports"); _build() turns this on before generate().
    trap_reports = False
    # Debug modules with "crank.lines" (build(line_table=True)).
    line_table = False
    # Only the optional DWARF build records source binding to local mappings.
    dwarf_slots = None
    # A hosted release module with a stack: trap_report tells an exhausted stack and nothing else.
    stack_report = False
    # Only the private W3 probe installs a shared memory and its stack
    # globals during validation. Its ticketed entry replaces C wrappers,
    # whose fixed stack reset would put every instance on page zero.
    worker_stacks = None

    def install_worker_storage(self):
        pass
    worker_emitter = None
    worker_targets = frozenset()

    def __init__(self, checker, *, profile="hosted", wasm_memory_pages=None, memory_limit=None, fuse_try_push=True,
                 inline_numeric=True, elide_frames=True, inline_calls=True, _owned_lowering=False,
                 borrowed_dispatch=None, wasi=False, wasi_socket=False, whole=False, experimental_v128=False, experimental_float_v128=False):
        # Internal only. The production profiler rejects unpriced SIMD operations.
        if type(experimental_v128) is not bool:
            raise ValueError("experimental_v128 must be a bool")
        if type(experimental_float_v128) is not bool:
            raise ValueError("experimental_float_v128 must be a bool")
        self.experimental_v128 = experimental_v128
        self.experimental_float_v128 = experimental_float_v128
        self.wasi = wasi
        from crank_lang.frontend.target_files import require_wasi_socket
        require_wasi_socket(wasi_socket, wasi=wasi)
        self.wasi_socket = wasi_socket
        from crank_lang.frontend.frontend import reject_foreign_features
        reject_foreign_features(checker.program if not hasattr(checker, "exports") else checker, "Direct Wasm")
        if type(fuse_try_push) is not bool:
            raise ValueError("fuse_try_push must be a bool")
        if type(inline_numeric) is not bool:
            raise ValueError("inline_numeric must be a bool")
        self.fuse_try_push = fuse_try_push
        self._call_count_sums = None
        self._accumulator_operations = None
        # Internal switch (no CLI flag): False keeps every numeric operation as
        # a call to its out-of-line helper so tests can compare both lowerings.
        self.inline_numeric = inline_numeric
        if type(elide_frames) is not bool:
            raise ValueError("elide_frames must be a bool")
        # Internal switch (no CLI flag): False gives every function a frame so
        # tests can compare both lowerings.
        self.elide_frames = elide_frames
        if type(inline_calls) is not bool:
            raise ValueError("inline_calls must be a bool")
        # Internal switch (no CLI flag): False keeps every call to a language
        # function, and every function, so tests can compare both lowerings.
        self.inline_calls = inline_calls
        self.inlined = set()
        self.removed = set()
        self.frameless = set()
        # Export map of core/format_float when the build compiled it in for
        # float output; None leaves float printing to the host.
        self.float_formatter = getattr(checker, "implicit_symbols", {}).get(FLOAT_FORMATTER_MODULE)
        self.float_writers = {}
        self.can_recompile = False
        if borrowed_dispatch is not None:
            if hasattr(checker, "exports"):
                raise ValueError("borrowed dispatch needs a checker")
            self.ir = lower(checker, borrowed_dispatch=borrowed_dispatch)
        elif hasattr(checker, "exports"):
            self.ir = checker
        else:
            # Owned lowering consumes the checker's function ASTs.
            self.ir = _lower_owned_fresh(checker) if _owned_lowering else lower(checker)
        if hasattr(checker, "exports"):
            from crank_lang.ir.pass_verify import structural
            structural(self.ir, "Direct Wasm reused IR")
        from crank_lang.ir import pass_verify
        self.audit_ir = pass_verify.enabled()
        if self.audit_ir:
            pass_verify.concrete_calls(self.ir, "Direct Wasm input")
            pass_verify.task_handles(self.ir, "Direct Wasm input")
            from crank_lang.ir.ownership_verify import verify_moves
            verify_moves(self.ir, "Direct Wasm input ownership replay")
        self.profile = profile
        self.wasm_memory_pages = wasm_memory_pages
        self.memory_limit = memory_limit
        self.reachability = None
        check_base_modules(self.ir)
        if profile == "freestanding":
            self.ir, self.reachability = prepare_freestanding(self.ir)
        self.program = drop_unused_parsers(self.ir)
        if self.audit_ir:
            pass_verify.pruned_functions(self.ir, self.program, "parser pruning", target="direct-wasm")
        self.graph = HostUses(self.program)
        self._start(whole)

    def _start(self, whole):
        """Begin an empty module of self.program; whole keeps the functions that no entry reaches."""
        keep = (self.float_formatter or {}).values()
        if whole:
            self.ir, self.arena_enabled = self.program, uses_arena(self.program)
        else:
            reached = reached_program(self.program, keep, self.graph)
            if self.audit_ir:
                from crank_lang.ir.pass_verify import pruned_functions
                pruned_functions(self.program, reached, "Wasm reachability pruning", target="direct-wasm")
            self.ir, self.arena_enabled = direct_heap_calls(reached)
            if self.audit_ir:
                pruned_functions(reached, self.ir, "Wasm heap specialization", target="direct-wasm")
        self.checked_ir = self.ir  # in the order of the check, for the first fault
        self.ir, self.destruction = with_destruction_functions(self.ir)
        self.ir = replace(self.ir, functions={name: self.ir.functions[name] for name in function_order(self.ir)})
        self.region_enabled = uses_fixed_regions(self.ir)
        self.region_only = self.profile == "freestanding" and self.region_enabled
        self.module = Module()
        self.functions = {}
        self.helpers = {}
        self.error_data_sites = None  # wasm_error_data counts them when an error carries data
        self.numeric_forms = {}
        self.manifest = {}
        self.layouts = BackendLayouts(self.ir.records, self.destruction)
        # Storage types that check_type() accepted for this module's records.
        self._checked_types = set()
        self.io_calls = []
        self.memory = False
        self.equalities = {}
        self.destruction_calls = {}  # function -> the functions of destructions that it calls
        self.strings = {}
        self.tables = {}
        self.dyn_tables = {}
        self.pool_end = STACK_TOP
        self.needs_allocator = self.needs_enlarge = False
        self.enlarge_alignments = set()  # the heap alignments (0: none above 16) of the buffers that grow
        self.identity_global = None
        self.allocator = None
        self.trap_texts = {}
        self.trap_pool = bytearray()
        self.trap_function = self.trap_global = None
        self.line_ids = {}
        self.line_marks = {}
        self.location_marks = []
        self.location_events = {}
        self.report_paths = {}

    internal_results = internal_result_ids = frozenset()
    # Source file of the compiled-in core/format_float, once generate() knows it.
    formatter_source = None

    def formatter_function_indices(self):
        """Indices of core/format_float functions: printing a float waits on output,
        so the formatter keeps one copy of each helper rather than one per call site."""
        if self.formatter_source is None:
            return frozenset()
        return frozenset(self.functions[name] for name, fn in self.ir.functions.items()
                         if fn.token.file == self.formatter_source and name in self.functions)

    def drop_unreached_formatter_functions(self):
        """Keep formatter functions reached by print writers or ordinary code.

        The implicit import keeps every formatter entry through validation.
        Before reserving indices, discard unused paths (such as f32 for an
        f64-only program) while preserving callers like core/json_number.
        """
        functions = self.ir.functions
        entries = [name for name in self.float_formatter.values() if name in functions]
        if not entries:
            return
        source = self.formatter_source = functions[entries[0]].token.file
        owned = {name for name, fn in functions.items() if fn.token.file == source}
        # Reuse the call graph from reached_program, including function references.
        roots = [*self.float_writer_callees(), *self.ir.exports.values(), *(fn.value for fn in self.ir.tests)]
        owned -= self.destruction.functions.keys()
        roots.extend(functions.keys() - owned)
        reached = self.graph.reachable(roots)
        for name in owned - reached:
            del functions[name]
            if name not in self.checked: self.program.functions.pop(name, None)

    def signature(self, fn):
        params, result = signature(fn)
        return (params[1:], "i32") if id(fn) in self.internal_result_ids else (params, result)

    def trap(self, node, code, message):
        """Code for a failed check; without a node the report has no position."""
        if not self.trap_reports and not (self.stack_report and code == "R011"): return OP["unreachable"]
        text = f"error[{code}]: {message}\n"
        if node is not None:
            text = f"{self.report_path(node.token.file)}:{node.token.line}:{node.token.col}: {text}"
        data = text.encode("utf-8", "replace")[:TRAP_TEXT_BYTES - 1] + b"\0"
        if data not in self.trap_texts:
            self.trap_texts[data] = len(self.trap_pool)
            self.trap_pool += data
        return (const(self.trap_texts[data], "i32") + const(len(data), "i32")
                + call(self.trap_function) + OP["unreachable"])

    def declare_trap_report(self):
        self.trap_function = self.module.declare_function(("i32", "i32"), None)
        self.trap_global = self.module.declare_global("i32", 0)

    def define_trap_report(self):
        """The texts live in a passive segment, so they take file size but no
        memory, and only the failing one is copied in."""
        code = (const(TRAP_TEXT, "i32") + local_get(0) + local_get(1) + memory_init(self.module.passive_segment())
                + const(TRAP_TEXT, "i32") + global_set(self.trap_global))
        if self.wasi:
            code += (const(0, "i32") + const(TRAP_TEXT, "i32") + memory_op("i32.store")
                     + const(0, "i32") + local_get(1) + const(1, "i32") + OP["i32.sub"] + memory_op("i32.store", offset=4)
                     + const(2, "i32") + const(0, "i32") + const(1, "i32") + const(8, "i32")
                     + call(self.wasi_imports["fd_write"]) + OP["drop"])
        self.module.define_function(self.trap_function, (), code + OP["unreachable"])
        self.module.set_passive_data(bytes(self.trap_pool))
        report = self.module.declare_function((), "i32", export="trap_report")
        self.module.define_function(report, (), global_get(self.trap_global)
                                    + const(0, "i32") + global_set(self.trap_global))

    def emit_identity_token(self, node):
        identity = self.identity_global
        assert identity is not None
        return (global_get(identity) + const(-1, "i64") + OP["i64.eq"]
                + OP["if"] + BLOCK_VOID + self.trap(node, "R009", "Identity token space exhausted") + OP["end"]
                + global_get(identity) + const(1, "i64") + OP["i64.add"]
                + global_set(identity) + global_get(identity))

    def intern_string(self, text, node):
        try:
            data = text.encode("utf-8")
        except UnicodeEncodeError:
            self.fail(node, "string literal is not valid UTF-8")
        if data not in self.strings:
            if self.pool_end + len(data) > 1 << 32:
                self.fail(node, "static string pool exceeds wasm32 address space")
            self.strings[data] = self.pool_end
            self.pool_end += len(data)
        return self.strings[data], len(data)

    def intern_table(self, table, node):
        """Place a static table in the data pool, aligned like its type."""
        if table.symbol not in self.tables and table.key is not None:
            layout = self.layouts.layout(table.ty, "wasm32")
            data = bytearray(layout.size)
            self.static_value(data, 0, table.values, table.ty, node)
            start = -(-self.pool_end // layout.alignment) * layout.alignment
            if start + len(data) > 1 << 32:
                self.fail(node, "static data exceeds wasm32 address space")
            self.tables[table.symbol] = (start, bytes(data))
            self.pool_end = start + len(data)
        if table.symbol not in self.tables:
            layout = self.layouts.layout(table.ty, "wasm32")
            stride = self.layouts.layout(table.ty.elem, "wasm32").size
            if layout.size != stride * len(table.values):
                self.fail(node, f"unexpected layout for static table {table.ty}")
            elem = table.ty.elem
            signed = elem.name.startswith("i")
            data = b"".join(int(v).to_bytes(stride, "little", signed=signed) for v in table.values)
            start = -(-self.pool_end // layout.alignment) * layout.alignment
            if start + len(data) > 1 << 32:
                self.fail(node, "static data exceeds wasm32 address space")
            self.tables[table.symbol] = (start, data)
            self.pool_end = start + len(data)
        return self.tables[table.symbol][0]

    def static_value(self, data, at, value, ty, node):
        """Write a folded constant (constant_values.py) into data at offset at."""
        layout = self.layouts.layout(ty, "wasm32")
        def put(offset, number, size): data[offset:offset + size] = (number % (1 << 8 * size)).to_bytes(size, "little")
        if ty.name == "array":
            stride = self.layouts.layout(ty.elem, "wasm32").size
            for i, item in enumerate(value): self.static_value(data, at + i * stride, item, ty.elem, node)
        elif ty.name in {"str", "slice"}:
            pointer, length = self.intern_string(value, node)
            put(at + layout.offset("data"), pointer, 4)
            put(at + layout.offset("len"), length, 8)
        elif ty.name not in self.ir.records: put(at, int(value), layout.size)
        elif self.ir.records[ty.name].kind == "type":
            for field, item in zip(self.ir.records[ty.name].children, value):
                self.static_value(data, at + layout.offset("f_" + field.value), item, field.attrs["type"], node)
        elif niche_tag(self.ir.records[ty.name]): put(at, -1, 4)  # an Id is never a constant
        else:
            tag, payload = value
            put(at + layout.offset("tag"), tag, 4)
            if payload is not None:
                self.static_value(data, at + layout.offset("payload", f"v_{tag}"), payload,
                                  self.ir.records[ty.name].children[tag - 1].attrs["type"], node)

    def fail(self, node, message):
        raise Fault("W001", "Direct Wasm: " + message, node.token)

    def type(self, ty, node, allow_void=False):
        if ty == VOID and allow_void:
            return None
        if ty.name in SCALARS:
            return SCALARS[ty.name]
        self.check_type(ty, node)
        return "i32"

    _checked_types = None  # set by _start(); None checks every request in full

    def check_type(self, ty, node, active=None):
        if ty == VOID or ty.name in SCALARS:
            return
        checked = self._checked_types
        if checked is not None and ty in checked:
            # Accepted before against the same records: it failed nowhere, and
            # it already raised needs_allocator and memory, which only rise.
            return
        active = set() if active is None else active
        if ty in active:
            self.fail(node, f"recursive storage type {ty}")
        active.add(ty)
        if ty.name in {"buffer", "ByteBuilder", "Arena", "Allocator", "SystemAllocator"}:
            self.needs_allocator = True
        if ty.name in {"array", "slice", "error", "buffer", "ref"}:
            self.check_type(ty.elem, node, active)
        elif ty.name in {"str", "ByteBuilder", "Arena", "Allocator", "SystemAllocator"}:
            pass
        elif ty.name in self.ir.records:
            record = self.ir.records[ty.name]
            for field in record.children:
                self.check_type(field.attrs["type"], node, active)
        else:
            self.fail(node, f"unsupported type {ty}")
        active.remove(ty)
        try:
            layout = self.layouts.layout(ty, "wasm32")
        except (ValueError, KeyError) as error:
            self.fail(node, str(error))
        if layout.size >= 1 << 32:
            self.fail(node, f"storage layout exceeds wasm32 address space: {ty}")
        self.memory = True
        if checked is not None:
            checked.add(ty)

    aligned_records = None  # whether a record has an align(N) field, found at the first heap_alignment
    def heap_alignment(self, buffer_ty):
        """The alignment above 16 that the heap block of a buffer type needs, or 0."""
        if self.aligned_records is None:
            from crank_lang.frontend.field_alignment import records_align_fields
            self.aligned_records = records_align_fields(self.ir.records)
        if not self.aligned_records or buffer_ty is None or buffer_ty.name != "buffer": return 0
        from crank_lang.frontend.field_alignment import heap_alignment
        return heap_alignment(buffer_ty.elem, self.ir.records)

    def allocator_owner_guard(self):
        return b""

    def install_allocator(self):
        """Install the shared allocator after static data has fixed its heap base."""
        from crank_lang.backends.direct_wasm.wasm_allocator import install_allocator, install_enlarge, install_region_allocator
        arena_table = self.arena_table if self.arena_enabled else None
        self.allocator = (install_region_allocator(self.module, arena_table) if self.region_only
                          else install_allocator(self.module, self.free_lists, arena_table=arena_table,
                                                 memory_limit=self.memory_limit,
                                                 owner_guard=self.allocator_owner_guard()))
        if self.needs_enlarge:
            buffer = self.layouts.layout(Ty("buffer", Ty("u8")), "wasm32")
            self.allocator.aligned_enlarge = {}
            for alignment in sorted(self.enlarge_alignments):
                install_enlarge(self.module, self.allocator, *map(buffer.offset, ("data", "len", "capacity")), alignment=alignment)

    def validate(self):
        statements = {"bind", "destructure", "assign", "return", "expr", "with", "defer", "drop", "if", "while", "for", "break", "continue", "unsafe"}
        expressions = {"literal", "name", "function_ref", "binary", "prefix", "cast", "call",
                       "array", "record", "variant", "member", "index", "slice",
                       "enum_is", "enum_take", "enum_borrow", "deref", "static_table", "simd"}
        allocation_calls = having("wasm_allocates")
        supported = having("wasm_direct")
        def expression(n):
            if n.kind not in expressions:
                self.fail(n, f"unsupported expression {n.kind}")
            if n.kind == "prefix" and n.value == "mut":
                expression(n.children[0])
                return
            if n.kind == "cast" and "raw_source" in n.attrs:
                # ptr.of gives its place a frame slot in linear memory; safe
                # code never reaches here, so its lowering stays unchanged.
                self.memory = True
            self.type(n.attrs["resolved"], n, allow_void=True)
            if n.kind == "literal" and n.attrs["resolved"].name == "str":
                self.intern_string(n.value, n)
            if n.kind == "static_table":
                self.intern_table(n.attrs["static_table"], n)
            if n.kind == "prefix" and n.value not in {"-", "!", "mut", "try", "move", "ref"}:
                self.fail(n, f"unsupported prefix {n.value}")
            if n.kind == "call" and n.attrs.get("indirect"):
                for child in n.children: expression(child)
                return
            if n.kind == "call":
                name, args = self.ir.call_parts(n)
                if name == "closure_env_read" and "dyn_table" in n.attrs:
                    # Reserve immutable slots before finalizing memory bounds.
                    key = n.attrs["dyn_table"]
                    fields = args[0].attrs["fields"]
                    layout = self.ir.records[args[0].attrs["resolved"].name]
                    entries = tuple(fields[field.value].value for field in layout.children)
                    # All wasm32 function references are i32 table indices.
                    start = (self.pool_end + 3) & ~3
                    self.pool_end = start + 4 * len(entries)
                    if self.pool_end > 1 << 32:
                        self.fail(n, "trait table exceeds wasm32 address space")
                    self.dyn_tables[key] = (start, entries)
                if name == "identity_token" and self.identity_global is None:
                    self.identity_global = self.module.declare_global("i64", 0)
                if name in IO_INTRINSICS:
                    self.memory = True
                    self.io_calls.append((name, n, args))
                elif name not in self.ir.functions and name not in supported:
                    self.fail(n, f"unsupported intrinsic {name}")
                if name in allocation_calls:
                    self.needs_allocator = True
                    self.memory = True
                if name in {"buffer.push", "buffer.append", "buffer.extend"}:
                    self.needs_enlarge = True
                    target = args[0].children[0] if args[0].kind == "prefix" else args[0]
                    self.enlarge_alignments.add(self.heap_alignment(target.attrs.get("resolved")))
                if name == "slab_push":
                    self.intern_string("slab full", n)
                elif name == "buffer.pop":
                    self.intern_string("buffer empty", n)
                elif name in INT_CHECKED_INTRINSICS:
                    self.intern_string("integer overflow", n)
                runtime_args = ([args[0], args[2]] if name in {"arena_reserve", "allocator_reserve", "allocator_buffer", "allocator_slab_reserve", "load_little_endian"} else
                                [args[0], *args[2:]] if name == "store_little_endian" else
                                args[1:] if name in BUFFER_TYPE_OPERANDS or name in {"int.truncate", "int.convert"} else
                                args[:1] if name == "closure_env_read" else args)
                for arg in runtime_args: expression(arg)
            else:
                for child in n.children: expression(child)
            for child in n.attrs.get("fields", {}).values(): expression(child)
        def block(body):
            for n in body:
                if n.kind not in statements:
                    self.fail(n, f"unsupported statement {n.kind}")
                if n.kind == "bind": self.type(n.attrs["resolved"], n)
                if n.kind == "destructure":
                    self.type(n.attrs["resolved"], n)
                    for b in n.attrs["bindings"]: self.type(b.attrs["resolved"], n)
                if n.kind == "defer": self.memory = True
                for child in n.children: expression(child)
                for key in ("body", "else"):
                    block(n.attrs.get(key, ()))
        for name, fn in self.ir.functions.items():
            if self.left_out is not None and name not in self.left_out: continue
            if fn.attrs.get("using"):
                self.check_type(Ty(fn.attrs["using"]), fn)
            self.type(fn.attrs["return"], fn, allow_void=True)
            for p in fn.attrs["params"]:
                if p.attrs["mutable"] or p.attrs.get("readonly"):
                    self.memory = True
                self.type(p.attrs["type"], p)
            block(fn.children)
        if "main" in self.ir.functions:
            fn = self.ir.functions["main"]
            if fn.attrs["params"] or fn.attrs.get("using") or not entry_result(fn.attrs["return"]):
                self.fail(fn, "main must take no parameters or capability and return void, i32, E!void or E!i32")
            if fn.attrs["return"].name == "error" and self.profile == "hosted":
                self.intern_string("\n", fn)
                # A fallible main is the only reader of its enum's messages.
                for message in error_messages(self.ir.records, fn.attrs["return"]):
                    self.intern_string(message, fn)
        if self.ir.exports and self.profile != "freestanding":
            from crank_lang.backends.direct_wasm.wasm_c_exports import needs_memory
            self.needs_allocator |= needs_memory(self)  # for crank_alloc
        if self.ir.exports:
            from crank_lang.backends.direct_wasm.wasm_c_exports import message_addresses
            list(message_addresses(self))
        if self.needs_allocator:
            self.intern_string("allocation failed", next(iter(self.ir.functions.values())))
        if self.arena_enabled:
            self.intern_string("invalid arena size", next(iter(self.ir.functions.values())))

    def numeric_form(self, category, *args, node):
        """The checked numeric operation for (category, *args), memoized.

        numeric_forms also records every request, inline or called."""
        key = (category, *args)
        if key not in self.numeric_forms:
            try:
                self.numeric_forms[key] = getattr(wasm_numeric, category)(*args)
            except ValueError as error:
                self.fail(node, str(error))
        return self.numeric_forms[key]

    def helper(self, category, *args, node):
        key = (category, *args)
        if key not in self.helpers:
            helper = self.numeric_form(category, *args, node=node)
            index = self.module.declare_function(helper.params, helper.result)
            self.module.define_function(index, helper.locals, helper.code)
            self.helpers[key] = index
        return self.helpers[key]

    left_out = None  # the only functions to check and emit, in the copy that does it
    checked = ()  # what that copy used

    def check_left_out(self):
        """Emit the functions that the module leaves out into another one, for their diagnostics."""
        checker = copy.copy(self)
        checker.left_out = self.program.functions.keys() - self.ir.functions.keys()
        checker.program = replace(self.program, functions=dict(self.program.functions))
        checker.frameless, checker.float_writers = set(), {}
        checker.wasi = False  # the module does not import what they would: no E215 for them
        checker._start(whole=True)
        checker.generate()
        self.checked = checker.ir.functions.keys()

    def _rewrite_targets(self, emitted, unreferenced):
        """Keep definition order and indices until the final removal pass."""
        if self.audit_ir or self.line_table or self.dwarf_slots is not None:
            # Audits inspect intermediate rewrites. Source marks also carry
            # location events consumed while each body is finalized.
            yield from emitted.items()
            return
        for index, function in emitted.items():
            if index in unreferenced:
                # The inliner proved this body unreachable. Define it as-is
                # so removal still checks every surviving reference.
                self.module.define_function(index, function.locals, function.code)
            else:
                yield index, function

    def generate(self):
        if self.checked_ir is not self.program: self.check_left_out()
        try: self.validate()
        except Fault:
            self.ir = self.checked_ir
            self.validate()
            raise
        if self.wasi:
            from crank_lang.backends.shared.wasi_target import install_wasi_imports
            if "main" not in self.ir.functions:
                raise ValueError("E216 --wasi requires a main function")
            install_wasi_imports(self)
        if self.arena_enabled:
            self.arena_table = align(self.pool_end)
            self.pool_end = self.arena_table + 256
        main = self.ir.functions.get("main")
        hosted = self.profile == "hosted"
        if not hosted and (self.io_calls or (self.needs_allocator and not self.region_only)):
            raise ValueError("Freestanding profile selected a hosted runtime dependency")
        needs_host = hosted and (bool(self.io_calls) or (main is not None and main.attrs["return"].name == "error"))
        if needs_host:
            from crank_lang.backends.direct_wasm.direct_wasm_io import install_io_imports, install_io_helpers
            # Intern formatting data and declare imports before fixing the heap base
            # and reserving indices for allocator, I/O and language functions.
            install_io_imports(self)
        if self.float_formatter is not None:
            self.drop_unreached_formatter_functions()
        if self.memory and self.needs_allocator and not self.region_only:
            from crank_lang.backends.direct_wasm.wasm_allocator import FREE_LIST_BYTES
            self.free_lists = align(self.pool_end)
            self.pool_end = self.free_lists + FREE_LIST_BYTES
        if self.memory_limit is not None:
            # Static data ends at pool_end, above the stack below STACK_TOP.
            self.wasm_memory_pages = memory_limit_pages(self.memory_limit, static_pages(align(self.pool_end)))
        self.install_worker_storage()
        # WASI preview 1 hosts read and write through the exported "memory".
        if self.worker_stacks is None and (
                self.memory or self.wasm_memory_pages is not None or self.wasi or self.trap_reports):
            pages = max(MEMORY_PAGES, (self.pool_end + WASM_PAGE_BYTES - 1) // WASM_PAGE_BYTES)
            maximum = None if self.needs_allocator and not self.region_only else pages
            if self.ir.exports and not self.region_only:
                from crank_lang.backends.direct_wasm.wasm_c_exports import needs_memory
                if needs_memory(self): maximum = None  # a freestanding module has no crank_alloc: its host grows the memory
            if self.wasm_memory_pages is not None:
                if self.wasm_memory_pages < pages:
                    raise ValueError(f"Wasm memory budget of {self.wasm_memory_pages} pages cannot fit static data "
                                     f"and the reserved stack (needs {pages} pages)")
                pages = maximum = self.wasm_memory_pages
            self.module.declare_memory(pages, max_pages=maximum, export="memory")
        self.stack_report = self.stack_report and self.memory
        if self.trap_reports or self.stack_report:
            self.declare_trap_report()
        if self.memory:
            self.stack_global = (self.module.declare_global("i32", STACK_TOP) if self.worker_stacks is None
                                 else self.worker_stacks.pointer)
            from crank_lang.backends.direct_wasm.wasm_abi import internal_result
            reserved = set(self.ir.exports.values()) | {fn.value for fn in self.ir.tests} | {"main"}
            # Workers publish the complete error union in the caller's frame.
            # An instance-local payload global cannot cross that boundary.
            reserved.update(self.worker_targets)
            # Table targets retain the ordinary caller-provided result address.
            # A local flag/global payload convention would change their signature.
            self.internal_results = frozenset(name for name, fn in self.ir.functions.items()
                                              if name not in reserved and internal_result(fn.attrs["return"])
                                              and not fn.attrs.get("indirect_target"))
            self.internal_result_ids = frozenset(id(self.ir.functions[name]) for name in self.internal_results)
            if self.internal_results:
                self.result_globals = {ty: self.module.declare_global(ty, 0) for ty in ("i32", "i64")}
            for data, offset in self.strings.items():
                if data and self.worker_stacks is None:
                    self.module.add_data(offset, data)
            for offset, data in self.tables.values():
                if data:
                    self.module.add_data(offset, data)
            if self.needs_allocator:
                self.install_allocator()
        if needs_host:
            install_io_helpers(self)
        # Reserve language indices before emitting bodies, including recursive calls.
        for name, fn in self.ir.functions.items():
            params, result = self.signature(fn)
            self.functions[name] = self.module.declare_function(params, result)
        # Adapter indices exist now. Taking their addresses also keeps the
        # bodies alive through inlining and dead-function elimination.
        for start, entries in self.dyn_tables.values():
            slots = (self.module.table_slot(self.functions[entry]) for entry in entries)
            self.module.add_data(start, b"".join(slot.to_bytes(4, "little") for slot in slots))
        if self.float_writers:
            from crank_lang.backends.direct_wasm.direct_wasm_io import define_float_writers
            define_float_writers(self)
        if self.memory and self.elide_frames:
            from crank_lang.backends.direct_wasm.direct_wasm_memory import call_cycle_functions
            cyclic = call_cycle_functions(self.ir, self.graph)
        if self.audit_ir:
            from crank_lang.backends.direct_wasm import body_verify, output_verify
            expected_layout = {}
        emitted, debug_frames, word_sums = {}, {}, set()
        for name, fn in self.ir.functions.items():
            if self.left_out is not None and name not in self.left_out: continue
            if self.memory:
                from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
                emitter = (self.worker_emitter or MemoryEmitter)(self, fn)
                # A function that requests no frame slot holds no address into
                # its frame and passes none to a callee, so the frame is dead.
                # One on a call cycle keeps its frame: the overflow guard is
                # what turns unbounded recursion into a checked trap.
                emitter.elide_frame = self.elide_frames and name not in cyclic
                code = emitter.generate()
                if emitter.word_sum:
                    # Keep one copy of the word loop and its short-slice fallback.
                    word_sums.add(self.functions[name])
                if self.audit_ir:
                    output_verify.frame(emitter, code)
                if emitter.debug_frame:
                    debug_frames[name] = emitter.frame
                if emitter.frameless:
                    self.frameless.add(name)
            else:
                emitter = FunctionEmitter(self, fn)
                code = emitter.block(fn.children)
            # Checker proves returns syntactically; unreachable keeps Wasm stack
            # typing valid for branch-only returns without inventing a value.
            if not self.memory and fn.attrs["return"] != VOID: code += OP["unreachable"]
            emitted[self.functions[name]] = wasm_inline.Function(*self.signature(fn), emitter.locals, code)
        if self.left_out is not None: return None
        unreferenced = set()
        names = {index: name for name, index in self.functions.items()}
        if self.audit_ir:
            for index, function in emitted.items():
                name = names[index]
                body_verify.wasm_body("Wasm function lowering", name, self.ir.functions[name], function.code,
                                      len(function.params) + len(function.locals), self.module)
        plain = not (self.trap_reports or self.line_table or self.dwarf_slots is not None)
        shift_bounds = {}
        if self.inline_calls:
            # Wrappers and the run entry call these; nothing else outside
            # language code does.
            keep = {self.functions[name] for name in self.ir.exports.values()}
            keep.update(self.functions[fn.value] for fn in self.ir.tests)
            keep.update(self.module.table_functions())
            if "main" in self.functions:
                keep.add(self.functions["main"])
            # Float writers are defined outside language code and call these.
            keep.update(self.functions[name] for name in self.float_writer_callees())
            self.inline_names = names
            equality = self.helpers.get(("bytes_equal",)) if plain and self.worker_stacks is None else None
            inlined, unreferenced = wasm_inline.inline_calls(
                emitted, keep, compact=self.formatter_function_indices() | word_sums,
                debug=self if self.line_table else None,
                shift_bounds=shift_bounds if plain else None, byte_equality=equality)
            self.inlined = {names[index] for index in inlined}
            self.removed = {names[index] for index in unreferenced if index != equality}
        if self.audit_ir and self.inline_calls:
            for index, function in emitted.items():
                if index not in unreferenced:
                    name = names[index]
                    body_verify.wasm_body("Wasm call inlining", name, self.ir.functions[name], function.code,
                                          len(function.params) + len(function.locals), self.module, dead=unreferenced)
        repeated = repeated_functions({index: function for index, function in emitted.items()
                                       if index not in unreferenced}, self.module.table_functions()) if plain else ()
        for index, function in self._rewrite_targets(emitted, unreferenced):
            retained = self.debug_frame_slots(function.code, names[index], debug_frames) if debug_frames else ()
            local_count = len(function.params) + len(function.locals)
            verify = None
            if self.audit_ir:
                name = names[index]
                def verify(stage, body, added, *, masked_before=None):
                    if masked_before is not None:
                        body_verify.wasm_mask_rewrite(name, self.ir.functions[name], masked_before, body)
                    body_verify.wasm_body(f"Wasm {stage}", name, self.ir.functions[name], body,
                                          local_count + added, self.module)
            if function.decoded is not None:
                _remember(function.code, function.decoded)
            code, cells = _rewritten(function.code, local_count, self.module.function_arity, retained, verify=verify,
                                     repeated=index in repeated if plain else None)
            # Debuggers can read source locals even when guest code never does.
            # Keep line-table builds compatible with the standalone DWARF probe.
            locals_ = tuple(function.locals) + cells
            if plain:
                code, held = reuse_cells(code, len(function.params) + len(locals_), self.module.function_arity)
                locals_ += held
                if index in shift_bounds:
                    code = drop_decided_checks(code, self.module.function_arity, shift_bound=shift_bounds[index])
                else:
                    code = drop_decided_checks(code, self.module.function_arity)
                # A dropped check leaves its operands in locals read once.
                code, locals_ = narrow_extended_locals(forward_temporaries(code), len(function.params), locals_)
                code = float_offsets(join_temporaries(code))
                # A copy that goes can bring a field's offset next to the access it belongs to.
                code, locals_ = tidy(fold_offsets(remove_local_copies(code)), len(function.params),
                                     int(function.result is not None), locals_, self.module.function_arity)
            lines = ()
            if self.line_ids or self.location_marks:
                code, lines = self.source_lines(code, names.get(index))
            if self.audit_ir:
                name = names[index]
                body_verify.wasm_body("Wasm instruction rewriting", name, self.ir.functions[name], code,
                                      len(function.params) + len(locals_), self.module, lines=lines)
                expected_layout[name] = locals_, output_verify.sites(code, lines)
            if self.line_ids or self.location_marks:
                self.module.define_function(index, locals_, code, lines=lines)
            else:
                self.module.define_function(index, locals_, code)
        if self.ir.exports and self.worker_stacks is None:
            from crank_lang.backends.direct_wasm.wasm_c_exports import define_c_exports
            define_c_exports(self)
        for i, fn in enumerate(self.ir.tests):
            self.export(f"__test_{i}", "uni_" + fn.value, self.functions[fn.value], fn,
                        test_name=fn.attrs["test_name"])
        if self.ir.tests and self.allocator is not None:
            # crank test reads these around a test that returns. Without an allocator nothing can leak.
            from crank_lang.backends.shared.wasm_binary import global_get
            for reader, counter in (("crank_live_allocations", self.allocator.live),
                                    ("crank_live_bytes", self.allocator.live_bytes)):
                if counter is not None:
                    self.module.define_function(self.module.declare_function((), "i64", export=reader), (), global_get(counter))
        # A shared module must supply a guarded, caller-only entry. Never
        # reset a worker instance to the top of page zero.
        if self.worker_stacks is None and "main" in self.ir.functions:
            main = self.ir.functions["main"]
            index = self.module.declare_function((), "i32", export="uni_run")
            if main.attrs["return"].name == "error":
                from crank_lang.backends.direct_wasm.direct_wasm_memory import error_main_wrapper
                locals_, code = error_main_wrapper(self, main, report_errors=hosted)
            else:
                locals_ = ()
                code = call(self.functions["main"])
                if self.memory:
                    from crank_lang.backends.shared.wasm_binary import global_set
                    code = const(STACK_TOP, "i32") + global_set(self.stack_global) + code
                if main.attrs["return"] == VOID: code += const(0, "i32")
            self.module.define_function(index, locals_, code)
            self.manifest["__run"] = {"symbol": "uni_run", "params": [], "return": "i32"}
            if self.wasi:
                from crank_lang.backends.shared.wasi_target import define_wasi_start
                define_wasi_start(self, index)
        if self.trap_reports or self.stack_report:
            self.define_trap_report()
        dropped = unreferenced | self.uncalled_destruction() | wasm_error_data.unused(self, (f.code for index, f in emitted.items() if index not in unreferenced))
        if dropped: self.drop_functions(dropped)
        # Every internal result returns an i32 status, nonzero on failure.
        self.module.failure_status_functions = frozenset(
            self.functions[name] for name in self.internal_results if name in self.functions)
        if self.trap_reports:
            self.set_debug_data()
        if self.audit_ir:
            body_verify.wasm_module("Wasm module assembly", self)
            output_verify.declarations(self, expected_layout)
        data = self.module.encode()
        if self.audit_ir:
            output_verify.encoded(self, data)
        return data, self.manifest

    def report_path(self, file):
        """report_path() of a source file, once per file."""
        path = self.report_paths.get(file)
        if path is None:
            path = self.report_paths[file] = report_path(file or "<source>")
        return path

    def line_mark(self, n):
        """Debug modules with a line table: an instruction pair in front of a statement that does
        nothing and names its line. It goes through inlining and the rewrites
        with the code, which look past it, and source_lines() takes it out."""
        token = getattr(n, "token", None)
        if not self.line_table or token is None or not token.line: return b""
        mark = self.line_marks.get((token.file, token.line))
        if mark is None:
            key = (self.report_path(token.file), token.line)
            mark = const(LINE_MARK | self.line_ids.setdefault(key, len(self.line_ids)), "i64") + OP["drop"]
            self.line_marks[(token.file, token.line)] = mark
        return mark

    def _location_mark(self, owner, event, payload=None):
        mark = const(LINE_MARK | LOCATION_MARK_BIT | len(self.location_marks), "i64") + OP["drop"]
        self.location_marks.append((owner, event, payload))
        return mark

    def location_mark(self, fn, event, slot=None):
        """Track an emitted storage transition through inlining and rewrites."""
        return self._location_mark(fn.value, event, slot) if self.line_table else b""

    def debug_call(self, node, index):
        token = node.token
        if not self.line_table or token is None or not token.line:
            return call(index)
        key = self.report_path(token.file), token.line
        site = self.line_ids.setdefault(key, len(self.line_ids)), token.col
        return self._location_mark(None, "call_site", site) + call(index)

    def marker(self, raw):
        mark = _line_mark_id(raw)
        if mark & LOCATION_MARK_BIT:
            _, event, payload = self.location_marks[mark ^ LOCATION_MARK_BIT]
            return None, {"inline_start": 1, "inline_end": -1}.get(event, 0), payload if event == "call_site" else None
        return (mark, 0), 0, None

    def expand(self, callee, index, mapping, forwarded, line, expansion):
        from crank_lang.backends.direct_wasm.wasm_code import LOCAL_GET, _signed_leb
        name = self.inline_names[index]
        # An integer is a local index. A one-element tuple is a signed constant.
        carriers = list(mapping)
        for slot, (op, immediate, raw) in forwarded.items():
            carriers[slot] = immediate if op == LOCAL_GET else (_signed_leb(raw),)
        start = self._location_mark(name, "inline_start", (line, tuple(carriers), tuple(mapping)))
        stop = self._location_mark(name, "inline_end")
        marked = expansion(callee, mapping, forwarded, (start, stop))
        code, marks = _split_line_marks(marked)
        out, prev = [], 0
        start_id = _line_mark_id(start)
        for offset, mark in marks:
            if mark & LOCATION_MARK_BIT and mark != start_id:
                owner, event, payload = self.location_marks[mark ^ LOCATION_MARK_BIT]
                if event == "inline_start":
                    site_line, values, slots = payload
                    values = tuple(carriers[value] if isinstance(value, int) else value for value in values)
                    slots = tuple(mapping[slot] for slot in slots)
                    payload = site_line, values, slots
                elif event in ("lend", "reload", "cache_ready") and isinstance(payload, int):
                    payload = carriers[payload]
                else:
                    owner = None
                if owner is not None:
                    mark = LOCATION_MARK_BIT | len(self.location_marks)
                    self.location_marks.append((owner, event, payload))
            out.extend((code[prev:offset], const(LINE_MARK | mark, "i64") + OP["drop"]))
            prev = offset
        return b"".join(out) + code[prev:]

    def without_line_marks(self, code):
        """code without its line marks."""
        if not (self.line_ids or self.location_marks): return code
        return _split_line_marks(code)[0]

    def source_lines(self, marked, name=None):
        """(code, [(offset in code, file, line)]): the code of a function
        without its line marks, and where each mark stood."""
        code, marks = _split_line_marks(marked)
        if not marks: return code, []
        texts = getattr(self, "line_texts", None)
        if texts is None or len(texts) != len(self.line_ids):
            texts = self.line_texts = list(self.line_ids)
        lines, events = [], []
        for offset, mark in marks:
            if mark & LOCATION_MARK_BIT:
                owner, event, slot = self.location_marks[mark ^ LOCATION_MARK_BIT]
                events.append((offset, owner, event, slot))
            else:
                lines.append((offset, *texts[mark]))
        if events and name is not None:
            self.location_events[name.encode()] = events
        return code, lines

    def place(self, fn):
        """Where a function is declared, as a trap report names it."""
        return f"{self.report_path(fn.token.file)}:{fn.token.line}:{fn.token.col}"

    def debug_frame_slots(self, code, name, frames):
        retained = {frames[name]} if name in frames else set()
        for _, mark in _split_line_marks(code)[1]:
            if mark & LOCATION_MARK_BIT:
                owner, event, payload = self.location_marks[mark ^ LOCATION_MARK_BIT]
                if event == "inline_start" and owner in frames:
                    retained.add(payload[2][frames[owner]])
        return retained

    def inline_sources(self):
        from crank_lang.frontend.traits import source_name

        sources = {}
        for name in sorted(getattr(self, "inlined", ())):
            fn = self.ir.functions[name]
            place = self.report_path(fn.token.file), fn.token.line
            names = self.abi_parameter_names(fn)
            types = bytes(VALTYPE[ty][0] for ty in self.signature(fn)[0])
            sources[name] = source_name(name).encode(), place, names, types
        return sources, tuple(self.line_ids)

    def abi_parameter_names(self, fn):
        params = fn.attrs["params"]
        first = len(self.signature(fn)[0]) - len(params) - bool(fn.attrs.get("using"))
        return {first + i: p.value for i, p in enumerate(params) if p.value != "_"} if first in (0, 1) else {}

    def set_debug_data(self):
        """Debug modules name their functions and parameters and say where each
        function is declared, so an engine's stack trace reads as source and
        the host can place a trap that has no check (HOST-ABI.md, "Debug data")."""
        names, local_names, places = {}, {}, {}
        for name, index in self.functions.items():
            fn = self.ir.functions.get(name)
            names[index] = name
            if fn is None: continue
            places[index] = self.place(fn)
            # An aggregate result takes the first Wasm parameter; using takes the last.
            params = fn.attrs["params"]
            first = len(self.signature(fn)[0]) - len(params) - bool(fn.attrs.get("using"))
            if first in (0, 1):
                local_names[index] = {first + i: p.value for i, p in enumerate(params)}
        self.module.set_debug_data(names, local_names, places)

    def function_value(self, name):
        """A function value is its table slot; only referenced functions get one."""
        return const(self.module.table_slot(self.functions[name]), "i32")

    def indirect_call(self, ty):
        """call_indirect for a value of fn type ty; the slot is on top of the stack."""
        params = tuple("i32" if is_aggregate(p) else SCALARS[p.name] for p in ty.args)
        if is_aggregate(ty.elem):
            return call_indirect(self.module.signature_index(("i32", *params), None))
        result = None if ty.elem == VOID else value_type(ty.elem)
        return call_indirect(self.module.signature_index(params, result))
    def float_writer_callees(self):
        if not self.float_writers:
            return ()
        return tuple(self.float_formatter[f"append_f{width}_bits"] for width in self.float_writers)

    def uncalled_destruction(self):
        """The functions of destructions (destruction_functions.py) that no function of the program calls."""
        if not self.inline_calls: return set()  # as for inlined functions: a worker pool holds indices of its own
        left = set(self.destruction.functions)
        pending = [name for name in self.destruction_calls if name not in left]
        while pending:
            called = self.destruction_calls.get(pending.pop(), set()) & left
            left -= called; pending.extend(called)
        return {self.functions[name] for name in left}

    def drop_functions(self, indices):
        """Remove functions no code reaches and renumber the index maps."""
        mapping = self.module.remove_functions(indices)
        self.functions = {name: mapping[index] for name, index in self.functions.items() if index in mapping}
        self.helpers = {key: mapping[index] for key, index in self.helpers.items() if index in mapping}
        self.equalities = {key: mapping[index] for key, index in self.equalities.items()}

    def export(self, public, symbol, index, fn, **extra):
        if self.memory:
            from crank_lang.backends.shared.wasm_binary import global_set
            params, result = signature(fn)
            wrapper = self.module.declare_function(params, result)
            code = const(STACK_TOP, "i32") + global_set(self.stack_global)
            code += b"".join(local_get(i) for i in range(len(params))) + call(index)
            self.module.define_function(wrapper, (), code)
            index = wrapper
        self.module.export_function(symbol, index)
        self.manifest[public] = {"symbol": symbol,
            "params": [str(p.attrs["type"]) for p in fn.attrs["params"]],
            "return": str(fn.attrs["return"]), **extra}

    def load(self, ty):
        """Load a scalar of the program from the address on the stack."""
        from crank_lang.backends.direct_wasm.direct_wasm_memory import load
        if ty != BOOL: return load(ty)
        if self.c_bools is None:
            from crank_lang.frontend.c_interop import reads_c_bools
            self.c_bools = reads_c_bools(self.ir)
        return load(ty) + (const(0, "i32") + OP["i32.ne"] if self.c_bools else b"")

    def equality(self, left, right, node):
        key = (left, right)
        if key not in self.equalities:
            from crank_lang.backends.direct_wasm.direct_wasm_memory import equality_helper
            index = self.module.declare_function(("i32", "i32"), "i32")
            self.equalities[key] = index
            locals_, code = equality_helper(self, left, right, node)
            self.module.define_function(index, locals_, code)
        return self.equalities[key]

    def bytes_equality(self):
        """(i32 p, i32 q, i64 n) -> i32: whether n bytes at p and q are equal.

        Compare eight bytes per iteration and use overlapping loads for the
        final bytes. Loads are byte-aligned, which Wasm permits."""
        key = ("bytes_equal",)
        if key not in self.helpers:
            from crank_lang.backends.direct_wasm.direct_wasm_memory import bytes_equality_code
            index = self.module.declare_function(("i32", "i32", "i64"), "i32")
            self.helpers[key] = index
            self.module.define_function(index, ("i32",), bytes_equality_code())
        return self.helpers[key]

    def accumulator_operations(self):
        if self._accumulator_operations is None:
            bounded = module_bounded_accumulator_operations(self.ir.functions, self.ir.call_parts)
            if self.audit_ir and bounded:
                from crank_lang.ir import accumulator_audit
                accumulator_audit.verify(self.ir, self.ir.functions.values(), bounded)
            differences = module_monotone_offsets(self.ir.functions)
            if self.audit_ir and differences:
                from crank_lang.ir import loop_verify
                loop_verify.offsets(self.ir.functions.values(), differences)
            self._accumulator_operations = bounded | differences
        return self._accumulator_operations

    def call_count_sums(self):
        if self._call_count_sums is None:
            self._call_count_sums = module_call_count_additions(self.ir.functions, self.ir.call_parts)
            if self.audit_ir and self._call_count_sums:
                from crank_lang.ir import call_count_audit
                call_count_audit.verify(self.ir.functions, self._call_count_sums)
        return self._call_count_sums


class FunctionEmitter:
    def __init__(self, backend, fn):
        self.backend, self.fn = backend, fn
        self.params = fn.attrs["params"]
        self.locals = []
        self.env = {p.value: i for i, p in enumerate(self.params)}
        self.labels = []

    def numeric_in_place(self):
        """Whether checked numeric operations expand here rather than call a shared helper.

        core/format_float calls the helpers: its code is in every module that
        prints a float, and the time to print one is the host write."""
        backend = self.backend
        return backend.inline_numeric and (backend.formatter_source is None
                                           or self.fn.token.file != backend.formatter_source)

    def local(self, ty):
        index = len(self.params) + len(self.locals)
        self.locals.append(self.backend.type(ty, self.fn))
        return index

    def numeric_local(self, role, index, valtype):
        """A local reused by every inlined numeric check of this function.

        It is written and read only inside one inlined body, after that
        operation's operands were evaluated, so nested operations can share it."""
        pool = self.__dict__.setdefault("numeric_locals", {})
        key = (role, index, valtype)
        if key not in pool:
            pool[key] = self.local(Ty(valtype))
        return pool[key]

    def checked_form(self, category, args, node):
        form = self.backend.numeric_form(category, *args, node=node)
        if (self.backend.trap_reports and category == "arithmetic" and args[0] in {"/", "%"}
                and not args[1].startswith("f") and self.numeric_in_place()
                and not (node.kind == "binary" and proven_operator(node, args[1]))):
            return wasm_numeric.explicit_division(form, *args)
        return form

    def reported(self, body, failures, node):
        """`body` with each failing check naming its code and source line."""
        if not self.backend.trap_reports: return body
        return wasm_numeric.with_reports(body, [self.backend.trap(node, *failure) for failure in failures])

    def shift_count_trap(self, node, bits):
        return self.backend.trap(node, "R007", f"Shift amount must be in 0..{bits - 1}")

    def numeric(self, category, args, node, operands=None):
        """Code leaving the checked result on the stack.

        The operands are on the stack, or in the locals `operands` when given."""
        form = self.checked_form(category, args, node)
        pushes = b"".join(local_get(i) for i in operands or ())
        if not self.numeric_in_place():
            return pushes + call(self.backend.helper(category, *args, node=node))
        if form.stack_ops is not None:
            return pushes + form.stack_ops
        # A checked body runs in place: V8's baseline tier inlines no call.
        spill = b""
        if operands is None:
            operands = [self.numeric_local("operand", i, ty) for i, ty in enumerate(form.params)]
            spill = b"".join(local_set(i) for i in reversed(operands))
        body = wasm_numeric.inline(form, operands, lambda i, ty: self.numeric_local("scratch", i, ty))
        body = self.reported(body, wasm_numeric.failures(category, *args), node)
        if spill and body.startswith(local_get(operands[0])):
            # The body reads the first operand first: keep it on the stack.
            first = local_set(operands[0])
            spill = spill[:-len(first)] + local_tee(operands[0])
            body = body[len(local_get(operands[0])):]
        return spill + body

    @staticmethod
    def rereadable(code):
        """"const" or "local" when code is exactly one constant or local.get."""
        if not code: return None
        op, size = code[0], len(code)
        if op == 0x43: return "const" if size == 5 else None
        if op == 0x44: return "const" if size == 9 else None
        if op not in (0x20, 0x41, 0x42) or size < 2 or code[-1] & 0x80: return None
        if any(not byte & 0x80 for byte in code[1:-1]): return None
        return "local" if op == 0x20 else "const"

    def numeric_operands(self, category, args, node, codes, stacked=0):
        """numeric() for operand codes not yet emitted, following the first
        'stacked' operands, which are already on the stack.

        A checked body reads its operands more than once, so numeric() spills
        them to locals. A constant is repeated instead, and so is a local read
        when only such operands follow it: nothing can write the local between
        its evaluation point and the reads."""
        form = self.checked_form(category, args, node)
        kinds = [None] * stacked + [self.rereadable(code) for code in codes]
        direct = [kind == "const" or (kind == "local" and None not in kinds[i + 1:])
                  for i, kind in enumerate(kinds)]
        if (not self.numeric_in_place() or form.stack_ops is not None
                or len(kinds) != len(form.params) or True not in direct):
            return b"".join(codes) + self.numeric(category, args, node)
        code, sets, operands = b"", [], []
        for i, ty in enumerate(form.params):
            if direct[i]:
                operands.append(codes[i - stacked])
                continue
            slot = self.numeric_local("operand", i, ty)
            if i >= stacked: code += codes[i - stacked]
            sets.append(slot)
            operands.append(slot)
        code += b"".join(local_set(slot) for slot in reversed(sets))
        if category == "arithmetic" and args[0] == "*" and form.result == "i64" and "const" in kinds:
            i = kinds.index("const")
            body = wasm_numeric.literal_product(args[1], operands[i], operands[1 - i])
        else:
            body = wasm_numeric.inline(form, operands, lambda i, ty: self.numeric_local("scratch", i, ty))
        return code + self.reported(body, wasm_numeric.failures(category, *args), node)

    EXACT_OPS = {"+": "add", "-": "sub", "*": "mul"}
    PROVEN_OPS = {"<<": "shl", ">>": "shr", "/": "div", "%": "rem"}

    def value_range(self, n):
        """Inclusive (low, high) of an integer expression, or None.

        Built from types alone: a value lies inside its type, a checked cast or
        operation that completes lies inside its result type, and an immutable
        local keeps the range of its initializer."""
        ty = n.attrs.get("resolved")
        if ty is None or ty.name not in LANGUAGE_INTEGERS: return None
        bounds = wasm_numeric.numeric_type(ty.name).bounds
        low, high = bounds.lower, bounds.upper - 1
        found = None
        if n.kind == "literal" and type(n.value) is int:
            found = (n.value, n.value)
        elif n.kind == "prefix" and n.value == "-" and n.children[0].kind == "literal" and type(n.children[0].value) is int:
            found = (-n.children[0].value, -n.children[0].value)
        elif n.kind == "name":
            slot = self.env.get(n.value)
            if type(slot) is int: found = self.__dict__.get("slot_ranges", {}).get(slot)
        elif n.kind == "cast" and "target_pointer_words" in n.attrs:
            found = (4 * n.attrs["target_pointer_words"],) * 2
        elif n.kind == "cast":
            found = self.value_range(n.children[0])
        elif n.kind == "binary" and n.value in self.EXACT_OPS:
            found = self.exact_range(n)
        elif n.kind == "binary" and n.value == "&":
            # A side that is never negative clears every bit above its own highest.
            sides = [side for side in map(self.value_range, n.children) if side is not None and side[0] >= 0]
            if sides: found = 0, min(high for _, high in sides)
        if found is None: return low, high
        return max(low, found[0]), min(high, found[1])

    def remember_range(self, binding, slot):
        if not binding.attrs.get("mutable"):
            found = self.value_range(binding.children[0])
            if found is not None:
                # A fresh local written only here keeps its initializer's range.
                self.__dict__.setdefault("slot_ranges", {})[slot] = found
        elif (binding.attrs.get("loop_index") and INTEGER_TYPES[binding.attrs["resolved"].name].signed
              and self.value_range(binding.children[0])[0] >= 0):
            # The only write is the generated unit step under i < end
            # (inclusive loops exit before stepping at equality). The
            # index stays nonnegative, but is not an immutable local.
            self.__dict__.setdefault("nonnegative_indices", set()).add(slot)

    def cast_range(self, source):
        bounds = self.value_range(source)
        if bounds is not None and bounds[0] < 0 and source.kind == "name":
            slot = self.env.get(source.value)
            if type(slot) is int and slot in self.__dict__.get("nonnegative_indices", ()):
                return 0, bounds[1]
        return bounds

    @staticmethod
    def low_word(source):
        # i32.wrap_i64 already discards the high word. Retain the other
        # operand, including any effects or traps, exactly once.
        if source.kind == "binary" and source.value == "&":
            left, right = source.children
            if right.kind == "literal" and right.value == 0xffffffff: return left
            if left.kind == "literal" and left.value == 0xffffffff: return right
        return source

    def exact_range(self, n):
        """Range of the mathematical result of an integer +, - or *, or None."""
        a, b = (self.value_range(child) for child in n.children)
        if a is None or b is None: return None
        if n.value == "+": return a[0] + b[0], a[1] + b[1]
        if n.value == "-": return a[0] - b[1], a[1] - b[0]
        products = [x * y for x in a for y in b]
        return min(products), max(products)

    def exact(self, n):
        """True when a checked +, - or * provably stays inside its result type."""
        ty = n.attrs["resolved"]
        if ty.name not in LANGUAGE_INTEGERS or INTEGER_TYPES[ty.name].bits < 32: return False
        result = self.exact_range(n)
        if result is None: return False
        bounds = wasm_numeric.numeric_type(ty.name).bounds
        return bounds.lower <= result[0] and result[1] < bounds.upper

    def checked_arithmetic(self, name, args, ty):
        """The wrapped result in a local and an i32 overflow flag, for int.checked_*."""
        signed = ty.name.startswith("i")
        carrier, bits = INTEGER_TYPES[ty.name].wasm_value, INTEGER_TYPES[ty.name].bits
        op = lambda suffix: OP[f"{carrier}.{suffix}"]
        c = lambda value: const(value, carrier)
        if name == "int.convert":
            # Every source but u64 and usize is exact as a signed i64, where both bounds of the target compare.
            source = args[1].attrs["resolved"].name
            code, (a,) = self.eager_slots([args[1]])
            wide, r = self.numeric_local("checked", 1, "i64"), self.numeric_local("checked", 0, carrier)
            widen = b"" if INTEGER_TYPES[source].wasm_value == "i64" else OP["i64.extend_i32_s" if source.startswith("i") else "i64.extend_i32_u"]
            code += local_get(a) + widen + local_set(wide)
            code += local_get(wide) + (OP["i32.wrap_i64"] if carrier == "i32" else b"") + local_set(r)
            low, high = (-(1 << bits - 1), (1 << bits - 1) - 1) if signed else (0, (1 << bits) - 1)
            if INTEGER_TYPES[source].bits == 64 and not source.startswith("i"):
                overflow = const(0, "i32") if bits == 64 and not signed else local_get(wide) + const(high, "i64") + OP["i64.gt_u"]
            elif bits == 64 and not signed: overflow = local_get(wide) + const(0, "i64") + OP["i64.lt_s"]
            elif bits == 64: overflow = const(0, "i32")
            else:
                overflow = local_get(wide) + const(low, "i64") + OP["i64.lt_s"] + local_get(wide) + const(high, "i64") + OP["i64.gt_s"] + OP["i32.or"]
            return code, r, overflow
        operation = name.removeprefix("int.checked_")
        code, (a, b) = self.eager_slots(args)
        r = self.numeric_local("checked", 0, carrier)
        if bits < 32:
            # The exact result fits 32 bits; its local is only read when it is in range.
            code += local_get(a) + local_get(b) + op(operation) + local_set(r)
            return code, r, wasm_numeric.outside(wasm_numeric.numeric_type(ty.name), r)
        if operation in {"add", "sub"}:
            code += local_get(a) + local_get(b) + op(operation) + local_set(r)
            if not signed:
                overflow = (local_get(r) + local_get(a) + op("lt_u")) if operation == "add" else (local_get(a) + local_get(b) + op("lt_u"))
            else:
                if operation == "add": overflow = local_get(a) + local_get(r) + op("xor") + local_get(b) + local_get(r) + op("xor")
                else: overflow = local_get(a) + local_get(b) + op("xor") + local_get(a) + local_get(r) + op("xor")
                overflow += op("and") + c(0) + op("lt_s")
            return code, r, overflow
        if bits == 32:
            # The exact 32-bit product fits in i64; it overflowed when it differs from its own narrowing.
            extend = OP["i64.extend_i32_s" if signed else "i64.extend_i32_u"]
            p = self.numeric_local("checked", 1, "i64")
            code += local_get(a) + extend + local_get(b) + extend + OP["i64.mul"] + local_set(p)
            code += local_get(p) + OP["i32.wrap_i64"] + local_set(r)
            return code, r, local_get(p) + local_get(r) + extend + OP["i64.ne"]
        # 64-bit: the wrapped product overflowed exactly when dividing it back by a misses b.
        code += local_get(a) + local_get(b) + OP["i64.mul"] + local_set(r)
        if not signed:
            divisor = local_get(a) + local_get(a) + OP["i64.eqz"] + OP["i64.extend_i32_u"] + OP["i64.or"]
            return code, r, local_get(r) + divisor + OP["i64.div_u"] + local_get(b) + OP["i64.ne"] + local_get(a) + OP["i64.eqz"] + OP["i32.eqz"] + OP["i32.and"]
        minimum = -(1 << 63)
        divisor = c(1) + local_get(a) + local_get(a) + c(1) + OP["i64.add"] + c(1) + OP["i64.le_u"] + OP["select"]
        general = local_get(r) + divisor + OP["i64.div_s"] + local_get(b) + OP["i64.ne"] + local_get(a) + OP["i64.eqz"] + OP["i32.eqz"] + OP["i32.and"]
        return code, r, local_get(b) + c(minimum) + OP["i64.eq"] + general + local_get(a) + c(-1) + OP["i64.eq"] + OP["select"]

    def wide_arithmetic(self, name, args, ty):
        """int.add_carry and int.mul_wide into a fresh record slot.

        wasm32 has no 128-bit multiply, so a 64-bit product is four i64.mul on
        32-bit halves; a 32-bit product is exact in one i64.mul."""
        from crank_lang.backends.direct_wasm.direct_wasm_memory import add_offset
        fields = self.backend.ir.records[ty.name].children
        element = fields[0].attrs["type"]
        carrier = INTEGER_TYPES[element.name].wasm_value
        op = lambda suffix: OP[f"{carrier}.{suffix}"]
        code, slots = self.eager_slots(args)
        a, b = slots[0], slots[1]
        first, second = self.numeric_local("wide", 0, carrier), self.numeric_local("wide", 1, carrier)
        if name == "int.add_carry":
            carry_in = local_get(slots[2]) + (OP["i64.extend_i32_u"] if carrier == "i64" else b"")
            code += local_get(a) + local_get(b) + op("add") + local_tee(first) + carry_in + op("add") + local_set(second)
            # carry = (a + b) <u a  |  (a + b + c) <u (a + b)
            flag = local_get(first) + local_get(a) + op("lt_u") + local_get(second) + local_get(first) + op("lt_u") + OP["i32.or"]
            values = [local_get(second), flag]
        elif carrier == "i32":
            product = self.numeric_local("wide", 2, "i64")
            code += local_get(a) + OP["i64.extend_i32_u"] + local_get(b) + OP["i64.extend_i32_u"] + OP["i64.mul"] + local_set(product)
            values = [local_get(product) + OP["i32.wrap_i64"],
                      local_get(product) + const(32, "i64") + OP["i64.shr_u"] + OP["i32.wrap_i64"]]
        else:
            half = lambda slot, high: local_get(slot) + const(32, "i64") + OP["i64.shr_u"] if high else local_get(slot) + const(0xFFFFFFFF, "i64") + OP["i64.and"]
            low_low, middle = self.numeric_local("wide", 2, "i64"), self.numeric_local("wide", 3, "i64")
            code += half(a, False) + half(b, True) + OP["i64.mul"] + local_set(first)       # aL*bH
            code += half(a, True) + half(b, False) + OP["i64.mul"] + local_set(second)      # aH*bL
            code += half(a, False) + half(b, False) + OP["i64.mul"] + local_set(low_low)
            # Each term is below 2**32, so the middle column cannot overflow 64 bits.
            code += (local_get(low_low) + const(32, "i64") + OP["i64.shr_u"] + half(first, False) + OP["i64.add"]
                     + half(second, False) + OP["i64.add"] + local_set(middle))
            values = [half(low_low, False) + local_get(middle) + const(32, "i64") + OP["i64.shl"] + OP["i64.or"],
                      half(a, True) + half(b, True) + OP["i64.mul"] + half(first, True) + OP["i64.add"]
                      + half(second, True) + OP["i64.add"] + local_get(middle) + const(32, "i64") + OP["i64.shr_u"] + OP["i64.add"]]
        destination = self.slot(ty)
        layout = self.layout(ty)
        if sum(self.layout(field.attrs["type"]).size for field in fields) != layout.size:
            code += self.zero(destination, ty)
        for field, value in zip(fields, values):
            code += self.write(add_offset(destination, layout.offset("f_" + field.value)), value, field.attrs["type"])
        return code + destination

    @staticmethod
    def narrowed(ty):
        """Code that keeps the low bits of the i32 on the stack as a value of a type below 32 bits."""
        row = INTEGER_TYPES[ty.name]
        if row.bits >= 32: return b""
        return OP[f"i32.extend{row.bits}_s"] if row.signed else const(row.high, "i32") + OP["i32.and"]

    def numeric_intrinsic(self, name, args, ty, node):
        """base:int and base:float operations as single Wasm instructions.

        Wasm clz/ctz already give the width for zero, and a 32-bit add, sub or
        mul keeps the low 32 bits, so only rotates need code around the opcode."""
        if name == "float.sqrt": return self.eager(args) + OP[f"{ty.name}.sqrt"]
        if name in INT_WIDE_INTRINSICS: return self.wide_arithmetic(name, args, ty)
        carrier, bits = INTEGER_TYPES[ty.name].wasm_value, INTEGER_TYPES[ty.name].bits
        if name == "int.truncate":
            wide = INTEGER_TYPES[args[1].attrs["resolved"].name].wasm_value == "i64"
            return self.expr(args[1]) + (OP["i32.wrap_i64"] if wide and carrier == "i32" else b"") + self.narrowed(ty)
        signed = ty.name.startswith("i")
        c = lambda value: const(value, carrier)
        op = lambda suffix: OP[f"{carrier}.{suffix}"]
        low_bits = c((1 << bits) - 1) + op("and") if signed and bits < 32 else b""
        if name == "int.trailing_zeros" and bits < 32:
            return self.eager(args) + c(1 << bits) + op("or") + op("ctz")
        if name == "int.leading_zeros" and bits < 32:
            return self.eager(args) + low_bits + op("clz") + c(32 - bits) + op("sub")
        unary = {"int.count_ones": "popcnt", "int.leading_zeros": "clz", "int.trailing_zeros": "ctz"}
        if name in unary: return self.eager(args) + low_bits + OP[f"{carrier}.{unary[name]}"]
        if name == "int.byte_swap":
            # Wasm has no byte swap: swap adjacent bytes, then halves, then words.
            code, (x,) = self.eager_slots(args)
            if bits == 16:
                return (code + local_get(x) + c(8) + op("shl") + local_get(x) + low_bits + c(8) + op("shr_u")
                        + op("or") + self.narrowed(ty))
            steps = ((8, 0x00FF00FF00FF00FF), (16, 0x0000FFFF0000FFFF)) if bits == 64 else ((8, 0x00FF00FF),)
            for shift, mask in steps:
                code += local_get(x) + c(shift) + op("shr_u") + c(mask) + op("and")
                code += local_get(x) + c(mask) + op("and") + c(shift) + op("shl") + op("or") + local_set(x)
            return code + local_get(x) + c(bits // 2) + op("rotl")
        count_proven = name in INT_COUNT_INTRINSICS and (
            literal_count(args, bits) is not None or (self.backend.no_trap and masked_count(args, bits)))
        if name == "int.wrapping_shift_left" and count_proven:
            return self.eager(args) + op("shl") + self.narrowed(ty)
        if name == "int.wrapping_shift_left":
            code, (value, count) = self.eager_slots(args)
            code += local_get(count) + c(bits) + op("ge_u") + OP["if"] + BLOCK_VOID + self.shift_count_trap(node, bits) + OP["end"]
            return code + local_get(value) + local_get(count) + op("shl") + self.narrowed(ty)
        maximum = (1 << (bits - 1)) - 1 if signed else (1 << bits) - 1
        minimum = -(1 << (bits - 1)) if signed else 0
        if name in {"int.floor_div", "int.floor_rem"}:
            code, (a, b) = self.eager_slots(args)
            proven = self.backend.no_trap and proven_floor_divisor(name, args[1], ty.name)
            if proven and self.backend.audit_ir:
                from crank_lang.ir import arithmetic_audit
                arithmetic_audit.divisor(self.fn.value, args[1], floor_rem=name == "int.floor_rem")
            if self.backend.trap_reports and not proven:
                check = wasm_numeric.explicit_division(wasm_numeric.Helper((carrier, carrier), carrier, (), b""),
                                                       "/" if name == "int.floor_div" else "%", ty.name)
                code += self.reported(wasm_numeric.inline(check, (a, b), None),
                                      wasm_numeric.failures("arithmetic", "/", ty.name), node)
            if not signed:
                return code + local_get(a) + local_get(b) + op("div_u" if name == "int.floor_div" else "rem_u")
            # div_s traps on a zero divisor and MIN / -1 as / does; rem_s gives 0 for MIN % -1 as % does.
            r = self.numeric_local("floor", 0, carrier)
            adjust = local_get(r) + c(0) + op("ne") + local_get(r) + local_get(b) + op("xor") + c(0) + op("lt_s") + OP["i32.and"]
            if name == "int.floor_div":
                code += local_get(a) + local_get(b) + op("div_s")
                code += local_get(a) + local_get(b) + op("rem_s") + local_set(r) + adjust
                code += (OP["i64.extend_i32_u"] if carrier == "i64" else b"") + op("sub")
                if bits >= 32 or proven: return code
                # MIN / -1 is one above the range, which the i32 division returns without a trap.
                return (code + local_tee(r) + c(maximum + 1) + op("eq") + OP["if"] + BLOCK_VOID
                        + self.backend.trap(node, "R002", f"Integer overflow for {ty.name}") + OP["end"] + local_get(r))
            code += local_get(a) + local_get(b) + op("rem_s") + local_tee(r)
            return code + local_get(b) + c(0) + adjust + OP["select"] + op("add")
        if name.startswith("int.saturating_"):
            code, (a, b) = self.eager_slots(args)
            operation = name.removeprefix("int.saturating_")
            r = self.numeric_local("saturate", 0, carrier)
            if bits < 32 and (signed or operation != "sub"):
                # The exact result fits 32 bits; clamp it there.
                clamp = lambda limit, test: c(limit) + local_get(r) + local_get(r) + c(limit) + op(test) + OP["select"]
                code += local_get(a) + local_get(b) + op(operation) + local_set(r) + clamp(maximum, "gt_s" if signed else "gt_u")
                return code + local_set(r) + clamp(minimum, "lt_s") if signed else code
            if operation in {"add", "sub"}:
                if not signed:
                    clamp = c(maximum) if operation == "add" else c(0)
                    overflow = (local_get(r) + local_get(a) + op("lt_u")) if operation == "add" else (local_get(a) + local_get(b) + op("lt_u"))
                    return code + clamp + local_get(a) + local_get(b) + op(operation) + local_tee(r) + overflow + OP["select"]
                clamp = local_get(a) + c(bits - 1) + op("shr_s") + c(maximum) + op("xor")
                if operation == "add": overflow = local_get(a) + local_get(r) + op("xor") + local_get(b) + local_get(r) + op("xor")
                else: overflow = local_get(a) + local_get(b) + op("xor") + local_get(a) + local_get(r) + op("xor")
                overflow += op("and") + c(0) + op("lt_s")
                return code + clamp + local_get(a) + local_get(b) + op(operation) + local_tee(r) + overflow + OP["select"]
            if carrier == "i32":
                # The exact 32-bit product fits in i64; clamp it there.
                extend = OP["i64.extend_i32_s" if signed else "i64.extend_i32_u"]
                p = self.numeric_local("saturate", 1, "i64")
                code += local_get(a) + extend + local_get(b) + extend + OP["i64.mul"] + local_set(p)
                code += const(maximum, "i64") + local_get(p) + local_get(p) + const(maximum, "i64") + OP["i64.gt_s" if signed else "i64.gt_u"] + OP["select"]
                if signed:
                    code += local_set(p) + const(minimum, "i64") + local_get(p) + local_get(p) + const(minimum, "i64") + OP["i64.lt_s"] + OP["select"]
                return code + OP["i32.wrap_i64"]
            # 64-bit: the wrapped product overflowed exactly when dividing it back by a misses b.
            code += local_get(a) + local_get(b) + OP["i64.mul"] + local_set(r)
            if not signed:
                divisor = local_get(a) + local_get(a) + OP["i64.eqz"] + OP["i64.extend_i32_u"] + OP["i64.or"]
                overflow = local_get(r) + divisor + OP["i64.div_u"] + local_get(b) + OP["i64.ne"] + local_get(a) + OP["i64.eqz"] + OP["i32.eqz"] + OP["i32.and"]
                return code + c(maximum) + local_get(r) + overflow + OP["select"]
            # A divisor of 0 or -1 is replaced by 1 so div_s cannot trap; a == -1 overflows only for b == MIN.
            divisor = c(1) + local_get(a) + local_get(a) + c(1) + OP["i64.add"] + c(1) + OP["i64.le_u"] + OP["select"]
            general = local_get(r) + divisor + OP["i64.div_s"] + local_get(b) + OP["i64.ne"] + local_get(a) + OP["i64.eqz"] + OP["i32.eqz"] + OP["i32.and"]
            overflow = local_get(b) + c(minimum) + OP["i64.eq"] + general + local_get(a) + c(-1) + OP["i64.eq"] + OP["select"]
            clamp = c(minimum) + c(maximum) + local_get(a) + local_get(b) + OP["i64.xor"] + c(0) + OP["i64.lt_s"] + OP["select"]
            return code + clamp + local_get(r) + overflow + OP["select"]
        if name in {"int.rotate_left", "int.rotate_right"} and bits < 32:
            code, (value, count) = self.eager_slots(args)
            if not count_proven:
                code += local_get(count) + c(bits) + op("ge_u") + OP["if"] + BLOCK_VOID + self.shift_count_trap(node, bits) + OP["end"]
            if signed: code += local_get(value) + low_bits + local_set(value)
            out, back = ("shl", "shr_u") if name == "int.rotate_left" else ("shr_u", "shl")
            return (code + local_get(value) + local_get(count) + op(out) + local_get(value) + c(bits) + local_get(count)
                    + op("sub") + op(back) + op("or") + self.narrowed(ty))
        if name in {"int.rotate_left", "int.rotate_right"} and count_proven:
            return self.eager(args) + op("rotl" if name == "int.rotate_left" else "rotr")
        if name in {"int.rotate_left", "int.rotate_right"}:
            code, (value, count) = self.eager_slots(args)
            code += local_get(count) + const(64 if carrier == "i64" else 32, carrier) + OP[f"{carrier}.ge_u"]
            code += OP["if"] + BLOCK_VOID + self.shift_count_trap(node, bits) + OP["end"]
            return code + local_get(value) + local_get(count) + OP[f"{carrier}.{'rotl' if name == 'int.rotate_left' else 'rotr'}"]
        op = {"int.wrapping_add": "add", "int.wrapping_sub": "sub", "int.wrapping_mul": "mul"}[name]
        return self.eager(args) + OP[f"{carrier}.{op}"] + self.narrowed(ty)

    def eager(self, operands):
        """Evaluate operands once, left to right, leaving them on the stack.

        The recipe order is the operand order, so the Wasm stack already holds
        each value in the position its consumer expects; a void operand
        contributes its effects and no value."""
        return b"".join([self.expr(operands[step.index]) for step in self.eager_steps(operands)])

    def eager_steps(self, operands):
        steps = plan_eager(n.attrs["resolved"] for n in operands)
        if self.backend.audit_ir:
            from crank_lang.ir import sequence_verify
            sequence_verify.eager(self.fn.value, operands, steps)
        return steps

    def eager_slots(self, operands):
        """Evaluate as eager() does, but into locals, for a consumer that
        interleaves other code between its uses of the values."""
        code, slots = b"", []
        for step in self.eager_steps(operands):
            code += self.expr(operands[step.index])
            if step.source_type != VOID:
                slot = self.local(step.source_type)
                code += local_set(slot)
                slots.append(slot)
        return code, slots

    def literal(self, value, ty, node):
        if ty == BOOL: value = int(value)
        if ty.name == "f32":
            try: value = struct.unpack("<f", struct.pack("<f", value))[0]
            except OverflowError: value = math.copysign(math.inf, value)
        return const(value, self.backend.type(ty, node))

    def boolean_branch(self, n, lhs, rhs):
        code = lhs + OP["if"] + VALTYPE["i32"]
        if n.value == "and":
            code += rhs + OP["else"] + const(0, "i32") + OP["end"]
        else:
            code += const(1, "i32") + OP["else"] + rhs + OP["end"]
        if self.backend.audit_ir:
            from crank_lang.backends.direct_wasm import body_verify
            body_verify.wasm_boolean(self.fn.value, n, code, lhs, rhs)
        return code

    def expr(self, n):
        ty = n.attrs["resolved"]
        if n.kind == "literal":
            return self.literal(n.value, ty, n)
        if n.kind == "name": return local_get(self.env[n.value])
        if n.kind == "function_ref": return self.backend.function_value(n.value)
        if n.kind == "call" and n.attrs.get("indirect"):
            callee, *args = n.children
            # This emitter only reads the target from an unaliased Wasm local.
            # A mut parameter selects MemoryEmitter, which snapshots the target.
            return self.eager(args) + self.expr(callee) + self.backend.indirect_call(callee.attrs["resolved"])
        if n.kind == "cast":
            if "raw_source" in n.attrs:
                raise Fault("E130", f"ptr.{n.attrs['raw_source']} has no lowering on Direct Wasm yet; run it with the interpreter", n.token)
            if "target_pointer_words" in n.attrs:
                # wasm32: a pointer is one 4-byte word.
                return self.literal(4 * n.attrs["target_pointer_words"], ty, n)
            source = n.children[0]
            fits = self.cast_range(source) if ty.name in LANGUAGE_INTEGERS else None
            if fits is not None:
                bounds = wasm_numeric.numeric_type(ty.name).bounds
                if bounds.lower <= fits[0] and fits[1] < bounds.upper:
                    # The source range lies inside the target: no check can fail.
                    origin = wasm_numeric.numeric_type(source.attrs["resolved"].name)
                    widths = (origin.bits == 64, bounds.upper > 1 << 32 or bounds.lower < -(1 << 31))
                    change = {(True, False): OP["i32.wrap_i64"], (False, True): OP[f"i64.extend_i32_{'s' if origin.signed else 'u'}"]}
                    if origin.bits == 64 and ty.name == "u32":
                        source = self.low_word(source)
                    return self.expr(source) + change.get(widths, b"")
            return self.expr(source) + self.numeric("cast", (source.attrs["resolved"].name, ty.name), n)
        if n.kind == "prefix":
            child = n.children[0]
            if n.value == "!": return self.expr(child) + OP["i32.eqz"]
            if child.kind == "literal":
                return self.literal(-child.value, ty, n)
            if ty.name.startswith("f"):
                return self.expr(child) + self.numeric("negate", (ty.name,), n)
            return const(0, self.backend.type(ty, n)) + self.expr(child) + self.numeric("arithmetic", ("-", ty.name), n)
        if n.kind == "binary":
            left, right = n.children
            if n.value in {"and", "or"}:
                lhs = self.expr(left)
                self.labels.append(None)
                rhs = self.expr(right)
                self.labels.pop()
                return self.boolean_branch(n, lhs, rhs)
            if self.backend.no_trap and n.value in self.PROVEN_OPS and proven_no_trap_operator(n, ty.name):
                if self.backend.audit_ir:
                    from crank_lang.ir import arithmetic_audit
                    arithmetic_audit.operator(self.fn.value, n)
                # Prove both shift bounds before the checked literal lowering below.
                width, signed = self.backend.type(ty, n), ty.name.startswith("i")
                instruction = self.PROVEN_OPS[n.value] + ("" if n.value == "<<" else "_s" if signed else "_u")
                return self.expr(left) + self.expr(right) + OP[f"{width}.{instruction}"]
            if n.value in {"<<", ">>"} and right.kind == "literal":
                shift = wasm_numeric.literal_shift(n.value, ty.name, right.value,
                                                   lambda: self.local(ty))
                if shift is not None:
                    return self.expr(left) + self.reported(shift, wasm_numeric.failures("literal_shift", ty.name), n)
            operand_type = left.attrs["resolved"].name
            if n.value in {"==", "!=", "<", "<=", ">", ">="}:
                return self.eager(n.children) + self.numeric("comparison", (n.value, "i32" if operand_type == "bool" else
                                                                       # A function value is a table slot and an
                                                                       # environment pointer an address.
                                                                       "u32" if operand_type in {"fn", "EnvPtr"} else
                                                                       operand_type), n)
            if n.value == "+" and id(n) in self.backend.call_count_sums():
                # Counts completed calls (SPEC "Additions bounded by call count").
                return self.expr(left) + self.expr(right) + OP["i64.add"]
            exact = n.value in self.EXACT_OPS and self.exact(n)
            if n.value in self.EXACT_OPS and (exact or id(n) in self.backend.accumulator_operations()
                                              or (self.backend.no_trap and proven_no_trap_operator(n, ty.name))):
                if self.backend.audit_ir and (exact or id(n) not in self.backend.accumulator_operations()):
                    from crank_lang.ir import arithmetic_audit
                    if not hasattr(self, "_audit_ranges"):
                        self._audit_ranges = arithmetic_audit.immutable_ranges(self.fn)
                    arithmetic_audit.operator(self.fn.value, n, self._audit_ranges)
                # The operand ranges keep the exact result inside the type,
                # so the wrapping instruction cannot wrap.
                width = self.backend.type(ty, n)
                return self.expr(left) + self.expr(right) + OP[f"{width}.{self.EXACT_OPS[n.value]}"]
            return self.numeric_operands("arithmetic", (n.value, ty.name), n, [self.expr(left), self.expr(right)])
        if n.kind == "call":
            name, args = self.backend.ir.call_parts(n)
            if name == "load_little_endian":
                row = INTEGER_TYPES[ty.name]
                width = row.bits // 8
                fields = self.view_fields(args[0])
                if fields is None:
                    layout = self.backend.layouts.layout(args[0].attrs["resolved"], "wasm32")
                    code, (source, at) = self.eager_slots([args[0], args[2]])
                    length = local_get(source) + memory_op("i64.load", offset=layout.offset("len"))
                    data = local_get(source) + memory_op("i32.load", offset=layout.offset("data"))
                else:
                    # Only a plain name with a fixed descriptor can reach
                    # here. The offset still runs once before either guard.
                    code, (at,) = self.eager_slots([args[2]])
                    data, length = map(local_get, fields)
                offset = args[2].value if args[2].kind == "literal" else None
                if type(offset) is int and 0 <= offset < 1 << 32:
                    # The end fits in i64 even at the largest wasm32 offset.
                    # After the guard the word is inside the slice, so the
                    # load can use its unaligned immediate offset directly.
                    code += length + const(offset + width, "i64") + OP["i64.lt_u"]
                    access = memory_op(row.wasm_load, offset=offset)
                else:
                    # A length never reaches 2**63, so len - width wraps only below width.
                    code += length + const(width, "i64") + OP["i64.lt_u"]
                    code += local_get(at) + length + const(width, "i64") + OP["i64.sub"] + OP["i64.gt_u"] + OP["i32.or"]
                    access = local_get(at) + OP["i32.wrap_i64"] + OP["i32.add"] + memory_op(row.wasm_load)
                code += OP["if"] + BLOCK_VOID + self.backend.trap(n, "R004", f"{width}-byte word is outside its bytes") + OP["end"]
                return code + data + access
            if name == "bytes_find": return self.find_byte(args)
            if name in NUMERIC_INTRINSICS: return self.numeric_intrinsic(name, args, ty, n)
            code = self.eager(args)
            if name == "f64_to_bits": return code + OP["i64.reinterpret_f64"]
            if name == "f32_to_bits": return code + OP["i32.reinterpret_f32"]
            if name == "f64_from_bits": return code + OP["f64.reinterpret_i64"]
            if name == "f32_from_bits": return code + OP["f32.reinterpret_i32"]
            if name in self.backend.functions: return code + self.backend.debug_call(n, self.backend.functions[name])
            if name == "identity_token": return self.backend.emit_identity_token(n)
            if name == "assert_equal":
                operand_type = args[0].attrs["resolved"].name
                code += self.numeric("comparison", ("==", "i32" if operand_type == "bool" else operand_type), n)
            if name in {"assert", "assert_equal"}:
                return code + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + self.backend.trap(n, "R010", "Assertion failed") + OP["end"]
        self.backend.fail(n, f"unsupported expression {n.kind}")

    def view_fields(self, source):
        """Only the memory emitter can cache an immutable slice descriptor."""
        return None

    def find_byte(self, args, *, fields=None):
        """bytes_find: the first position of the byte at or after the start, or
        the length. Only searches shorter than eight bytes need a byte loop."""
        low, high = 0x0101010101010101, 0x8080808080808080
        if fields is None:
            code, (source, byte, at) = self.eager_slots(args)
            layout = self.backend.layouts.layout(args[0].attrs["resolved"], "wasm32")
            length, last, pattern, word = (self.local(Ty("u64")) for _ in range(4))
            data = self.local(Ty("u32"))
            code += local_get(source) + memory_op("i64.load", offset=layout.offset("len")) + local_set(length)
            code += local_get(source) + memory_op("i32.load", offset=layout.offset("data")) + local_set(data)
        else:
            # The first operand is already captured as two scalar locals.
            code, (byte, at) = self.eager_slots(args[1:])
            data, length = fields
            last, pattern, word = (self.local(Ty("u64")) for _ in range(3))
        address = local_get(data) + local_get(at) + OP["i32.wrap_i64"] + OP["i32.add"]
        def step(count): return local_get(at) + const(count, "i64") + OP["i64.add"] + local_tee(at)
        code += OP["block"] + BLOCK_VOID
        # split_once starts at zero, which always fits once a word fits.
        # Other starts still need the unsigned bound, even past the slice end.
        last_word = local_get(length) + const(8, "i64") + OP["i64.sub"]
        code += local_get(length) + const(8, "i64") + OP["i64.ge_u"]
        zero_start = args[2].kind == "literal" and args[2].value == 0
        if zero_start:
            code += OP["if"] + BLOCK_VOID + last_word + local_set(last)
        else:
            code += local_get(at) + last_word + local_tee(last)
            code += OP["i64.le_u"] + OP["i32.and"] + OP["if"] + BLOCK_VOID
        # A fused search can expose the literal separator directly here.
        if args[1].kind == "literal":
            code += const(args[1].value * low, "i64")
        else:
            code += local_get(byte) + OP["i64.extend_i32_u"] + const(low, "i64") + OP["i64.mul"]
        code += local_set(pattern)
        code += OP["loop"] + BLOCK_VOID
        code += address + memory_op("i64.load") + local_get(pattern) + OP["i64.xor"] + local_tee(word)
        # A byte of hits has its high bit set where the word holds the byte. Bits
        # above the first hit may be false, so the lowest counts.
        code += const(low, "i64") + OP["i64.sub"] + local_get(word) + const(-1, "i64") + OP["i64.xor"] + OP["i64.and"]
        code += const(high, "i64") + OP["i64.and"] + local_tee(word)
        # Only a miss can advance the cursor. A hit falls out of the
        # loop with its mask intact, so the back edge needs no negation.
        code += OP["i64.eqz"] + OP["if"] + BLOCK_VOID
        code += step(8) + local_get(last) + OP["i64.le_u"] + OP["br_if"] + uleb(1)
        code += local_get(at) + local_get(length) + OP["i64.eq"] + OP["br_if"] + uleb(3)
        # One to seven bytes remain. The final word overlaps only bytes we
        # already searched without a hit. It ends exactly at the slice end,
        # so a miss in that word takes the equality exit above.
        code += local_get(last) + local_set(at) + OP["br"] + uleb(1) + OP["end"] + OP["end"]
        code += local_get(at) + local_get(word) + OP["i64.ctz"] + const(3, "i64") + OP["i64.shr_u"] + OP["i64.add"] + local_set(at)
        code += OP["else"]
        # Guard the first scalar load once. Thereafter at < length, so a
        # miss increments at without wrapping and stops exactly at length.
        if zero_start:
            code += local_get(length) + OP["i64.eqz"] + OP["br_if"] + uleb(1)
        else:
            code += local_get(at) + local_get(length) + OP["i64.ge_u"] + OP["if"] + BLOCK_VOID
            code += local_get(length) + local_set(at) + OP["br"] + uleb(2) + OP["end"]
        code += OP["loop"] + BLOCK_VOID
        code += address + memory_op("i32.load8_u") + local_get(byte) + OP["i32.eq"] + OP["br_if"] + uleb(2)
        code += step(1) + local_get(length) + OP["i64.ne"] + OP["br_if"] + uleb(0)
        code += OP["end"] + OP["end"] + OP["end"]
        return code + local_get(at)

    def loop_condition(self, node):
        return self.expr(node)

    def enter_branch(self, n, holds):
        """Hook before the then-branch (holds) or else-branch of the if `n`; returns state for leave_branch."""
        return None

    def leave_branch(self, state):
        """Hook after a branch entered with enter_branch."""

    def repeated_block(self, body):
        return self.block(body)

    def loop_body_end(self, n):
        """Called when the body of the while `n` has been emitted to its end."""

    def block(self, body):
        previous = self.env.copy()
        ranges = self.__dict__.setdefault("slot_ranges", {})
        self.slot_ranges = dict(ranges)  # learn_range writes to it, and the caller may hold the old one
        code = b""
        for n in body:
            code += self.backend.line_mark(n) + self.statement(n)
            self.learn_range(n)
        self.env = previous
        self.slot_ranges = ranges
        return code

    def learn_range(self, n):
        """Narrow an immutable local after "if x < A or x > B { ... return }".

        Control continues past the statement only when every comparison was
        false, and nothing can write the local, so the rest of the block sees
        A <= x <= B."""
        if n.kind != "if" or n.attrs.get("else") or not n.attrs.get("body") or n.attrs["body"][-1].kind != "return":
            return
        terms, pending = [], [n.children[0]]
        while pending:
            term = pending.pop()
            if term.kind == "binary" and term.value == "or": pending.extend(term.children)
            else: terms.append(term)
        slot = low = high = None
        for term in terms:
            if term.kind != "binary" or term.value not in {"<", ">"} or term.children[0].kind != "name": return
            name, limit = term.children
            if limit.kind == "literal" and type(limit.value) is int: value = limit.value
            elif (limit.kind == "prefix" and limit.value == "-" and limit.children[0].kind == "literal"
                  and type(limit.children[0].value) is int): value = -limit.children[0].value
            else: return
            found = self.env.get(name.value)
            if type(found) is not int or slot not in (None, found): return
            slot = found
            if term.value == "<": low = value if low is None else max(low, value)
            else: high = value if high is None else min(high, value)
        if slot is None: return
        known = self.slot_ranges.get(slot)
        if known is None:
            # Only an immutable scalar parameter is as stable as an immutable local.
            if not any(p.value == name.value and not p.attrs["mutable"] and not p.attrs.get("readonly")
                       and self.env.get(p.value) == slot and p.attrs["type"].name in LANGUAGE_INTEGERS
                       for p in self.params):
                return
            bounds = wasm_numeric.numeric_type(name.attrs["resolved"].name).bounds
            known = (bounds.lower, bounds.upper - 1)
        self.slot_ranges[slot] = (known[0] if low is None else max(known[0], low),
                                  known[1] if high is None else min(known[1], high))

    def branch_range(self, condition):
        """(slot, range) an immutable local holds inside "if x < A { ... }", or None.

        Covers one comparison of the local with a literal. Nothing can write
        the local, so the range holds for the whole body."""
        if (condition.kind != "binary" or condition.value not in {"<", "<=", ">", ">="}
                or condition.children[0].kind != "name"):
            return None
        name, limit = condition.children
        if limit.kind == "literal" and type(limit.value) is int: value = limit.value
        elif (limit.kind == "prefix" and limit.value == "-" and limit.children[0].kind == "literal"
              and type(limit.children[0].value) is int): value = -limit.children[0].value
        else: return None
        slot = self.env.get(name.value)
        if type(slot) is not int: return None
        known = self.slot_ranges.get(slot)
        if known is None:
            # Only an immutable scalar parameter is as stable as an immutable local.
            if not any(p.value == name.value and not p.attrs["mutable"] and not p.attrs.get("readonly")
                       and self.env.get(p.value) == slot and p.attrs["type"].name in LANGUAGE_INTEGERS
                       for p in self.params):
                return None
            bounds = wasm_numeric.numeric_type(name.attrs["resolved"].name).bounds
            known = (bounds.lower, bounds.upper - 1)
        low, high = known
        if condition.value == ">": low = max(low, value + 1)
        elif condition.value == ">=": low = max(low, value)
        elif condition.value == "<": high = min(high, value - 1)
        else: high = min(high, value)
        return None if low > high else (slot, (low, high))

    def statement(self, n):
        k = n.kind
        if k == "unsafe":
            return self.block(n.attrs["body"])
        if k == "bind":
            code = self.expr(n.children[0])
            slot = self.local(n.attrs["resolved"])
            self.remember_range(n, slot)
            self.env[n.value] = slot
            if self.backend.dwarf_slots is not None:
                # The memory emitter delegates promoted scalar bindings here.
                # Frame storage and borrowed aliases never take this path.
                self.backend.dwarf_slots[id(n)] = slot
            return code + local_set(slot)
        if k == "assign":
            lhs, rhs = n.children
            # The snapshot and the evaluated value wait on the Wasm stack: the
            # destination is a local no expression can write, and the recipe
            # consumes them in the order it produced them.
            code, destination, pending = b"", None, []
            for step in plan_assignment(rhs.attrs["resolved"], lhs.attrs["resolved"], n.value):
                if step.kind == StepKind.MUTABLE_PLACE: destination = self.env[lhs.value]
                elif step.kind == StepKind.SNAPSHOT: pending.append(local_get(destination))
                elif step.kind == StepKind.EVALUATE: pending.append(self.expr(rhs))
                elif step.kind == StepKind.COMBINE and (self.__dict__.get("exact_step") is n or "range_step" in n.attrs
                                                       or (self.backend.no_trap and "step_proof" in n.attrs)):
                    # A range loop steps only under i < end, so its step cannot overflow either.
                    code += b"".join(pending) + OP[value_type(step.target_type) + ".add"]
                    pending = []
                elif step.kind == StepKind.COMBINE:
                    code += self.numeric_operands("arithmetic", (step.operator, step.target_type.name), n, pending)
                    pending = []
                elif step.kind == StepKind.STORE: code += b"".join(pending) + local_set(destination)
                elif step.kind not in {StepKind.CAPTURE_ADDRESS, StepKind.ADAPT}:
                    self.backend.fail(n, f"unsupported assignment step {step.kind}")
            return code
        if k == "return":
            code = b""
            source = n.children[0].attrs["resolved"] if n.children else None
            for step in plan_return(source, self.fn.attrs["return"]):
                if step.kind == StepKind.EVALUATE: code += self.expr(n.children[0])
                elif step.kind == StepKind.RETURN: code += OP["return"]
                # Scalar values already sit on the Wasm operand stack. This
                # subset has no owners, defers, or representation adaptations.
                elif step.kind not in {StepKind.ADAPT, StepKind.CAPTURE_RETURN, StepKind.CLEAR_SOURCE,
                                      StepKind.EMPTY_RETURN, StepKind.CLEANUP_ALL}:
                    self.backend.fail(n, f"unsupported return step {step.kind}")
            return code
        if k == "expr":
            return self.expr(n.children[0]) + (OP["drop"] if n.children[0].attrs["resolved"] != VOID else b"")
        if k == "if" and n.attrs.get("range_scope"):
            if not n.attrs.get("latched"): return self.block(n.attrs["body"])
            # A continue of this range loop leaves the block and reaches the step after it.
            self.labels.append(("continue", n.attrs["label"]))
            code = OP["block"] + BLOCK_VOID + self.block(n.attrs["body"]) + OP["end"]
            self.labels.pop()
            return code
        if k == "if":
            code = self.expr(n.children[0]) + OP["if"] + BLOCK_VOID
            self.labels.append(None)
            outer = self.__dict__.setdefault("slot_ranges", {})
            narrowed = self.branch_range(n.children[0])
            if narrowed is not None:
                self.slot_ranges = {**outer, narrowed[0]: narrowed[1]}
            scheduler = getattr(self, "cleanup", None)
            before = scheduler.snapshot() if scheduler is not None else None
            facts = self.enter_branch(n, True)
            code += self.block(n.attrs["body"])
            self.leave_branch(facts)
            self.slot_ranges = outer
            if scheduler is not None:
                after_body = scheduler.snapshot(); scheduler.restore(before)
            if n.attrs["else"]:
                facts = self.enter_branch(n, False)
                code += OP["else"] + self.block(n.attrs["else"])
                self.leave_branch(facts)
            if scheduler is not None: scheduler.restore(owners_after(n, after_body, scheduler.snapshot()))
            self.labels.pop()
            return code + OP["end"]
        if k == "while":
            code = OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
            label = n.attrs.get("label")
            self.labels.extend([("break", label), ("continue", label)])
            condition = self.loop_condition(n.children[0])
            # A constant true condition never exits: leave only break and return.
            if condition != const(1, "i32"):
                code += condition + OP["i32.eqz"] + OP["br_if"] + uleb(1)
            code += self.repeated_block(n.attrs["body"])
            self.loop_body_end(n)
            code += OP["br"] + uleb(0) + OP["end"] + OP["end"]
            self.labels.pop(); self.labels.pop()
            return code
        if k in {"break", "continue"}:
            # The innermost loop, or the one whose source label the statement names.
            depth = next(i for i, label in enumerate(reversed(self.labels))
                         if label is not None and label[0] == k and n.value in {None, label[1]})
            return OP["br"] + uleb(depth)
        self.backend.fail(n, f"unsupported statement {k}")


def build(checker, output, *, profile="hosted", wasm_memory_pages=None, memory_limit=None, fuse_try_push=True,
          _owned_lowering=False, wasi=False, wasi_socket=False, recompile=None, no_trap=False, trap_reports=False, component=False,
          line_table=False, build_facts=False, experimental_simd=None, experimental_float_v128=None, dwarf=False, borrowed_dispatch=None, wasm_simd=None):
    """Build a module; recompile(implicit_modules) returns a fresh checker when
    the program needs a bundled module compiled in (float output under --wasi).
    trap_reports makes a hosted module a debug one whose failed checks name
    their code and source line. line_table adds "crank.lines" to a debug
    module. dwarf adds DWARF 4 statements, functions and supported source
    locals to a hosted debug module with a line table. build_facts writes
    build.json, which a release build asks for."""
    if type(dwarf) is not bool:
        raise ValueError("dwarf must be a bool")
    if dwarf and (not line_table or not trap_reports or no_trap or profile != "hosted" or component):
        raise ValueError("dwarf requires a hosted core debug module with a line table")
    if experimental_simd is not None and type(experimental_simd) is not bool:
        raise ValueError("experimental_simd must be a bool")
    if experimental_float_v128 is not None and type(experimental_float_v128) is not bool:
        raise ValueError("experimental_float_v128 must be a bool")
    if wasm_simd is not None and type(wasm_simd) is not bool:
        raise ValueError("wasm_simd must be a bool")
    supports_simd = profile == "hosted" and not (component or wasi or wasi_socket)
    experimental = experimental_simd is not None or experimental_float_v128 is not None
    if not supports_simd and (experimental_simd or experimental_float_v128 or wasm_simd):
        raise ValueError("SIMD requires a hosted core Wasm module without WASI")
    if wasm_simd and experimental:
        raise ValueError("wasm_simd cannot be combined with experimental SIMD options")
    if wasm_simd is None:
        wasm_simd = supports_simd and not experimental
    try:
        return _build(checker, output, profile=profile, wasm_memory_pages=wasm_memory_pages, memory_limit=memory_limit,
                      fuse_try_push=fuse_try_push, _owned_lowering=_owned_lowering, wasi=wasi, wasi_socket=wasi_socket,
                      can_recompile=recompile is not None, no_trap=no_trap, trap_reports=trap_reports, component=component,
                      line_table=line_table, build_facts=build_facts, experimental_simd=experimental_simd,
                      experimental_float_v128=experimental_float_v128, dwarf=dwarf,
                      borrowed_dispatch=borrowed_dispatch, wasm_simd=wasm_simd)
    except FloatFormatterRequired:
        if recompile is None:
            from crank_lang.backends.shared.wasi_target import float_output_error
            raise float_output_error() from None
        return _build(recompile((FLOAT_FORMATTER_MODULE,)), output, profile=profile,
                      wasm_memory_pages=wasm_memory_pages, memory_limit=memory_limit, fuse_try_push=fuse_try_push,
                      _owned_lowering=_owned_lowering, wasi=wasi, wasi_socket=wasi_socket, no_trap=no_trap, trap_reports=trap_reports, component=component,
                      line_table=line_table, build_facts=build_facts, experimental_simd=experimental_simd,
                      experimental_float_v128=experimental_float_v128, dwarf=dwarf,
                      borrowed_dispatch=borrowed_dispatch, wasm_simd=wasm_simd)


def _build(checker, output, *, profile, wasm_memory_pages, fuse_try_push, _owned_lowering, wasi, wasi_socket=False,
           memory_limit=None, can_recompile=False, no_trap=False, trap_reports=False, component=False, line_table=False,
           build_facts=False, experimental_simd=False, experimental_float_v128=False, dwarf=False, borrowed_dispatch=None, wasm_simd=False):
    if line_table and not trap_reports:
        raise ValueError("a line table needs a debug build (trap_reports)")
    from crank_lang.frontend.target_files import require_target
    require_target(checker, "wasm", wasi=wasi, wasi_socket=wasi_socket, profile=profile, component=component)
    validate_profile(profile, "wasm")
    validate_memory_bound(profile, memory_limit, wasm_memory_pages)
    bounded = profile == "bounded"
    profile = emitted_profile(profile)
    from crank_lang.backends.shared.wasi_target import validate_wasi
    validate_wasi(wasi, "wasm", profile)
    validate_wasm_memory_pages(wasm_memory_pages, "wasm")
    validate_memory_limit(memory_limit)
    wasm_memory_pages = resolve_wasm_memory_pages(wasm_memory_pages, memory_limit, "wasm")
    if no_trap:
        # One no-trap rule for every backend: the C emitter decides what is proven.
        from crank_lang.backends.c.backend import reject_trapping_operations
        reject_trapping_operations(checker, profile)
    emitter = DirectWasmBackend(checker, profile=profile, wasm_memory_pages=wasm_memory_pages, memory_limit=memory_limit,
                                fuse_try_push=fuse_try_push, _owned_lowering=_owned_lowering, wasi=wasi, wasi_socket=wasi_socket,
                                borrowed_dispatch=borrowed_dispatch,
                                experimental_v128=wasm_simd or bool(experimental_simd),
                                experimental_float_v128=wasm_simd or bool(experimental_float_v128))
    emitter.no_trap = no_trap
    emitter.export_source = (getattr(checker, "source_folder", None), getattr(checker, "source_collections", ()))
    emitter.component = component
    emitter.trap_reports = trap_reports and profile == "hosted" and not no_trap
    emitter.line_table = line_table and emitter.trap_reports
    if dwarf:
        emitter.dwarf_slots = {}
        # A module of empty functions still has a valid (empty) line table.
        emitter.module.emit_empty_lines = True
    emitter.stack_report = not trap_reports and profile == "hosted" and not no_trap
    emitter.can_recompile = can_recompile
    if component:
        # Before the module is emitted: E217 for an export that WIT cannot state.
        world = emitter.world
    from crank_lang.support.compiler_profile import phase
    with phase("Direct Wasm emission"):
        binary, manifest = emitter.generate()
        if dwarf:
            from crank_lang.backends.direct_wasm.wasm_dwarf import append_dwarf, source_bindings
            binary = append_dwarf(binary, source_bindings(emitter), location_events=emitter.location_events,
                                  inline_sources=emitter.inline_sources())
    wasm_memory_pages = emitter.wasm_memory_pages
    if wasi:
        from crank_lang.backends.shared.wasi_target import verify_wasi_imports
        verify_wasi_imports(binary)
    if profile == "freestanding":
        profile_verified = verify_freestanding_wasm(binary, fixed_memory=emitter.region_only)
    if wasm_memory_pages is not None:
        memory_verified = verify_wasm_memory(binary, wasm_memory_pages)
    if component:  # before a file is written: E217 for a host call that a component has not
        from crank_lang.backends.shared.wasm_clock_component import build_component
        wrapped, wit = build_component(binary, world)
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    roots = (getattr(checker, "source_folder", None), getattr(checker, "source_collections", ()))
    features = output / "module.features.json"
    uses_simd = emitter.module.uses_simd128
    # Replace each output before digesting it. Writing through old links could
    # make two artifacts share bytes and certify the overwritten module for reuse.
    if (build_facts or profile == "freestanding" or wasm_memory_pages is not None or has_wasm_evidence(output)
            or uses_simd or features.exists()):
        with TemporaryDirectory(dir=output, prefix=".wasm-build-") as staging:
            staging = Path(staging)
            artifacts = _write_artifacts(staging, binary, manifest, emitter.program, roots)
            if profile == "freestanding":
                artifacts.append(write_profile_evidence(staging, "direct", emitter.reachability, binary, profile_verified))
            if wasm_memory_pages is not None:
                artifacts.append(write_memory_evidence(staging, binary, memory_verified))
            # Publish the module and its requirements together before any
            # later manifest or evidence failure can leave a stale marker.
            module, *others = artifacts
            published = _publish_module(module, features, uses_simd)
            artifacts = [published, *(artifact.replace(output / artifact.name) for artifact in others)]
    else:
        artifacts = _write_artifacts(output, binary, manifest, emitter.program, roots)
        features.unlink(missing_ok=True)
    if uses_simd:
        artifacts.append(features)
    if component:
        artifacts.append(output / "module.component.wasm")
        artifacts[-1].write_bytes(wrapped)
    if no_trap:
        artifacts.append(no_trap_wasm_evidence(output, binary))
    else:
        (output / NO_TRAP_ARTIFACT).unlink(missing_ok=True)
    if bounded:
        artifacts.append(write_bounded_evidence(output, target="wasm", memory_limit=memory_limit,
                                                artifacts=artifacts, wasm_backend="direct"))
    elif profile == "hosted":
        (output / PROFILE_ARTIFACT).unlink(missing_ok=True)
    if wasm_memory_pages is None:
        (output / MEMORY_ARTIFACT).unlink(missing_ok=True)
    if component:
        (output / "module.wit").write_text(wit)
        artifacts.append(output / "module.wit")
    if build_facts:
        artifacts.append(_write_build_facts(output, checker, artifacts, roots, {
            **({"dwarf": True} if dwarf else {}),
            **({"experimental_simd": True} if experimental_simd else {}),
            **({"experimental_float_v128": True} if experimental_float_v128 else {}),
            **({"simd128": emitter.module.uses_simd128} if wasm_simd or experimental_simd or experimental_float_v128 else {}),
            "profile": profile, "bounded": bounded, "memory_pages": wasm_memory_pages, "memory_limit": memory_limit,
            **({"wasi_socket": wasi_socket} if wasi_socket else {}),
            "wasi": bool(wasi), "no_trap": bool(no_trap), "trap_reports": bool(emitter.trap_reports)},
            borrowed_dispatch=borrowed_dispatch))
    else:
        (output / "build.json").unlink(missing_ok=True)  # left by an earlier build that asked
    return artifacts, manifest


def _publish_module(module, features, uses_simd):
    """Mark a vector module before publication, unmark a scalar one afterward."""
    destination = features.parent / module.name
    if not uses_simd:
        module.replace(destination)
        features.unlink(missing_ok=True)
        return destination

    # A previous SIMD module needs the same marker if replacement fails.
    # Replace the sidecar itself without writing through a stale symlink.
    marked = features.exists()
    staged = module.parent / features.name
    staged.write_bytes(b'{"required": ["simd128"]}\n')
    staged.replace(features)
    try:
        return module.replace(destination)
    except OSError:
        if not marked:
            features.unlink(missing_ok=True)
        raise


def _write_artifacts(output, binary, manifest, ir, roots=(None, ())):
    artifacts = [output / "module.wasm", output / "module.json", output / "module.ir.json"]
    artifacts[0].write_bytes(binary)
    artifacts[1].write_text(json.dumps(manifest, indent=2) + "\n")
    typed = ir.dump()
    folder, collections = roots
    if folder is not None:
        # As the C backend names a file: from the root file's folder, or COLLECTION:path.
        import functools
        from crank_lang.backends.shared.build_files import release_source_name
        from crank_lang.backends.c.build_facts import name_files
        name_files(typed, functools.cache(lambda file: release_source_name(file, folder, collections)))
    artifacts[2].write_text(json.dumps(typed, indent=2) + "\n")
    return artifacts


def _write_build_facts(output, checker, artifacts, roots, options, *, borrowed_dispatch=None):
    """build.json of a Direct Wasm build: no C compiler and no linker, so its options, sources and files."""
    from crank_lang.backends.c.build_facts import source_inputs, wasm_only_facts, write_build_facts
    facts = wasm_only_facts({"backend": "direct", "stack_size": STACK_TOP, **options})
    inputs = source_inputs(getattr(checker, "source_inputs", None) or {}, *roots)
    return write_build_facts(output, facts, inputs, artifacts, borrowed_dispatch=borrowed_dispatch,
                             lock_sha256=getattr(checker, "lock_sha256", None))
