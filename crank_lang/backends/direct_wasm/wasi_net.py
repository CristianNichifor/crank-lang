"""One explicitly granted, blocking stream or request channel on WASI Preview 1."""
from crank_lang.backends.direct_wasm.wasi_files import WASI_MODULE, answer, either, i32, when
from crank_lang.backends.direct_wasm.wasm_binary import OP, call, const, global_get, global_set, local_get, memory_op


_OPERATIONS = {
    "net_take": ("fd_fdstat_get", 2),
    "net_read": ("sock_recv", 6),
    "net_write": ("sock_send", 5),
    "net_close": ("fd_close", 1),
}
_TIMED = {"net_read_cancel": "net_read", "net_write_cancel": "net_write"}
SOCKET_OPS = frozenset(_OPERATIONS) | _TIMED.keys()
_SOCKET_STREAM = 6
_NONBLOCK = 4
_READ_WRITE = (1 << 1) | (1 << 6)
_UNCLAIMED, _LIVE, _SPENT = range(3)


def import_wasi_net(backend, needed):
    """Import only reached operations, before any function definitions."""
    if backend.wasi_socket and any(name.startswith(("file_", "dir_", "path_")) for name in needed):
        if backend.wasi_socket == "requests":
            raise ValueError("E214 --wasi-requests cannot share the WASI filesystem descriptor table")
        raise ValueError("E214 --wasi-socket and WASI filesystem access both require descriptor 3")
    needed = needed | {_TIMED[name] for name in needed & _TIMED.keys()}
    for operation, (name, count) in _OPERATIONS.items():
        if operation in needed:
            if not backend.wasi_socket:
                raise ValueError("E209 core:net on WASI requires --wasi-socket or --wasi-requests")
            backend.wasi_imports[name] = backend.module.import_function(WASI_MODULE, name, ("i32",) * count, "i32")


def install_wasi_net(backend, needed):
    timed = needed & _TIMED.keys()
    needed = needed | {_TIMED[name] for name in timed}
    if not needed.intersection(_OPERATIONS):
        return {}
    # Reuse the aligned 24-byte fdstat for one iovec, byte count and recv flags.
    base = (backend.pool_end + 7) & ~7
    backend.pool_end = base + 24
    # Never probe a second descriptor when the expected grant is absent.
    mode = int(backend.wasi_socket == "requests")
    fd = i32(3 + mode)
    state = backend.module.declare_global("i32", _UNCLAIMED)
    imports, functions = backend.wasi_imports, {}

    def define(name, params, code):
        index = backend.module.declare_function(("i32",) * params, "i32")
        backend.module.define_function(index, (), code)
        functions[name] = index

    spent = i32(_SPENT) + global_set(state)
    require_live = when(global_get(state) + i32(_LIVE) + OP["i32.ne"], answer(-1))
    if "net_take" in needed:
        # Even a failed claim consumes the grant. Validate the descriptor before
        # any transfer, without closing a descriptor of the wrong kind.
        define("net_take", 0, (
            when(global_get(state), answer(-1)) + spent
            + when(fd + i32(base) + call(imports["fd_fdstat_get"]), answer(-1))
            + when(i32(base) + memory_op("i32.load8_u") + i32(_SOCKET_STREAM) + OP["i32.ne"], answer(-1))
            + when(i32(base + 2) + memory_op("i32.load16_u") + i32(_NONBLOCK) + OP["i32.and"], answer(-1))
            + when(i32(base + 8) + memory_op("i32.load") + i32(_READ_WRITE) + OP["i32.and"]
                   + i32(_READ_WRITE) + OP["i32.ne"], answer(-1))
            + i32(_LIVE) + global_set(state) + i32(mode)))
    if "net_close" in needed:
        define("net_close", 1, (require_live + when(local_get(0) + i32(1) + OP["i32.ne"], answer(-1))
                                + spent + either(fd + call(imports["fd_close"]), i32(-1), i32(0))))
    for operation in ("net_read", "net_write"):
        if operation not in needed:
            continue
        receive = operation == "net_read"
        # emit_file already clamps the slice to 65536. The host may return a
        # shorter count but never more than the offered amount.
        count = i32(base + 8) + memory_op("i32.load")
        transfer = (fd + i32(base) + i32(1) + i32(0) + i32(base + 8)
                    + (i32(base + 12) if receive else b"") + call(imports[_OPERATIONS[operation][0]]))
        define(operation, 2, (
            require_live + when(local_get(1) + OP["i32.eqz"], answer(0))
            + i32(base) + local_get(0) + memory_op("i32.store")
            + i32(base + 4) + local_get(1) + memory_op("i32.store")
            # A host that omits its results must not reuse fdstat rights
            # or a previous count. Both sentinels fail validation.
            + i32(base + 8) + i32(-1) + memory_op("i32.store")
            + i32(base + 12) + i32(-1) + memory_op("i32.store16")
            + when(transfer, answer(-1))
            + (when(i32(base + 12) + memory_op("i32.load16_u"), answer(-1)) if receive else b"")
            + either(count + local_get(1) + OP["i32.gt_u"], i32(-1), count)))
    for name in sorted(timed):
        # Preview 1 requires blocking sockets here. Never start a blocking
        # operation under a live deadline. Test clocks still use normal I/O.
        index = backend.module.declare_function(("i32", "i32", "i64"), "i32")
        token = local_get(2)
        code = (when(token + const(2, "i64") + OP["i64.eq"], answer(-2))
                + when(token + const(1, "i64") + OP["i64.and"] + OP["i32.wrap_i64"], answer(-1))
                + local_get(0) + local_get(1) + call(functions[_TIMED[name]]))
        backend.module.define_function(index, (), code)
        functions[name] = index
    return functions
