"""Private binary adapters for two narrow WASI 0.2.3 pollable contracts.

Only the clock adapter imports a timer. The consumer can borrow and drop a
caller-supplied pollable but cannot create one. Core guests are trusted test
inputs. Validate the resulting component in the engine before linking it.
"""
from crank_lang.backends.direct_wasm.wasm_binary import sleb, uleb
from crank_lang.backends.shared.wasm_component import (
    _Component, _CORE_FUNC, _FUNC, _TYPE, _name, _vec,
)


def _function(params, result):
    arguments = _vec([_name(name) + ty for name, ty in params])
    return b'\x40' + arguments + (b'\x01\0' if result is None else b'\0' + result)


def _export(name, sort, descriptor):
    return b'\x04\0' + _name(name) + sort + descriptor


class _PollableComponent(_Component):
    def __init__(self, *, blocking):
        super().__init__()
        self.instances = 0
        self.bindings = []
        # Instance-local type 0 is an abstract resource. Each method adds
        # borrow<0> and a function type in this instance's type index space.
        declarations = [_export('pollable', _TYPE, b'\x01')]
        methods = [('ready', self.valtype('bool'))]
        if blocking:
            methods.insert(0, ('block', None))
        for index, (method, result) in enumerate(methods):
            borrow = 1 + 2 * index
            declarations.extend([
                b'\x01\x68\0',
                b'\x01' + _function([('self', sleb(borrow, 33))], result),
                _export('[method]pollable.' + method, _FUNC, uleb(borrow + 1)),
            ])
        self.poll = self._interface('wasi:io/poll@0.2.3', declarations)
        self.pollable = self.types
        self.add('alias', _TYPE + b'\0' + uleb(self.poll) + _name('pollable'))
        self.types += 1

    def _interface(self, name, declarations):
        index = self.define(b'\x42' + _vec(declarations))
        self.add('import', b'\0' + _name(name) + b'\x05' + uleb(index))
        self.instances += 1
        return self.instances - 1

    def clock(self):
        # Alias the outer pollable as local type 0. Exporting its equality
        # bound introduces type 1, so own<1> is the same resource as poll's.
        return self._interface('wasi:clocks/monotonic-clock@0.2.3', [
            b'\x02' + _TYPE + b'\x02\x01' + uleb(self.pollable),
            _export('pollable', _TYPE, b'\0\0'),
            b'\x01\x69\x01',
            b'\x01' + _function([('when', self.valtype('u64'))], b'\x02'),
            _export('subscribe-duration', _FUNC, uleb(3)),
        ])

    def bind(self, instance, method, name):
        self.add('alias', _FUNC + b'\0' + uleb(instance) + _name(method))
        self.bindings.append(name)
        self.funcs += 1

    def wrap(self, guest, namespace, entry, params):
        # Each aliased method lowers to one core function. resource.drop
        # follows them, then the alias of the guest entry point.
        for index in range(self.funcs):
            self.add('canon', b'\x01\0' + uleb(index) + _vec([]))
        self.add('canon', b'\x03' + uleb(self.pollable))
        self.add('core module', bytes(guest))
        names = self.bindings + ['drop']
        exports = [_name(name) + b'\0' + uleb(i) for i, name in enumerate(names)]
        self.add('core instance', b'\x01' + _vec(exports))
        self.add('core instance', b'\0\0' + _vec([_name(namespace) + b'\x12\0']))
        self.add('alias', _CORE_FUNC + b'\x01\x01' + _name(entry))
        signature = self.define(_function(params, self.valtype('bool')))
        self.add('canon', b'\0\0' + uleb(len(names)) + _vec([]) + uleb(signature))
        self.export(entry, _FUNC, self.funcs)
        return self.encode()


def encode_consumer(guest):
    """Lift consume(own<pollable>) -> bool with poll.ready and poll.drop."""
    component = _PollableComponent(blocking=False)
    component.bind(component.poll, '[method]pollable.ready', 'ready')
    own = component.define(b'\x69' + uleb(component.pollable))
    return component.wrap(guest, 'poll', 'consume', [('item', sleb(own, 33))])


def encode_clock(guest):
    """Lift run() -> bool with host.start, wait, check and drop."""
    component = _PollableComponent(blocking=True)
    component.bind(component.clock(), 'subscribe-duration', 'start')
    component.bind(component.poll, '[method]pollable.block', 'wait')
    component.bind(component.poll, '[method]pollable.ready', 'check')
    return component.wrap(guest, 'host', 'run', [])
