"""Private WASI 0.2.3 adapter for a bounded stdin read with a monotonic timer.

The guest may poll two subscriptions and read one byte at a time. It shares
scratch storage through core functions, never an ambient filesystem handle.
"""
from crank_lang.backends.direct_wasm.wasm_binary import (
    Module, OP, call, const, local_get, local_set, local_tee, memory_op, sleb, uleb,
)
from crank_lang.backends.shared.wasm_component import _CORE_FUNC, _CORE_MEMORY, _FUNC, _TYPE, _name, _vec
from tools.checks.wasm_pollable_component import _PollableComponent, _export, _function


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


def _scratch():
    # 0..7 handles, 8..15 poll list descriptor, 16..23 shared list payload,
    # 24..35 read result. Each list must be consumed before the next lowering.
    module = Module()
    module.declare_memory(1, 1, 'memory')
    alloc = module.declare_function(('i32',) * 4, 'i32', 'realloc')
    module.define_function(alloc, (), _trap_if(local_get(0) + local_get(3) + _i32(8)
                                              + OP['i32.gt_u'] + OP['i32.or']) + _i32(16))
    for name, operation in [('load', 'i32.load'), ('byte', 'i32.load8_u')]:
        index = module.declare_function(('i32',), 'i32', name)
        module.define_function(index, (), local_get(0) + memory_op(operation))
    store = module.declare_function(('i32', 'i32'), None, 'store')
    module.define_function(store, (), local_get(0) + local_get(1) + memory_op('i32.store'))
    return module.encode()


class _InputComponent(_PollableComponent):
    def _poll_types(self, blocking):
        poll = _Interface()
        item = poll.export('pollable')
        borrowed = poll.define(b'\x68' + uleb(item))
        items = poll.define(b'\x70' + sleb(borrowed, 33))
        indices = poll.define(b'\x70' + self.valtype('u32'))
        poll.function('poll', [('in', sleb(items, 33))], sleb(indices, 33))
        return poll.declarations

    def streams(self):
        errors = self._interface('wasi:io/error@0.2.3', [_export('error', _TYPE, b'\x01')])
        self.error = self._resource(errors, 'error')
        streams = _Interface()
        item = streams.alias('pollable', self.pollable)
        stream = streams.export('input-stream')
        failure = streams.alias('error', self.error)
        owned = streams.define(b'\x69' + uleb(failure))
        cases = [_name('last-operation-failed') + b'\x01' + sleb(owned, 33) + b'\0', _name('closed') + b'\0\0']
        reason = streams.export('stream-error', streams.define(b'\x71' + _vec(cases)))
        receiver = streams.define(b'\x68' + uleb(stream))
        data = streams.define(b'\x70' + self.valtype('u8'))
        result = streams.define(b'\x6a\x01' + sleb(data, 33) + b'\x01' + sleb(reason, 33))
        params = [('self', sleb(receiver, 33)), ('len', self.valtype('u64'))]
        streams.function('[method]input-stream.read', params, sleb(result, 33))
        owner = streams.define(b'\x69' + uleb(item))
        streams.function('[method]input-stream.subscribe', [('self', sleb(receiver, 33))], sleb(owner, 33))
        index = self._interface('wasi:io/streams@0.2.3', streams.declarations)
        self.stream = self._resource(index, 'input-stream')
        return index

    def stdin(self):
        stdin = _Interface()
        stream = stdin.alias('input-stream', self.stream)
        owner = stdin.define(b'\x69' + uleb(stream))
        stdin.function('get-stdin', [], sleb(owner, 33))
        return self._interface('wasi:cli/stdin@0.2.3', stdin.declarations)

    def wrap_input(self, guest):
        streams = self.streams()
        self.bind(self.stdin(), 'get-stdin', 'open')
        self.bind(streams, '[method]input-stream.subscribe', 'subscribe')
        self.bind(self.clock(), 'subscribe-duration', 'timer')
        self.bind(self.poll, 'poll', 'poll')
        self.bind(streams, '[method]input-stream.read', 'read')
        self.add('core module', _scratch())
        self.add('core instance', b'\0\0\0')
        self.add('alias', _CORE_MEMORY + b'\x01\0' + _name('memory'))
        # Keep allocator private at core function 0. Only list-returning
        # imports get canonical memory and realloc options.
        helpers = ['realloc', 'load', 'byte', 'store']
        for name in helpers:
            self.add('alias', _CORE_FUNC + b'\x01\0' + _name(name))
        names = [None] + helpers[1:]
        for index, name in enumerate(self.bindings):
            options = [b'\x03\0', b'\x04\0'] if name in ('poll', 'read') else []
            self.add('canon', b'\x01\0' + uleb(index) + _vec(options))
            names.append(name)
        for name, resource in [('drop', self.pollable), ('close', self.stream), ('drop-error', self.error)]:
            self.add('canon', b'\x03' + uleb(resource))
            names.append(name)
        params = [('delay', self.valtype('u64')), ('consume', self.valtype('bool'))]
        return self._lift(guest, 'host', 'run', params, 'u32', names, prior_modules=1)


def encode_input(guest):
    """Wrap a trusted core guest with explicit stdin, polling and clock imports."""
    return _InputComponent(blocking=False).wrap_input(guest)


def _return_if(condition, value):
    return condition + OP['if'] + b'\x40' + _i32(value) + OP['return'] + OP['end']


def input_guest(*, leak_subscription=False):
    """Emit the fixed-size pipe probe. The negative test omits one child drop."""
    module = Module()

    def host(name, params, result=None):
        return call(module.import_function('host', name, params, result))

    load = host('load', ('i32',), 'i32')
    byte = host('byte', ('i32',), 'i32')
    store = host('store', ('i32', 'i32'))
    acquire = host('open', (), 'i32')
    subscribe = host('subscribe', ('i32',), 'i32')
    timer = host('timer', ('i64',), 'i32')
    poll = host('poll', ('i32', 'i32', 'i32'))
    read = host('read', ('i32', 'i64', 'i32'))
    drop = host('drop', ('i32',))
    close = host('close', ('i32',))
    drop_error = host('drop-error', ('i32',))

    # Return bytes 0..255, deadline 256, EOF 257, would-block 258 or
    # last-operation-failed 259. Consume the owned error before returning.
    read_one = module.declare_function(('i32', 'i32'), 'i32')
    module.define_function(read_one, (), b''.join([
        _return_if(local_get(1) + _i32(2) + OP['i32.and'], 256),
        local_get(0) + const(1, 'i64') + _i32(24) + read,
        _i32(24) + byte + OP['if'] + b'\x40',
        _return_if(_i32(28) + byte, 257),
        _i32(32) + load + drop_error + _i32(259) + OP['return'] + OP['end'],
        _return_if(_i32(32) + load + OP['i32.eqz'], 258),
        _trap_if(_i32(32) + load + _i32(1) + OP['i32.ne']),
        _i32(28) + load + byte,
    ]))

    run = module.declare_function(('i64', 'i32'), 'i32', 'run')
    stream, count, index, mask = 2, 3, 4, 5
    module.define_function(run, ('i32',) * 4, b''.join([
        _i32(0) + acquire + local_tee(stream) + subscribe + store,
        _i32(4) + local_get(0) + timer + store,
        _i32(0) + _i32(2) + _i32(8) + poll,
        _trap_if(_i32(8) + load + _i32(16) + OP['i32.ne']),
        _i32(12) + load + local_set(count),
        _trap_if(local_get(count) + _i32(1) + OP['i32.sub'] + _i32(1) + OP['i32.gt_u']),
        OP['loop'] + b'\x40',
        local_get(count) + _i32(1) + OP['i32.sub'] + local_tee(count),
        _i32(4) + OP['i32.mul'] + _i32(16) + OP['i32.add'] + load + local_set(index),
        _trap_if(local_get(index) + _i32(1) + OP['i32.gt_u']),
        local_get(mask) + _i32(1) + local_get(index) + OP['i32.shl'] + OP['i32.or'] + local_set(mask),
        local_get(count) + OP['br_if'] + b'\0' + OP['end'],
        local_get(1) + OP['if'] + b'\x40',
        local_get(stream) + local_get(mask) + call(read_one) + local_set(mask) + OP['end'],
        _i32(4) + load + drop,
        b'' if leak_subscription else _i32(0) + load + drop,
        local_get(stream) + close + local_get(mask),
    ]))
    return module.encode()
