"""Private WASI 0.2.3 stdout transfer probe, using one deadline per call."""
from crank_lang.backends.direct_wasm.wasm_binary import (
    Module, OP, call, local_get, local_set, local_tee, sleb, uleb,
)
from crank_lang.backends.shared.wasm_component import Enum, List, Record
from crank_lang.backends.shared.wasm_input_component import (
    MAX_CHUNK, _StreamComponent, _i32, _poll_mask, _return_if, _scratch,
)


_STATUS = Enum('write-status', ('complete', 'deadline', 'closed', 'would-block',
                                'last-operation-failed', 'invalid-length'))
_RESULT = Record('write-result', (('accepted', 'u32'), ('status', _STATUS)))
_CANCEL_STATUS = Enum('write-status', _STATUS.labels + ('cancelled',))
_CANCEL_RESULT = Record('write-result', (('accepted', 'u32'), ('status', _CANCEL_STATUS)))


class _OutputComponent(_StreamComponent):
    def _methods(self, streams, receiver, data, reason):
        error = b'\x01' + sleb(reason, 33)
        permit = streams.define(b'\x6a\x01' + self.valtype('u64') + error)
        unit = streams.define(b'\x6a\0' + error)
        params = [('self', sleb(receiver, 33))]
        streams.function('[method]output-stream.check-write', params, sleb(permit, 33))
        streams.function('[method]output-stream.write', params + [('contents', sleb(data, 33))], sleb(unit, 33))
        streams.function('[method]output-stream.flush', params, sleb(unit, 33))

    def encode_writer(self, *, cancel=False, borrowed=False, resume_flush=False, flush_each_write=False):
        streams = self.streams('output-stream')
        if not borrowed:
            self.bind(self.stdio('stdout', 'output-stream'), 'get-stdout', 'open')
        self.bind(self.clock(), 'subscribe-duration', 'timer')
        self.bind(self.poll, 'poll', 'poll')
        for method, name in [('subscribe', 'subscribe'), ('check-write', 'check'), ('write', 'write'),
                             ('flush', 'flush')]:
            self.bind(streams, '[method]output-stream.' + method, name)
        # 0..11 handles, 16..23 result, 24..39 stream results,
        # 40..47 poll list, 48..59 poll indices, 64 onward guest data.
        names = self._lower(_scratch(12 if cancel else 8, 48, incoming=True), incoming=True)
        params = [('delay', self.valtype('u64')), ('data', self.valtype(List('u8')))]
        if cancel:
            borrow = self.define(b'\x68' + uleb(self.pollable))
            params.append(('cancel', sleb(borrow, 33)))
        if borrowed:
            borrow = self.define(b'\x68' + uleb(self.stream))
            params.append(('output', sleb(borrow, 33)))
        result = _CANCEL_RESULT if cancel else _RESULT
        return self._lift(_guest(cancel, borrowed, resume_flush, flush_each_write), 'host', 'run', params, result, names, prior_modules=1,
                          options=[b'\x03\0', b'\x04' + uleb(self.incoming_allocator)])


def encode_writer():
    """Lift run(delay, data) -> write-result for a transfer of at most 4096 bytes."""
    return _OutputComponent(blocking=False).encode_writer()


def encode_cancellable_writer():
    """Borrow a caller-owned cancellation pollable through the final flush check.

    Reported cancellation takes priority over a deadline and stream readiness.
    An accepted prefix remains counted even if the flush is unconfirmed.
    """
    return _OutputComponent(blocking=False).encode_writer(cancel=True)


def encode_borrowed_writer(*, resume_flush=False, cancel=False, flush_each_write=False):
    """Use empty input to recheck a pending flush only when explicitly requested."""
    return _OutputComponent(blocking=False).encode_writer(borrowed=True, resume_flush=resume_flush, cancel=cancel,
                                                          flush_each_write=flush_each_write)


def _guest(cancel, borrowed, resume_flush, flush_each_write):
    module = Module()

    def host(name, params, result=None):
        return call(module.import_function('host', name, params, result))

    load = host('load', ('i32',), 'i32')
    byte = host('byte', ('i32',), 'i32')
    store = host('store', ('i32', 'i32'))
    owner = 4 if cancel else 3
    acquire = local_get(owner) if borrowed else host('open', (), 'i32')
    subscribe = host('subscribe', ('i32',), 'i32')
    timer = host('timer', ('i64',), 'i32')
    poll = host('poll', ('i32',) * 3)
    check = host('check', ('i32',) * 2)
    write = host('write', ('i32',) * 4)
    flush = host('flush', ('i32',) * 2)
    drop = host('drop', ('i32',))
    close = host('close', ('i32',))
    drop_error = host('drop-error', ('i32',))
    status = (_CANCEL_STATUS if cancel else _STATUS).labels.index

    def error(offset):
        # The u64 permit aligns its variant payload to eight bytes.
        return b''.join([
            _i32(24) + byte + OP['if'] + b'\x40',
            _return_if(_i32(offset) + byte, status('closed')),
            _i32(offset + 4) + load + drop_error,
            _i32(status('last-operation-failed')) + OP['return'] + OP['end'],
        ])

    # Inputs: stream, byte pointer, length. Accepted counts bytes handed
    # to write, including a prefix whose later flush fails or times out.
    transfer = module.declare_function(('i32',) * 3, 'i32')
    accepted, remaining, permit, stalled = 3, 4, 5, 6
    count, index, mask = 7, 8, 9
    module.define_function(transfer, ('i32',) * 7, b''.join([
        OP['loop'] + b'\x40',
        _poll_mask(poll, load, 3 if cancel else 2, 40, 48, count, index, mask),
        # A stop wins over readiness, including on the final flush poll.
        _return_if(local_get(mask) + _i32(4) + OP['i32.and'], status('cancelled')) if cancel else b'',
        _return_if(local_get(mask) + _i32(2) + OP['i32.and'], status('deadline')),
        local_get(0) + _i32(24) + check,
        error(32),
        # A nonzero high word authorizes the entire bounded suffix.
        local_get(2) + local_get(accepted) + OP['i32.sub'] + local_set(remaining),
        _i32(MAX_CHUNK) + _i32(32) + load + _i32(36) + load + OP['select'] + local_set(permit),
        local_get(permit) + OP['i32.eqz'] + OP['if'] + b'\x40',
        # Repoll after zero credit. A second zero stops an always-ready host
        # from spinning without making progress.
        _return_if(local_get(stalled), status('would-block')),
        _i32(1) + local_set(stalled) + OP['br'] + b'\x01' + OP['end'],
        _i32(0) + local_set(stalled),
        # After flush, a positive permit confirms completion.
        _return_if(local_get(remaining) + OP['i32.eqz'], status('complete')),
        local_get(permit) + local_get(remaining) + OP['i32.gt_u'] + OP['if'] + b'\x40',
        local_get(remaining) + local_set(permit) + OP['end'],
        local_get(0) + local_get(1) + local_get(accepted) + OP['i32.add'] + local_get(permit) + _i32(24) + write,
        error(28),
        _i32(16) + local_get(accepted) + local_get(permit) + OP['i32.add'] + local_tee(accepted) + store,
        # A cancellable file owner must be able to confirm every accepted
        # prefix even if the next poll stops before the suffix is written.
        (_i32(1) if flush_each_write else local_get(accepted) + local_get(2) + OP['i32.eq']) + OP['if'] + b'\x40',
        local_get(0) + _i32(24) + flush,
        error(28),
        OP['end'] + OP['br'] + b'\0' + OP['end'] + OP['unreachable'],
    ]))

    params = ('i64', 'i32', 'i32') + ('i32',) * (int(cancel) + int(borrowed))
    run = module.declare_function(params, 'i32', 'run')
    stream = len(params)
    module.define_function(run, ('i32',), b''.join([
        _i32(16) + _i32(0) + store,
        OP['block'] + b'\x40',
        _i32(20) + _i32(status('invalid-length')) + store,
        local_get(2) + _i32(MAX_CHUNK) + OP['i32.gt_u'] + OP['br_if'] + b'\0',
        _i32(20) + _i32(status('complete')) + store,
        # On resumption an empty suffix means all bytes were accepted
        # and flush was issued. Poll for credit without writing or flushing.
        b'' if resume_flush else local_get(2) + OP['i32.eqz'] + OP['br_if'] + b'\0',
        _i32(8) + local_get(3) + store if cancel else b'',
        # Charge stream acquisition and subscription to the same deadline.
        _i32(4) + local_get(0) + timer + store,
        _i32(0) + acquire + local_tee(stream) + subscribe + store,
        _i32(20) + local_get(stream) + local_get(1) + local_get(2) + call(transfer) + store,
        _i32(4) + load + drop,
        _i32(0) + load + drop,
        b'' if borrowed else local_get(stream) + close,
        OP['end'],
        local_get(owner) + close if borrowed else b'',
        # End the guest borrow on every exit. The caller retains the owner.
        local_get(3) + drop if cancel else b'',
        _i32(16),
    ]))
    return module.encode()
