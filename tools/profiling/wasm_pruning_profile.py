"""Opt-in trial of call records for Direct Wasm function removal."""
from collections import Counter
from contextlib import contextmanager
from unittest.mock import patch
from weakref import ref

from crank_lang.backends.direct_wasm import wasm_code, wasm_tidy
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

    # Plain builds immediately define each tidied function. Keep one
    # pending handoff and require the exact byte object on definition.
    pending = None

    def encode(instructions, renamed):
        nonlocal pending
        remaining = MAX_CALLS - counts['calls']
        calls = [] if counts['recorded'] < MAX_BODIES else None
        code = bytearray()
        for op, immediate, raw in instructions:
            if renamed and wasm_code.LOCAL_GET <= op <= wasm_code.LOCAL_TEE:
                raw = renamed.get((op, immediate), raw)
            elif op == wasm_code.CALL and calls is not None:
                if len(calls) == remaining:
                    calls = None  # A partial record cannot safely remap calls.
                else:
                    calls.append((len(code), len(code) + len(raw), immediate))
            code.extend(raw)
        output = bytes(code)
        pending = output, len(instructions), None if calls is None else tuple(calls)
        return output

    def record(module, index, locals, code, lines=()):
        nonlocal pending
        handoff, pending = pending, None
        define(module, index, locals, code, lines=lines)
        counts['definitions'] += 1
        # A non-touching lookup keeps the ordinary hit counters comparable.
        rows = dict.get(wasm_code._DECODED, code)
        if isinstance(rows, tuple):
            counts['available'] += 1
            counts['available_rows'] += len(rows)
        elif rows is None:
            counts['missing'] += 1
        else:
            counts['rejected'] += 1
            return
        if index in module._lines:
            counts['with_lines'] += 1
            return
        if handoff is not None and handoff[0] is code:
            _, size, calls = handoff
            counts['tidy_matches'] += 1
            counts['tidy_rows'] += size
        elif rows is not None:
            size = len(rows)
            calls = None
            if counts['recorded'] < MAX_BODIES:
                calls = _sites(rows, MAX_CALLS - counts['calls']) if wasm_code.CALL in code else ()
        else:
            return
        if calls is None:
            counts['over_budget'] += 1
            return
        counts['recorded'] += 1
        counts['calls'] += len(calls)
        records[ref(module), index] = module._bodies[index], size, calls

    def parts(module, index, body, position):
        item = records.pop((ref(module), index), None)
        if item is None or item[0] is not body or index in module._lines:
            counts['fallback'] += 1
            return walk(module, index, body, position)
        counts['reused'] += 1
        counts['reused_rows'] += item[1]
        return _parts(body, position, item[2])

    with (patch.object(wasm_tidy, '_encode_locals', encode), patch.object(Module, 'define_function', record),
          patch.object(Module, '_pruning_parts', parts)):
        yield counts
