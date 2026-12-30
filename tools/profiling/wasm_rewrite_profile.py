"""Count Direct Wasm compiler work in a separate, single-threaded emission.

Patch the emitter's pass bindings only for an opt-in run. Every pass sees
the same cache as the next pass. Other compiler work, including inlining
and validation, is charged to 'other'. No clock or instruction loop hook.
"""
from collections import Counter
from contextlib import ExitStack
from functools import wraps
from hashlib import sha256
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm, direct_wasm_memory, wasm_code, wasm_temps


# The byte-to-byte passes called from _rewritten and the plain-only tail
# in generate. fold_offsets runs in both places.
PASSES = (
    'fold_offsets', 'expand_small_bulk', 'forward_frame_cells', 'promote_frame_cells',
    'merge_frames', 'forward_loads', 'flatten_or', 'mask_tests', 'drop_masked_range_checks',
    'tee_pairs', 'reuse_checked_byte_loads', 'thread_width_chains', 'branch_and_exits',
    'complement_tests', 'reuse_cells', 'drop_decided_checks', 'forward_temporaries',
    'narrow_extended_locals', 'join_temporaries', 'float_offsets', 'remove_local_copies', 'tidy',
)


def observe(emit):
    """Emit from an empty decoder cache and a warm compiler, comparing exact bytes."""
    with patch.object(wasm_code, '_DECODED', {}):
        reference = emit()
    rows = {'other': Counter()}
    current = rows['other']
    decode, walk = wasm_code.decode, wasm_code._decode

    class Cache(dict):
        def get(self, code, default=None):
            value = super().get(code, default)
            if value is not None:
                current['rejection_hits' if isinstance(value, str) else 'row_hits'] += 1
            return value

        def __setitem__(self, code, value):
            current['writes'] += 1
            super().__setitem__(code, value)

    def decode_rows(code, structural=False):
        kind = 'structural' if structural else 'scalar'
        current[kind + '_decodes'] += 1
        try:
            result = walk(code, structural)
        except wasm_code.Unsupported:
            current[kind + '_rejections'] += 1
            raise
        current[kind + '_rows'] += len(result)
        return result

    def copied(code):
        result = decode(code)
        current['copied_rows'] += len(result)
        return result

    def observe_pass(name):
        run = getattr(direct_wasm, name)
        counters = Counter()

        @wraps(run)
        def counted(code, *args, **kwargs):
            nonlocal current
            previous = current
            current = rows.setdefault(name, counters)
            try:
                result = run(code, *args, **kwargs)
                output = result[0] if isinstance(result, tuple) else result
                current['calls'] += 1
                current['changed'] += output != code
                current['input_bytes'] += len(code)
                current['output_bytes'] += len(output)
                return result
            finally:
                current = previous

        return counted

    with ExitStack() as stack:
        stack.enter_context(patch.object(wasm_code, '_DECODED', Cache()))
        stack.enter_context(patch.object(wasm_code, '_decode', decode_rows))
        # Also intercept direct imports of the mutable scalar list API.
        for module in (wasm_code, wasm_temps, direct_wasm_memory):
            if getattr(module, 'decode', None) is decode:
                stack.enter_context(patch.object(module, 'decode', copied))
        for name in PASSES:
            stack.enter_context(patch.object(direct_wasm, name, observe_pass(name)))
        binary = emit()
    if reference != binary:
        raise ValueError('Direct Wasm profiling changed the emitted module')
    if not rows.get('forward_frame_cells'):
        raise ValueError('No Direct Wasm instruction passes observed')
    totals = Counter()
    for row in rows.values():
        # A scalar miss always installs one entry, even on rejection.
        # All other writes are handoffs from a previous pass.
        row['handoffs'] = row.pop('writes', 0) - row['scalar_decodes']
        if row['handoffs'] < 0:
            raise ValueError('Missing Direct Wasm decoder cache write')
        totals.update(row)
    return {'sha256': sha256(binary).hexdigest(), 'module_bytes': len(binary),
            'totals': dict(totals), 'passes': {name: dict(row) for name, row in rows.items()}}
