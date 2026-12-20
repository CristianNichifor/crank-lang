"""Private WASI 0.2.3 adapter for a bounded stdin read with a monotonic timer.

The guest may poll input, a deadline and a caller-supplied cancellation
source. It reads up to 4096 bytes per call and shares scratch storage through
core functions, never an ambient filesystem handle.
"""
from crank_lang.backends.direct_wasm.wasm_binary import (
    Module, OP, call, const, local_get, local_set, local_tee, memory_copy, memory_op, sleb, uleb,
)
from crank_lang.backends.shared.wasm_component import (
    Enum, List, Record, Result, _CORE_FUNC, _CORE_MEMORY, _FUNC, _TYPE, _imports, _name, _vec,
)
from crank_lang.backends.shared.wasm_pollable_component import _PollableComponent, _export, _function


MAX_CHUNK = 4096
_CHUNK_PAYLOAD = 48
_SCALAR_PAYLOAD = 16
_READ_ERROR = Enum('read-error', ('deadline', 'closed', 'would-block', 'last-operation-failed', 'invalid-length'))


_FILL_STATUS = Enum('fill-status', _READ_ERROR.labels + ('complete',))
_FILL_RESULT = Record('fill-result', (('data', List('u8')), ('status', _FILL_STATUS)))
_CANCEL_STATUS = Enum('fill-status', _FILL_STATUS.labels + ('cancelled',))
_CANCEL_RESULT = Record('fill-result', (('data', List('u8')), ('status', _CANCEL_STATUS)))
_FILL_OUTPUT = _CHUNK_PAYLOAD + MAX_CHUNK
_READ_STEP = 256


class _Interface:
    """Track local type indices, including fresh aliases introduced by exports."""
    def __init__(self):
        self.declarations = []
        self.types = 0

    def _type(self, declaration):
        self.declarations.append(declaration)
        self.types += 1
        return self.types - 1

    def define(self, body):
        return self._type(b'\x01' + body)

    def alias(self, name, outer):
        local = self._type(b'\x02' + _TYPE + b'\x02\x01' + uleb(outer))
        return self.export(name, local)

    def export(self, name, local=None):
        bound = b'\x01' if local is None else b'\0' + uleb(local)
        return self._type(_export(name, _TYPE, bound))

    def function(self, name, params, result):
        signature = self.define(_function(params, result))
        self.declarations.append(_export(name, _FUNC, uleb(signature)))


def _i32(value):
    return const(value, 'i32')


def _trap_if(condition):
    return condition + OP['if'] + b'\x40' + OP['unreachable'] + OP['end']


def _scratch(capacity, payload, *, fill=False, incoming=False, transform=False):
    # Two or three handles at 0, poll list descriptor at 8 or 12, read result at 24.
    # 36..47 hold the optional fill result descriptor. Poll indices and
    # input bytes reuse a payload disjoint from all result descriptors.
    module = Module()
    module.declare_memory(1, 1, 'memory')
    alloc = module.declare_function(('i32',) * 4, 'i32', 'realloc')
    module.define_function(alloc, (), _trap_if(local_get(0) + local_get(3) + _i32(capacity)
                                              + OP['i32.gt_u'] + OP['i32.or']) + _i32(payload))
    for name, operation in [('load', 'i32.load'), ('byte', 'i32.load8_u')]:
        index = module.declare_function(('i32',), 'i32', name)
        module.define_function(index, (), local_get(0) + memory_op(operation))
    store = module.declare_function(('i32', 'i32'), None, 'store')
    module.define_function(store, (), local_get(0) + local_get(1) + memory_op('i32.store'))
    if transform:
        put = module.declare_function(('i32', 'i32'), None, 'put')
        module.define_function(put, (), local_get(0) + local_get(1) + memory_op('i32.store8'))
    if incoming:
        # Keep the caller's byte list disjoint from subsequent poll results.
        # Requests exceeding the single scratch page trap before guest entry.
        data = module.declare_function(('i32',) * 4, 'i32', 'incoming')
        module.define_function(data, (), _trap_if(local_get(0) + local_get(3) + _i32(65536 - 64)
                                                  + OP['i32.gt_u'] + OP['i32.or']) + _i32(64))
    if fill:
        # Keep the accumulated prefix outside the reusable poll/read area.
        append = module.declare_function(('i32', 'i32'), None, 'append')
        module.define_function(append, (), _i32(_FILL_OUTPUT) + local_get(0) + OP['i32.add']
                               + _i32(payload) + local_get(1) + memory_copy())
    return module.encode()


class _StreamComponent(_PollableComponent):
    def _poll_types(self, blocking):
        poll = _Interface()
        item = poll.export('pollable')
        borrowed = poll.define(b'\x68' + uleb(item))
        items = poll.define(b'\x70' + sleb(borrowed, 33))
        indices = poll.define(b'\x70' + self.valtype('u32'))
        poll.function('poll', [('in', sleb(items, 33))], sleb(indices, 33))
        return poll.declarations

    def streams(self, direction):
        errors = self._interface('wasi:io/error@0.2.3', [_export('error', _TYPE, b'\x01')])
        self.error = self._resource(errors, 'error')
        streams = _Interface()
        item = streams.alias('pollable', self.pollable)
        stream = streams.export(direction)
        failure = streams.alias('error', self.error)
        owned = streams.define(b'\x69' + uleb(failure))
        cases = [_name('last-operation-failed') + b'\x01' + sleb(owned, 33) + b'\0', _name('closed') + b'\0\0']
        reason = streams.export('stream-error', streams.define(b'\x71' + _vec(cases)))
        receiver = streams.define(b'\x68' + uleb(stream))
        data = streams.define(b'\x70' + self.valtype('u8'))
        self._methods(streams, receiver, data, reason)
        owner = streams.define(b'\x69' + uleb(item))
        streams.function(f'[method]{direction}.subscribe', [('self', sleb(receiver, 33))], sleb(owner, 33))
        index = self._interface('wasi:io/streams@0.2.3', streams.declarations)
        self.stream = self._resource(index, direction)
        return index

    def stdio(self, name, direction):
        interface = _Interface()
        stream = interface.alias(direction, self.stream)
        owner = interface.define(b'\x69' + uleb(stream))
        interface.function('get-' + name, [], sleb(owner, 33))
        return self._interface(f'wasi:cli/{name}@0.2.3', interface.declarations)


    def _lower(self, scratch, *, fill=False, incoming=False):
        self.add('core module', scratch)
        self.add('core instance', b'\0\0\0')
        self.add('alias', _CORE_MEMORY + b'\x01\0' + _name('memory'))
        # Keep allocator private at core function 0. Only list-returning
        # imports get canonical memory and realloc options.
        helpers = ['realloc', 'load', 'byte', 'store']
        if fill:
            helpers.append('append')
        if incoming:
            self.incoming_allocator = len(helpers)
            helpers.append('incoming')
        for name in helpers:
            self.add('alias', _CORE_FUNC + b'\x01\0' + _name(name))
        names = [None if name in ('realloc', 'incoming') else name for name in helpers]
        for index, name in enumerate(self.bindings):
            options = [b'\x03\0', b'\x04\0'] if name in ('poll', 'read') else []
            if name in ('check', 'write', 'flush'):
                options = [b'\x03\0']
            self.add('canon', b'\x01\0' + uleb(index) + _vec(options))
            names.append(name)
        for name, resource in [('drop', self.pollable), ('close', self.stream), ('drop-error', self.error)]:
            self.add('canon', b'\x03' + uleb(resource))
            names.append(name)
        return names


class _InputComponent(_StreamComponent):
    def _methods(self, streams, receiver, data, reason):
        result = streams.define(b'\x6a\x01' + sleb(data, 33) + b'\x01' + sleb(reason, 33))
        params = [('self', sleb(receiver, 33)), ('len', self.valtype('u64'))]
        streams.function('[method]input-stream.read', params, sleb(result, 33))

    def wrap_input(self, guest, *, chunks=False, fill=False, cancel=False, transform=None):
        streams = self.streams('input-stream')
        if transform is None:
            self.bind(self.stdio('stdin', 'input-stream'), 'get-stdin', 'open')
        self.bind(streams, '[method]input-stream.subscribe', 'subscribe')
        self.bind(self.clock(), 'subscribe-duration', 'timer')
        self.bind(self.poll, 'poll', 'poll')
        self.bind(streams, '[method]input-stream.read', 'read')
        filtered = transform is not None
        scratch = (_scratch(MAX_CHUNK, _CHUNK_PAYLOAD, fill=fill, incoming=filtered, transform=filtered) if chunks
                   else _scratch(8, _SCALAR_PAYLOAD))
        names = self._lower(scratch, fill=fill, incoming=filtered)
        if chunks:
            params = [('delay', self.valtype('u64')), ('limit', self.valtype('u32'))]
            # The guest returns the read result address. The lift copies its
            # list before the next call can reuse the scratch memory.
            result = _FILL_RESULT if fill else Result(List('u8'), _READ_ERROR)
            if transform is not None:
                # The Crank module gets no imports and owns its own memory.
                # Only its scalar function enters the trusted adapter.
                self.add('core module', bytes(transform))
                self.add('core instance', b'\0\x01\0')
                self.add('alias', _CORE_FUNC + b'\x01\x01' + _name('transform'))
                self.add('alias', _CORE_FUNC + b'\x01\0' + _name('put'))
                names.extend(['transform', 'put'])
                borrow = self.define(b'\x68' + uleb(self.stream))
                params.append(('input', sleb(borrow, 33)))
            if cancel:
                borrow = self.define(b'\x68' + uleb(self.pollable))
                params.append(('cancel', sleb(borrow, 33)))
                result = _CANCEL_RESULT
            memory = b'\x03\0'
            if not filtered:
                return self._lift(guest, 'host', 'run', params, result, names, prior_modules=1, options=[memory])
            guest_instance = self._instantiate_guest(guest, 'host', names, 2)
            self._lift_entry(guest_instance, len(names), 'run', params, result, [memory])
            # A user trap during apply must never strand a stream borrow in
            # the lifted call, even when the guest has already dropped it.
            data = List('u8')
            self._lift_entry(guest_instance, len(names) + 1, 'apply', [('data', self.valtype(data))], data,
                             [memory, b'\x04' + uleb(self.incoming_allocator)])
            return self.encode()
        params = [('delay', self.valtype('u64')), ('consume', self.valtype('bool'))]
        return self._lift(guest, 'host', 'run', params, 'u32', names, prior_modules=1)


def encode_input(guest):
    """Wrap a trusted core guest with explicit stdin, polling and clock imports."""
    return _InputComponent(blocking=False).wrap_input(guest)


def encode_chunk_reader():
    """Lift run(delay: u64, limit: u32) -> result<list<u8>, read-error>."""
    return _InputComponent(blocking=False).wrap_input(_guest(chunks=True), chunks=True)


def encode_fill_reader():
    """Accumulate up to limit bytes using a single deadline for the whole call."""
    guest = _guest(chunks=True, fill=True)
    return _InputComponent(blocking=False).wrap_input(guest, chunks=True, fill=True)


def encode_filter(core, *, cancel=False, read_some=False):
    """Expose a borrowed read and a separate import-free transform of its bytes."""
    if _imports(core):
        raise ValueError('the stream filter cannot import host functions')
    guest = _guest(chunks=True, fill=True, transform=True, cancel=cancel, read_some=read_some)
    return _InputComponent(blocking=False).wrap_input(guest, chunks=True, fill=True, transform=core, cancel=cancel)


def encode_cancellable_reader():
    """Lift run(delay, limit, cancel: borrow<pollable>) -> fill-result.

    A reported cancellation wins over deadline and data, preserving the
    prefix from earlier reads. The caller retains the cancellation owner.
    """
    guest = _guest(chunks=True, fill=True, cancel=True)
    return _InputComponent(blocking=False).wrap_input(guest, chunks=True, fill=True, cancel=True)


def _return_if(condition, value):
    return condition + OP['if'] + b'\x40' + _i32(value) + OP['return'] + OP['end']


def input_guest(*, leak_subscription=False):
    """Emit the fixed-size pipe probe. The negative test omits one child drop."""
    return _guest(chunks=False, leak_subscription=leak_subscription)


def _poll_mask(poll, load, handles, descriptor, payload, count, index, mask):
    """Poll handles stored at address zero and fold validated indices into a local bit mask."""
    return b''.join([
        _i32(0) + local_set(mask),
        _i32(0) + _i32(handles) + _i32(descriptor) + poll,
        _trap_if(_i32(descriptor) + load + _i32(payload) + OP['i32.ne']),
        _i32(descriptor + 4) + load + local_set(count),
        _trap_if(local_get(count) + _i32(1) + OP['i32.sub'] + _i32(handles) + OP['i32.ge_u']),
        OP['loop'] + b'\x40',
        local_get(count) + _i32(1) + OP['i32.sub'] + local_tee(count),
        _i32(4) + OP['i32.mul'] + _i32(payload) + OP['i32.add'] + load + local_set(index),
        _trap_if(local_get(index) + _i32(handles) + OP['i32.ge_u']),
        local_get(mask) + _i32(1) + local_get(index) + OP['i32.shl'] + OP['i32.or'] + local_set(mask),
        local_get(count) + OP['br_if'] + b'\0' + OP['end'],
    ])


def _guest(*, chunks, fill=False, cancel=False, leak_subscription=False, transform=False, read_some=False):
    payload = _CHUNK_PAYLOAD if chunks else _SCALAR_PAYLOAD
    module = Module()

    def host(name, params, result=None):
        return call(module.import_function('host', name, params, result))

    load = host('load', ('i32',), 'i32')
    byte = host('byte', ('i32',), 'i32')
    store = host('store', ('i32', 'i32'))
    acquire = local_get(2) if transform else host('open', (), 'i32')
    subscribe = host('subscribe', ('i32',), 'i32')
    timer = host('timer', ('i64',), 'i32')
    poll = host('poll', ('i32', 'i32', 'i32'))
    read = host('read', ('i32', 'i64', 'i32'))
    drop = host('drop', ('i32',))
    close = host('close', ('i32',))
    drop_error = host('drop-error', ('i32',))
    if fill:
        append = host('append', ('i32', 'i32'))

    if transform:
        apply = host('transform', ('i32',), 'i32')
        put = host('put', ('i32', 'i32'))

    # A successful chunk is already in canonical list form at 24. Return
    # zero for that case, or the byte itself in the original scalar probe.
    # Status codes start above the byte range and share the fill enum order.
    def status(name):
        return 256 + (_CANCEL_STATUS if cancel else _FILL_STATUS).labels.index(name)

    read_status = module.declare_function(('i32', 'i32', 'i32'), 'i32')
    module.define_function(read_status, (), b''.join([
        # Cancellation takes priority over an expired timer and ready data.
        _return_if(local_get(1) + _i32(4) + OP['i32.and'], status('cancelled')) if cancel else b'',
        _return_if(local_get(1) + _i32(2) + OP['i32.and'], status('deadline')),
        local_get(0) + local_get(2) + OP['i64.extend_i32_u'] + _i32(24) + read,
        _i32(24) + byte + OP['if'] + b'\x40',
        _return_if(_i32(28) + byte, status('closed')),
        _i32(32) + load + drop_error + _i32(status('last-operation-failed')) + OP['return'] + OP['end'],
        _return_if(_i32(32) + load + OP['i32.eqz'], status('would-block')),
        _trap_if(_i32(32) + load + local_get(2) + OP['i32.gt_u']),
        _trap_if(_i32(28) + load + _i32(payload) + OP['i32.ne']),
        _i32(0) if chunks else _i32(28) + load + byte,
    ]))

    params = ('i64', 'i32') + ('i32',) * (int(transform) + int(cancel))
    cancel_handle = local_get(3 if transform else 2) if cancel else b''
    run = module.declare_function(params, 'i32', 'run')
    stream, count, index, mask, total, length = range(len(params), len(params) + 6)
    handles = 3 if cancel else 2
    descriptor = 4 * handles
    # resource.drop removes the guest borrow, leaving the host's owner alive.
    release_borrow = cancel_handle + drop if cancel else b''
    invalid_limit = local_get(1) + _i32(1) + OP['i32.sub'] + _i32(MAX_CHUNK) + OP['i32.ge_u']
    poll_once = _poll_mask(poll, load, handles, descriptor, payload, count, index, mask)
    if fill:
        # Record at 36: list pointer, length and terminal status. Errors
        # describe why the loop stopped, retaining every byte already read.
        check = (_i32(36) + _i32(_FILL_OUTPUT) + store + _i32(40) + _i32(0) + store
                 + invalid_limit + OP['if'] + b'\x40'
                 + release_borrow + (local_get(2) + close if transform else b'')
                 + _i32(44) + _i32(_FILL_STATUS.labels.index('invalid-length')) + store
                 + _i32(36) + OP['return'] + OP['end'])
        # For a live stream, one positive read completes the frame. The
        # default instead fills it with bounded requests under one timer.
        request = local_get(length)
        advance = local_set(total)
        if not read_some:
            request += (_i32(_READ_STEP) + local_get(length) + _i32(_READ_STEP)
                        + OP['i32.lt_u'] + OP['select'])
            advance = local_tee(total) + local_get(1) + OP['i32.lt_u'] + OP['br_if'] + b'\0'

        consume = b''.join([
            OP['block'] + b'\x40' + OP['loop'] + b'\x40',
            poll_once,
            local_get(1) + local_get(total) + OP['i32.sub'] + local_set(length),
            local_get(stream) + local_get(mask) + request,
            call(read_status) + local_tee(mask) + OP['br_if'] + b'\x01',
            # A successful read is strictly positive and bounded above by
            # the request. Copy now, before the next poll reuses the bytes.
            local_get(total) + _i32(32) + load + local_tee(length) + append,
            local_get(total) + local_get(length) + OP['i32.add'] + advance,
            _i32(status('complete')) + local_set(mask),
            OP['end'] + OP['end'],
        ])
        finish = (_i32(40) + local_get(total) + store
                  + _i32(44) + local_get(mask) + _i32(256) + OP['i32.sub'] + store + _i32(36))
    elif chunks:
        # Keep invalid arguments side-effect free, including no subscription.
        fail = (_i32(24) + _i32(1) + store
                + _i32(28) + local_get(mask) + _i32(256) + OP['i32.sub'] + store)
        check = (invalid_limit + OP['if'] + b'\x40' + _i32(status('invalid-length')) + local_set(mask) + fail
                 + _i32(24) + OP['return'] + OP['end'])
        consume = local_get(stream) + local_get(mask) + local_get(1) + call(read_status) + local_set(mask)
        finish = local_get(mask) + OP['if'] + b'\x40' + fail + OP['end'] + _i32(24)
    else:
        check = b''
        consume = (local_get(1) + OP['if'] + b'\x40' + local_get(stream) + local_get(mask)
                   + _i32(1) + call(read_status) + local_set(mask) + OP['end'])
        finish = local_get(mask)
    module.define_function(run, ('i32',) * (6 if fill else 4), b''.join([
        check,
        # Charge stream acquisition and subscription to the same deadline.
        _i32(4) + local_get(0) + timer + store,
        _i32(0) + acquire + local_tee(stream) + subscribe + store,
        _i32(8) + cancel_handle + store if cancel else b'',
        b'' if fill else poll_once,
        consume,
        release_borrow,
        _i32(4) + load + drop,
        b'' if leak_subscription else _i32(0) + load + drop,
        local_get(stream) + close + finish,
    ]))
    if transform:
        # Apply the Crank export in place to the host's canonical list copy.
        # Return the original pointer and length as a canonical list again.
        entry = module.declare_function(('i32', 'i32'), 'i32', 'apply')
        module.define_function(entry, (), b''.join([
            _trap_if(local_get(1) + _i32(MAX_CHUNK) + OP['i32.gt_u']),
            _i32(36) + local_get(0) + store,
            _i32(40) + local_get(1) + store,
            local_get(1) + OP['if'] + b'\x40',
            OP['loop'] + b'\x40',
            local_get(0) + local_get(0) + byte + apply + put,
            local_get(0) + _i32(1) + OP['i32.add'] + local_set(0),
            local_get(1) + _i32(1) + OP['i32.sub'] + local_tee(1) + OP['br_if'] + b'\0',
            OP['end'] + OP['end'],
            _i32(36),
        ]))
    return module.encode()
