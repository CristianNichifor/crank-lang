"""Opt-in trial of call records for Direct Wasm function removal."""
from collections import Counter
from contextlib import contextmanager
from unittest.mock import patch
from weakref import ref

from crank_lang.backends.direct_wasm import wasm_code
from crank_lang.backends.shared.wasm_binary import Module


# Bound the entire emission. Never retain decoded rows or duplicate the body.
MAX_BODIES = 512
MAX_CALLS = 4096


def _sites(rows, remaining):
    calls = []
    position = 0
    for op, immediate, raw in rows:
        end = position + len(raw)
        if op == wasm_code.CALL:
            if len(calls) == remaining:
                return None
            calls.append((position, end, immediate))
        position = end
    return tuple(calls)


def _parts(body, start, calls):
    """Unmarked bytes between direct calls move together."""
    position = start
    for begin, end, target in calls:
        if start + begin != position:
            yield None, None, body[position:start + begin]
        position = start + end
        yield wasm_code.CALL, target, body[start + begin:position]
    if position < len(body) - 1:
        yield None, None, body[position:-1]


@contextmanager
def compact_calls():
    """Compare with normal pruning in a separate single-threaded emission."""
    define = Module.define_function
    walk = Module._pruning_parts
    counts, records = Counter(), {}

    def record(module, index, locals, code, lines=()):
        define(module, index, locals, code, lines=lines)
        counts['definitions'] += 1
        # A non-touching lookup keeps the ordinary hit counters comparable.
        rows = dict.get(wasm_code._DECODED, code)
        if not isinstance(rows, tuple):
            counts['missing' if rows is None else 'rejected'] += 1
            return
        counts['available'] += 1
        counts['available_rows'] += len(rows)
        if index in module._lines:
            counts['with_lines'] += 1
            return
        calls = None
        if counts['recorded'] < MAX_BODIES:
            calls = _sites(rows, MAX_CALLS - counts['calls']) if wasm_code.CALL in code else ()
        if calls is None:
            counts['over_budget'] += 1
            return
        counts['recorded'] += 1
        counts['calls'] += len(calls)
        records[ref(module), index] = module._bodies[index], len(rows), calls

    def parts(module, index, body, position):
        item = records.pop((ref(module), index), None)
        if item is None or item[0] is not body or index in module._lines:
            counts['fallback'] += 1
            return walk(module, index, body, position)
        counts['reused'] += 1
        counts['reused_rows'] += item[1]
        return _parts(body, position, item[2])

    with patch.object(Module, 'define_function', record), patch.object(Module, '_pruning_parts', parts):
        yield counts
