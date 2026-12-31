"""Fresh compiler oracles and measurements shared by edit tools.

Import compiler components only inside the oracle calls. A comparison worker
selects its compiler tree after loading the driver and its evidence helpers.
"""
import hashlib
import json
import math
import sys


def compile_fresh(path):
    """Keep loader/checker/source locals out of the persistent worker frame."""
    from crank_lang.frontend.modules import compile_path
    from crank_lang.ir.ir import lower
    from crank_lang.frontend.frontend import Fault
    program, checker, diagnostics, sources = compile_path(path)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint, notes=d.notes)
    return lower(checker)


def compile_fresh_stable(path):
    """Fresh identity-aware lowering for the function-reuse comparison arm."""
    from crank_lang.frontend.modules import ModuleLoader
    from crank_lang.ir.ir import lower
    from crank_lang.frontend.frontend import Fault
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint, notes=d.notes)
    return lower(checker, stable_bindings=True)


def _emitted_bundle_sha256(source, manifest, native_header, native_modules, native_entry):
    bundle = [source, list(manifest.items()), native_header,
              list(native_modules.items()), native_entry]
    encoded = json.dumps(bundle, separators=(',', ':'), ensure_ascii=True).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _windows_peak_working_set():
    """Return the current process's peak resident working set in bytes."""
    import ctypes

    # PROCESS_MEMORY_COUNTERS uses Windows DWORD and pointer-sized SIZE_T.
    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ('cb', ctypes.c_uint32),
            ('page_fault_count', ctypes.c_uint32),
            ('peak_working_set_size', ctypes.c_size_t),
            ('working_set_size', ctypes.c_size_t),
            ('quota_peak_paged_pool_usage', ctypes.c_size_t),
            ('quota_paged_pool_usage', ctypes.c_size_t),
            ('quota_peak_nonpaged_pool_usage', ctypes.c_size_t),
            ('quota_nonpaged_pool_usage', ctypes.c_size_t),
            ('pagefile_usage', ctypes.c_size_t),
            ('peak_pagefile_usage', ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    current_process = kernel32.GetCurrentProcess
    current_process.argtypes = []
    current_process.restype = ctypes.c_void_p
    get_memory_info = kernel32.K32GetProcessMemoryInfo
    get_memory_info.argtypes = [ctypes.c_void_p, ctypes.POINTER(ProcessMemoryCounters), ctypes.c_uint32]
    get_memory_info.restype = ctypes.c_int32

    counters = ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    # GetCurrentProcess returns a pseudohandle that requires no cleanup.
    if not get_memory_info(current_process(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return counters.peak_working_set_size


def _worker_peak_rss(scope):
    """Report one high-water mark in KiB, rounding partial KiB up."""
    platform = sys.platform
    if platform == 'win32':
        value = _windows_peak_working_set()
    elif platform == 'darwin' or platform.startswith('linux'):
        import resource
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    else:
        raise ValueError(f'Unknown peak RSS unit on {platform}')
    if type(value) is not int or value < 0:
        raise ValueError('Invalid worker peak RSS')
    if not platform.startswith('linux'):
        value = (value + 1023) // 1024
    return {'value': value, 'unit': 'KiB', 'scope': scope}


# Buffering bounds for canonical_ir_sha256; neither affects the hashed bytes.
_CANONICAL_FRAME_BATCH = 4096
_CANONICAL_FRAME_CACHE = 1 << 16


def canonical_ir_sha256(ir):
    """Stream complete supported IR graphs, preserving aliases without repr.

    Object numbers follow deterministic insertion-order traversal. Active backedges
    fail closed; repeated completed objects emit references rather than duplicate
    potentially large subgraphs. No semantic/dynamic record fields are omitted.

    The byte stream is a sequence of ``<utf8 length>:<text>`` frames. Frames are
    buffered and hashed in batches, exact ``str``/``int`` leaves are framed without
    the general JSON encoder, and a record's field dictionary is walked in the
    record's own frame. Type names, object numbers and lengths are ASCII, so their
    frames are written without encoding them first. The frame of an immutable leaf
    (None, a bool, a float, a Ty, an Affine, or a tuple or frozenset of those) is
    kept under the leaf's id() while the leaf itself is held, and written again for
    every later visit of that same object; equal frame texts share one string. None
    of this changes a byte of the stream.

    A StaticTable has slots, so its field dictionary is built here. Each one is
    held until the traversal ends: object numbers are keyed by id(), and a freed
    dictionary's address can be handed to the next table's, which would then be
    written as a reference to the earlier table's fields instead of its own.
    """
    from crank_lang.semantics.affine import Affine
    from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty
    from crank_lang.ir.ir import ProgramIR
    from crank_lang.frontend.permissions import Permissions
    allowed = (ProgramIR, Node, Token, Ty, Affine, StaticTable, Permissions)
    graph_types = allowed + (dict, list, tuple, set, frozenset)
    digest = hashlib.sha256()
    seen, active = {}, set()
    table_fields = []  # Keeps every StaticTable field dictionary's id() unique.
    frames = []
    append = frames.append
    escape = json.encoder.encode_basestring_ascii
    text_frames, int_frames = {}, {}
    count_frames = {}
    # id() -> frame. Each cached leaf is held, which keeps its id() from being reused.
    leaf_frames, held_leaves, shared_frames = {}, [], {}
    leaf_kinds = (bool, bytes, float, Ty, Affine)

    def flush():
        digest.update(''.join(frames).encode('utf-8'))
        frames.clear()

    def emit(value):
        append(str(len(value.encode('utf-8'))) + ':' + value)

    def count_frame(value):
        # Same text as emit(str(value)); decimal digits are one byte each.
        body = str(value)
        frame = str(len(body)) + ':' + body
        if len(count_frames) < _CANONICAL_FRAME_CACHE:
            count_frames[value] = frame
        return frame

    def leaf_frame(value, immutable):
        # Same text as emit(encoded_key(immutable)); escaped JSON is ASCII.
        body = encoded_key(immutable)
        frame = str(len(body)) + ':' + body
        if type(value) is not bytes and len(leaf_frames) < _CANONICAL_FRAME_CACHE:
            leaf_frames[id(value)] = shared_frames.setdefault(frame, frame)
            held_leaves.append(value)
        return frame

    name_frames = {}
    for graph_type in graph_types:
        emit(graph_type.__name__)
        name_frames[graph_type] = frames.pop()
    emit('ref')
    ref_frame = frames.pop()
    dict_frame = name_frames[dict]

    def text_frame(value):
        # Same text as encoded_key(['str', value]); escaped JSON is ASCII.
        body = '["str",' + escape(value) + ']'
        frame = str(len(body)) + ':' + body
        if len(text_frames) < _CANONICAL_FRAME_CACHE:
            text_frames[value] = frame
        return frame

    def int_frame(value):
        # Same text as encoded_key(['int', value]); JSON writes int.__repr__.
        body = '["int",' + int.__repr__(value) + ']'
        frame = str(len(body)) + ':' + body
        if len(int_frames) < _CANONICAL_FRAME_CACHE:
            int_frames[value] = frame
        return frame

    def key(value):
        if value is None or type(value) in (str, int, bool):
            return [type(value).__name__, value]
        if type(value) is float and math.isfinite(value):
            return ['float', value.hex()]
        if type(value) is bytes:
            return ['bytes', value.hex()]
        if type(value) is tuple:
            return ['tuple', [key(v) for v in value]]
        if type(value) is frozenset:
            return ['frozenset', sorted((key(v) for v in value), key=encoded_key)]
        if type(value) in (Ty, Affine):
            return [type(value).__name__, [[k, key(v)] for k, v in sorted(vars(value).items())]]
        raise TypeError('Unsupported canonical key: ' + type(value).__name__)

    def encoded_key(value):
        return json.dumps(value, separators=(',', ':'), ensure_ascii=True)

    def visit(value):
        kind = type(value)
        if kind is str:
            append(text_frames.get(value) or text_frame(value))
            return
        if kind is int:
            append(int_frames.get(value) or int_frame(value))
            return
        if value is None or kind in leaf_kinds:
            append(leaf_frames.get(id(value)) or leaf_frame(value, key(value)))
            return
        if kind in (tuple, frozenset):
            cached = leaf_frames.get(id(value))
            if cached is not None:
                append(cached)
                return
            try:
                immutable = key(value)
            except TypeError:
                pass  # Mutable descendants still participate in graph aliases.
            else:
                append(leaf_frame(value, immutable))
                return
        if kind not in graph_types:
            raise TypeError('Unsupported IR field: ' + kind.__name__)
        identity = id(value)
        if identity in active:
            raise ValueError('Cycle in canonical IR graph')
        number = seen.get(identity)
        if number is not None:
            number = str(number)
            append(ref_frame); append(str(len(number)) + ':' + number)
            return
        number = len(seen)
        seen[identity] = number
        active.add(identity)
        number = str(number)
        append(name_frames[kind]); append(str(len(number)) + ':' + number)
        if len(frames) >= _CANONICAL_FRAME_BATCH:
            flush()
        record = None
        if kind in allowed:
            if kind is StaticTable:
                fields = {name: getattr(value, name) for name in StaticTable.__slots__}
                table_fields.append(fields)
            else:
                fields = vars(value)
            if type(fields) is not dict:
                visit(fields)  # Refuses it exactly like any other unsupported field.
                active.remove(identity)
                return
            # The field dictionary is a numbered graph object of its own.
            record, value, identity, kind = identity, fields, id(fields), dict
            if identity in active:
                raise ValueError('Cycle in canonical IR graph')
            number = seen.get(identity)
            if number is not None:
                number = str(number)
                append(ref_frame); append(str(len(number)) + ':' + number)
                active.remove(record)
                return
            number = len(seen)
            seen[identity] = number
            active.add(identity)
            number = str(number)
            append(dict_frame); append(str(len(number)) + ':' + number)
        count = len(value)
        append(count_frames.get(count) or count_frame(count))
        if kind is dict:
            for k, child in value.items():
                if type(k) is str:
                    append(text_frames.get(k) or text_frame(k))
                else:
                    visit(k)
                kind = type(child)
                if kind is str:
                    append(text_frames.get(child) or text_frame(child))
                elif kind is int:
                    append(int_frames.get(child) or int_frame(child))
                else:
                    visit(child)
        else:
            items = sorted(value, key=lambda k: encoded_key(key(k))) if kind in (set, frozenset) else value
            for child in items:
                kind = type(child)
                if kind is str:
                    append(text_frames.get(child) or text_frame(child))
                elif kind is int:
                    append(int_frames.get(child) or int_frame(child))
                else:
                    visit(child)
        active.remove(identity)
        if record is not None:
            active.remove(record)

    visit(ir)
    flush()
    return digest.hexdigest()
