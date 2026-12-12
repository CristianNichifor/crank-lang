"""Internal wasm32 ABI shared by the direct emitter and frame construction.

signature(fn) returns (parameter_types, result_type) for Module.declare_function.
Scalars pass by value; usize is always i64. Aggregates pass as i32 addresses of
caller-owned snapshot copies, so later argument evaluation cannot mutate an
already evaluated value argument. Mutable arguments pass the original i32 address.
Aggregate results use a hidden FIRST i32 output pointer and no Wasm result.
A plain ref result is a nonowning i32 address; an error/ref result retains the
aggregate error protocol with an i32 success pointer in its payload.
A function that is not exported, a test or main returns a !void, !bool or
integer error result as an i32 failed flag: the payload travels in a result
global of its Wasm type and the message pointer and length in two failure
globals, written only on failure. Both are read right after the call.
A using function receives its context address as a trailing i32 parameter.

Storage is exactly BackendLayouts(records).layout(ty, 'wasm32'), including empty
array/record sentinels. Wasm value types do not determine scalar storage widths:
bool/u8 occupy one byte even though their Wasm value type is i32.

The emitter allocates addressable frames statically, descending from STACK_TOP.
Round frame sizes up with align(), preserve the incoming stack pointer, and trap
before subtraction when the frame exceeds (stack_pointer - STACK_BOTTOM). Check
stack_pointer >= STACK_BOTTOM first to prevent unsigned subtraction wrapping.
Every normal return restores the incoming pointer. A function that requests no
frame slot and cannot reach a call cycle reserves no frame and leaves the
stack pointer untouched. Exported entry wrappers reset
the stack pointer to STACK_TOP before entering internal functions, allowing instance
reuse after a trap. Internal calls/recursion bypass that wrapper and never reset it.
The emitter owns frame construction and instructions; this module emits no code.
"""
from crank_lang.frontend.frontend import VOID
from crank_lang.integer_types import INTEGER_TYPES, LANGUAGE_INTEGERS

SCALARS = {**{name: INTEGER_TYPES[name].wasm_value for name in INTEGER_TYPES if name in LANGUAGE_INTEGERS},
           'bool': 'i32', 'f32': 'f32', 'f64': 'f64',
           # A function value is its funcref-table slot.
           'fn': 'i32',
           # An own fn environment word is a linear-memory address.
           'EnvPtr': 'i32'}
STACK_BOTTOM = 1024
STACK_TOP = 65536
MEMORY_PAGES = 1
ALIGNMENT = 16


def align(value, alignment=ALIGNMENT):
    """Round a nonnegative byte count up to a positive power-of-two alignment."""
    if type(value) is not int or value < 0:
        raise ValueError('Alignment requires a nonnegative integer byte count')
    if type(alignment) is not int or alignment < 1 or alignment & (alignment - 1):
        raise ValueError('Alignment must be a positive power of two')
    return (value + alignment - 1) & -alignment


def is_aggregate(ty):
    """Classify a concrete language type; type support is checked by the emitter."""
    return ty != VOID and ty.name not in SCALARS and ty.name != 'ref'


def internal_result(ty):
    """An error result whose payload fits one integer Wasm value, or none."""
    return ty.name == 'error' and (ty.elem == VOID or SCALARS.get(ty.elem.name) in ('i32', 'i64'))


def value_type(ty):
    """References carry an address without making their pointee a scalar."""
    return 'i32' if ty.name == 'ref' else SCALARS[ty.name]


def signature(fn):
    """Return ((Wasm parameter types...), Wasm result or None) for a concrete fn."""
    result = fn.attrs['return']
    if result.name == 'Type':
        raise ValueError('Compile-time types have no runtime ABI')
    aggregate_result = is_aggregate(result)
    params = ['i32'] if aggregate_result else []
    for param in fn.attrs['params']:
        ty = param.attrs['type']
        if param.attrs.get('comptime') or ty == VOID or ty.name == 'Type':
            raise ValueError('ABI parameters must be concrete runtime values')
        params.append('i32' if param.attrs['mutable'] or param.attrs.get('readonly') or is_aggregate(ty) else value_type(ty))
    if fn.attrs.get('using'):
        params.append('i32')
    return tuple(params), None if aggregate_result or result == VOID else value_type(result)
