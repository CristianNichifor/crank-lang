"""Private binary adapters for narrow WASI 0.2.3 pollable contracts.

Only the clock and stdin adapters import a timer. The consumer can borrow and drop a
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
        self.poll = self._interface('wasi:io/poll@0.2.3', self._poll_types(blocking))
        self.pollable = self._resource(self.poll, 'pollable')

    def _resource(self, instance, name):
        self.add('alias', _TYPE + b'\0' + uleb(instance) + _name(name))
        self.types += 1
        return self.types - 1

    def _poll_types(self, blocking):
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
        return declarations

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
        return self._lift(guest, namespace, entry, params, 'bool', self.bindings + ['drop'])

    def _instantiate_guest(self, guest, namespace, names, prior_modules):
        # Every preceding module has one instance. The synthetic namespace
        # and instantiated guest occupy the next two core instance indices.
        self.add('core module', bytes(guest))
        exports = [_name(name) + b'\0' + uleb(i) for i, name in enumerate(names) if name is not None]
        self.add('core instance', b'\x01' + _vec(exports))
        imports = [_name(namespace) + b'\x12' + uleb(prior_modules)]
        self.add('core instance', b'\0' + uleb(prior_modules) + _vec(imports))
        return prior_modules + 1

    def _lift_entry(self, instance, core_function, entry, params, result, options):
        self.add('alias', _CORE_FUNC + b'\x01' + uleb(instance) + _name(entry))
        signature = self.define(_function(params, self.valtype(result)))
        self.add('canon', b'\0\0' + uleb(core_function) + _vec(options) + uleb(signature))
        self.export(entry, _FUNC, self.funcs)
        # The lift and its export both occupy component function indices.
        self.funcs += 2

    def _lift(self, guest, namespace, entry, params, result, names, *, prior_modules=0, options=()):
        instance = self._instantiate_guest(guest, namespace, names, prior_modules)
        self._lift_entry(instance, len(names), entry, params, result, options)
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
