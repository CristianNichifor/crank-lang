"""Explicit stream, request channel, or independent socket grants on WASI Preview 1."""
from crank_lang.frontend.target_files import WASI_SOCKET_MODES
from crank_lang.backends.direct_wasm.wasi_files import WASI_MODULE, answer, either, i32, when
from crank_lang.backends.direct_wasm.wasm_binary import BLOCK_VOID, OP, call, const, global_get, global_set, local_get, local_set, memory_op
from crank_lang.backends.shared.wasi_target import CLOCK_IMPORT, POLL_IMPORT


_OPERATIONS = {
    "net_take": ("fd_fdstat_get", 2),
    "net_read": ("sock_recv", 6),
    "net_write": ("sock_send", 5),
    "net_close": ("fd_close", 1),
}
_TIMED = {"net_read_cancel": "net_read", "net_write_cancel": "net_write"}
_GRANTS = {"net_grant_claim": ("fd_fdstat_get", 2), "net_grant_read": ("sock_recv", 6),
           "net_grant_write": ("sock_send", 5), "net_grant_close": ("fd_close", 1),
           "net_grant_wait": ("poll_oneoff", 4)}
SOCKET_OPS = frozenset(_OPERATIONS) | _TIMED.keys() | _GRANTS.keys()
_SOCKET_STREAM = 6
_NONBLOCK = 4
_READ_WRITE = (1 << 1) | (1 << 6)
_UNCLAIMED, _LIVE, _SPENT = range(3)


def import_wasi_net(backend, needed):
    """Import only reached operations, before any function definitions."""
    if backend.wasi_socket and any(name.startswith(("file_", "dir_", "path_")) for name in needed):
        if backend.wasi_socket is not True:
            _, flag = WASI_SOCKET_MODES[backend.wasi_socket]
            raise ValueError(f"E214 {flag} cannot share the WASI filesystem descriptor table")
        raise ValueError("E214 --wasi-socket and WASI filesystem access both require descriptor 3")
    needed = needed | {_TIMED[name] for name in needed & _TIMED.keys()}
    if needed & _TIMED.keys() and backend.wasi_socket:
        for name, params, result in (CLOCK_IMPORT, POLL_IMPORT, ("fd_fdstat_set_flags", ("i32", "i32"), "i32")):
            backend.wasi_imports[name] = backend.module.import_function(WASI_MODULE, name, params, result)
    for operation, (name, count) in {**_OPERATIONS, **_GRANTS}.items():
        if operation in needed and name not in backend.wasi_imports:
            if not backend.wasi_socket:
                raise ValueError("E209 core:net on WASI requires --wasi-socket, --wasi-requests, --wasi-batch or --wasi-grants")
            backend.wasi_imports[name] = backend.module.import_function(WASI_MODULE, name, ("i32",) * count, "i32")


def install_wasi_net(backend, needed):
    timed = needed & _TIMED.keys()
    needed = needed | {_TIMED[name] for name in timed}
    grants = _install_grants(backend, needed) if needed & _GRANTS.keys() else {}
    if not needed.intersection(_OPERATIONS):
        return grants
    # Reuse the aligned 24-byte fdstat for one iovec, byte count and recv flags.
    base = (backend.pool_end + 7) & ~7
    backend.pool_end = base + 24
    # Never probe a second descriptor when the expected grant is absent.
    mode = WASI_SOCKET_MODES[backend.wasi_socket][0]
    fd = i32(3 + mode)
    state = backend.module.declare_global("i32", _UNCLAIMED)
    flags = backend.module.declare_global("i32", 0) if timed else None
    imports, functions = backend.wasi_imports, grants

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
            (answer(-1) if backend.wasi_socket == "grants" else b"")
            + when(global_get(state), answer(-1)) + spent
            + when(fd + i32(base) + call(imports["fd_fdstat_get"]), answer(-1))
            + when(i32(base) + memory_op("i32.load8_u") + i32(_SOCKET_STREAM) + OP["i32.ne"], answer(-1))
            + when(i32(base + 2) + memory_op("i32.load16_u") + i32(_NONBLOCK) + OP["i32.and"], answer(-1))
            + when(i32(base + 8) + memory_op("i32.load") + i32(_READ_WRITE) + OP["i32.and"]
                   + i32(_READ_WRITE) + OP["i32.ne"], answer(-1))
            + (i32(base + 2) + memory_op("i32.load16_u") + global_set(flags) if timed else b"")
            + i32(_LIVE) + global_set(state) + i32(mode)))
    if "net_close" in needed:
        define("net_close", 1, (require_live + when(local_get(0) + i32(1) + OP["i32.ne"], answer(-1))
                                + spent + either(fd + call(imports["fd_close"]), i32(-1), i32(0))))
    transfers = {}
    for operation in ("net_read", "net_write"):
        if operation not in needed:
            continue
        receive = operation == "net_read"
        # emit_file already clamps the slice to 65536. The host may return a
        # shorter count but never more than the offered amount.
        count = i32(base + 8) + memory_op("i32.load")
        transfer = (fd + i32(base) + i32(1) + i32(0) + i32(base + 8)
                    + (i32(base + 12) if receive else b"") + call(imports[_OPERATIONS[operation][0]]))
        index = backend.module.declare_function(("i32", "i32"), "i32")
        backend.module.define_function(index, ("i32",), (
            require_live + when(local_get(1) + OP["i32.eqz"], answer(0))
            + i32(base) + local_get(0) + memory_op("i32.store")
            + i32(base + 4) + local_get(1) + memory_op("i32.store")
            # A host that omits its results must not reuse fdstat rights
            # or a previous count. Both sentinels fail validation.
            + i32(base + 8) + i32(-1) + memory_op("i32.store")
            + i32(base + 12) + i32(-1) + memory_op("i32.store16")
            + transfer + local_set(2)
            + when(local_get(2) + i32(6) + OP["i32.eq"], answer(-3))
            + when(local_get(2), answer(-1))
            + (when(i32(base + 12) + memory_op("i32.load16_u"), answer(-1)) if receive else b"")
            + either(count + local_get(1) + OP["i32.gt_u"], i32(-1), count)))
        transfers[operation] = index
        index = backend.module.declare_function(("i32", "i32"), "i32")
        code = (local_get(0) + local_get(1) + call(transfers[operation]) + local_set(2)
                + either(local_get(2) + i32(-3) + OP["i32.eq"], i32(-1), local_get(2)))
        backend.module.define_function(index, ("i32",), code)
        functions[operation] = index

    if timed:
        scratch = (backend.pool_end + 7) & ~7
        backend.pool_end = scratch + 176
        ready = _install_ready(backend, scratch, fd)

    for name in sorted(timed):
        index = backend.module.declare_function(("i32", "i32", "i64"), "i32")
        transfer = local_get(0) + local_get(1) + call(transfers[_TIMED[name]])
        ordinary = local_get(0) + local_get(1) + call(functions[_TIMED[name]])
        direction = 1 if name == "net_read_cancel" else 2
        token = local_get(2)
        code = (
            require_live + when(local_get(1) + OP["i32.eqz"], answer(0))
            + when(token + const(2, "i64") + OP["i64.eq"], answer(-2))
            + when(token + const(5, "i64") + OP["i64.lt_s"]
                   + token + const(1, "i64") + OP["i64.and"] + OP["i64.eqz"] + OP["i32.or"],
                   ordinary + OP["return"])
            + when(fd + global_get(flags) + i32(_NONBLOCK) + OP["i32.or"]
                   + call(imports["fd_fdstat_set_flags"]), answer(-1))
            + OP["loop"] + BLOCK_VOID
            + token + const(1, "i64") + OP["i64.shr_u"] + const(2, "i64") + OP["i64.sub"]
            + i32(direction) + call(ready) + local_set(3)
            + when(local_get(3) + OP["i32.eqz"], transfer + local_set(3))
            + local_get(3) + i32(-3) + OP["i32.eq"] + OP["br_if"] + b"\x00" + OP["end"]
            + fd + global_get(flags) + call(imports["fd_fdstat_set_flags"]) + OP["drop"]
            + local_get(3))
        backend.module.define_function(index, ("i32",), code)
        functions[name] = index
    return functions


def _install_ready(backend, base, fd):
    """Poll a monotonic absolute deadline and one socket readiness subscription."""
    imports = backend.wasi_imports
    index = backend.module.declare_function(("i64", "i32"), "i32")
    events, count, now = base + 96, base + 160, base + 168

    def store(offset, value):
        return i32(base + offset) + value + memory_op("i64.store", 3)

    code = b"".join(store(offset, const(value, "i64")) for offset, value in (
        (0, 0), (8, 0), (16, 1), (32, 1), (40, 1), (48, 1),
        (72, 0), (80, 0), (88, 0)))
    code += store(24, local_get(0))
    code += store(56, local_get(1) + OP["i64.extend_i32_u"])
    code += store(64, fd + OP["i64.extend_i32_u"])
    code += store(96, const(-1, "i64")) + store(128, const(-1, "i64"))
    code += i32(count) + i32(0) + memory_op("i32.store")
    code += when(i32(base) + i32(events) + i32(2) + i32(count) + call(imports["poll_oneoff"]), answer(-1))
    code += i32(count) + memory_op("i32.load") + local_set(2)
    code += when(local_get(2) + i32(1) + OP["i32.sub"] + i32(1) + OP["i32.gt_u"], answer(-1))
    for offset in (events, events + 32):
        user = i32(offset) + memory_op("i64.load", 3)
        status = i32(offset + 8) + memory_op("i32.load") + i32(0xffffff) + OP["i32.and"]
        event = (
            when(user + OP["i64.eqz"] + status + OP["i32.eqz"] + OP["i32.and"], answer(-2))
            + when(user + const(1, "i64") + OP["i64.ne"]
                   + status + local_get(1) + i32(16) + OP["i32.shl"] + OP["i32.ne"] + OP["i32.or"], answer(-1)))
        if offset == events:
            code += event
        else:
            code += when(local_get(2) + i32(2) + OP["i32.eq"], event + answer(-1))
    code += when(i32(1) + const(1, "i64") + i32(now) + call(imports["clock_time_get"]), answer(-1))
    code += either(i32(now) + memory_op("i64.load", 3) + local_get(0) + OP["i64.ge_u"], i32(-2), i32(0))
    backend.module.define_function(index, ("i32",), code)
    return index


def _install_grants(backend, needed):
    """Fixed nonblocking descriptors 6..13. Each claim can succeed once."""
    imports, functions = backend.wasi_imports, {}
    live = backend.module.declare_global("i32", 0)
    spent = backend.module.declare_global("i32", 0)
    base = (backend.pool_end + 7) & ~7
    backend.pool_end = base + (17 * 80 + 8 if "net_grant_wait" in needed else 24)

    def define(name, params, code, locals_count=0):
        index = backend.module.declare_function(("i32",) * params, "i32")
        backend.module.define_function(index, ("i32",) * locals_count, code)
        functions[name] = index

    slot = local_get(0)
    bit = i32(1) + slot + OP["i32.shl"]
    fd = i32(6) + slot + OP["i32.add"]
    valid = when(slot + i32(8) + OP["i32.ge_u"], answer(-1))
    require_live = valid + when(global_get(live) + bit + OP["i32.and"] + OP["i32.eqz"], answer(-1))
    if "net_grant_claim" in needed:
        define("net_grant_claim", 1, (
            valid + when(global_get(spent) + bit + OP["i32.and"], answer(-1))
            + global_get(spent) + bit + OP["i32.or"] + global_set(spent)
            + i32(base) + const(0, "i64") + memory_op("i64.store")
            + i32(base + 8) + const(0, "i64") + memory_op("i64.store")
            + when(fd + i32(base) + call(imports["fd_fdstat_get"]), answer(-1))
            + when(i32(base) + memory_op("i32.load8_u") + i32(_SOCKET_STREAM) + OP["i32.ne"], answer(-1))
            + when(i32(base + 2) + memory_op("i32.load16_u") + i32(_NONBLOCK) + OP["i32.and"]
                   + OP["i32.eqz"], answer(-1))
            + when(i32(base + 8) + memory_op("i32.load") + i32(_READ_WRITE) + OP["i32.and"]
                   + i32(_READ_WRITE) + OP["i32.ne"], answer(-1))
            + global_get(live) + bit + OP["i32.or"] + global_set(live) + slot))
    if "net_grant_close" in needed:
        define("net_grant_close", 1, (
            require_live + global_get(live) + bit + OP["i32.xor"] + global_set(live)
            + either(fd + call(imports["fd_close"]), i32(-1), i32(0))))
    for name in ("net_grant_read", "net_grant_write"):
        if name not in needed:
            continue
        receive = name == "net_grant_read"
        count = i32(base + 8) + memory_op("i32.load")
        define(name, 3, (
            require_live + i32(base) + local_get(1) + memory_op("i32.store")
            + i32(base + 4) + local_get(2) + memory_op("i32.store")
            + i32(base + 8) + const(-1, "i64") + memory_op("i64.store")
            + fd + i32(base) + i32(1) + i32(0) + i32(base + 8)
            + (i32(base + 12) if receive else b"") + call(imports[_GRANTS[name][0]]) + local_set(3)
            + when(local_get(3) + i32(6) + OP["i32.eq"], answer(-2))
            + when(local_get(3), answer(-1))
            + (when(i32(base + 12) + memory_op("i32.load16_u"), answer(-1)) if receive else b"")
            + either(count + local_get(2) + OP["i32.gt_u"], i32(-1), count)), 1)
    if "net_grant_wait" in needed:
        define("net_grant_wait", 2, _grant_wait(base, live, imports["poll_oneoff"]), 3)
    return functions


def _grant_wait(base, live, poll):
    # One relative monotonic clock and up to sixteen read/write subscriptions.
    outputs = base + 17 * 48
    result = outputs + 17 * 32
    mask, millis, length, count, ready = map(local_get, range(5))
    allowed = global_get(live) + i32(257) + OP["i32.mul"]
    code = (when(mask + allowed + OP["i32.and"] + mask + OP["i32.ne"], answer(-1))
            + when(millis + i32(0) + OP["i32.lt_s"], answer(-1))
            + when(mask + OP["i32.eqz"], answer(0)))
    duration = millis + OP["i64.extend_i32_u"] + const(1000000, "i64") + OP["i64.mul"]
    for i, value in enumerate((0, 0, 1, duration, 1, 0)):
        code += i32(base + i * 8) + (value if i == 3 else const(value, "i64")) + memory_op("i64.store")
    code += i32(1) + local_set(2)
    sub = i32(base) + length + i32(48) + OP["i32.mul"] + OP["i32.add"]
    for i in range(16):
        fields = (1 << i, 1 if i < 8 else 2, 6 + i % 8)
        entry = b"".join(sub + const(v, "i64") + memory_op("i64.store", offset=j * 8)
                         for j, v in enumerate(fields))
        code += when(mask + i32(1 << i) + OP["i32.and"], entry + length + i32(1) + OP["i32.add"] + local_set(2))
    code += (i32(result) + i32(0) + memory_op("i32.store")
             + when(i32(base) + i32(outputs) + length + i32(result) + call(poll), answer(-1))
             + i32(result) + memory_op("i32.load") + local_set(3)
             + when(count + OP["i32.eqz"], answer(-1))
             + when(count + length + OP["i32.gt_u"], answer(-1)))
    for i in range(17):
        event = i32(outputs + i * 32)
        code += when(count + i32(i) + OP["i32.gt_u"], (
            when(event + memory_op("i32.load16_u", offset=8), answer(-1))
            + when(event + memory_op("i32.load", offset=4), answer(-1))
            + ready + event + memory_op("i32.load") + OP["i32.or"] + local_set(4)))
    return code + either(ready + mask + OP["i32.and"] + ready + OP["i32.ne"], i32(-1), ready)
