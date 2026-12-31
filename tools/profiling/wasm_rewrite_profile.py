"""Count Direct Wasm compiler work in a separate, single-threaded emission.

Patch the emitter's pass bindings only for an opt-in run. Every pass sees
the same cache as the next pass. Count each decode in the innermost
observed operation. No clock or instruction loop hook.
"""
from collections import Counter
from contextlib import ExitStack
from functools import wraps
from hashlib import sha256
from unittest.mock import patch

from crank_lang.backends.direct_wasm import (
    body_verify, direct_wasm, direct_wasm_memory, output_verify, wasm_code,
    wasm_error_data, wasm_inline, wasm_temps,
)
from crank_lang.backends.shared.wasm_binary import Module


# The byte-to-byte passes called from _rewritten and the plain-only tail
# in generate. fold_offsets runs in both places.
PASSES = (
    'fold_offsets', 'expand_small_bulk', 'forward_frame_cells', 'promote_frame_cells',
    'merge_frames', 'forward_loads', 'flatten_or', 'mask_tests', 'drop_masked_range_checks',
    'tee_pairs', 'reuse_checked_byte_loads', 'thread_width_chains', 'branch_and_exits',
    'complement_tests', 'reuse_cells', 'drop_decided_checks', 'forward_temporaries',
    'narrow_extended_locals', 'join_temporaries', 'float_offsets', 'remove_local_copies', 'tidy',
)


# Other operations can take many functions as input, or return non-code
# data. Count their visits separately from byte-to-byte rewrite calls.
SCOPES = (
    (direct_wasm_memory.MemoryEmitter, 'generate', 'memory_emission'),
    (wasm_inline, 'inline_calls', 'inlining'),
    (wasm_inline, '_body', 'inline_bodies'),
    (wasm_inline, 'move_tail_equality', 'inline_tail_equality'),
    (direct_wasm, 'repeated_functions', 'repeated_functions'),
    (wasm_error_data, 'unused', 'unused_error_data'),
    (Module, 'remove_functions', 'function_removal'),
    (Module, 'encode', 'module_encoding'),
    (Module, '_branch_hints', 'branch_hints'),
    (body_verify, 'wasm_module', 'module_verification'),
    (body_verify, 'wasm_body', 'body_verification'),
    (output_verify, 'frame', 'frame_verification'),
    (output_verify, 'sites', 'line_verification'),
)


def observe(emit, *, compare_pruning=False):
    """Emit from an empty decoder cache and a warm compiler, comparing exact bytes."""
    with patch.object(wasm_code, '_DECODED', {}):
        reference = emit()
    result = _observe(emit, reference)
    if compare_pruning:
        from tools.profiling.wasm_pruning_profile import compact_calls
        with compact_calls() as counts:
            trial = _observe(emit, reference)
        result['compact_pruning'] = dict(counts=dict(counts), totals=trial['totals'],
                                         function_removal=trial['passes'].get('function_removal', {}))
    return result


def _observe(emit, reference):
    rows = {'other': Counter()}
    seen = set()
    current = rows['other']
    decode, walk = wasm_code.decode, wasm_code._decode

    class Cache(dict):
        def get(self, code, default=None):
            value = super().get(code, default)
            if value is not None:
                if isinstance(value, str):
                    current['rejection_hits'] += 1
                else:
                    current['row_hits'] += 1
                    current['cached_rows'] += len(value)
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
        # Exact byte equality in the same decoder mode, regardless of
        # the originating pass. The bounded compiler cache stays intact.
        key = structural, code
        if key in seen:
            current['repeat_decodes'] += 1
            current['repeat_rows'] += len(result)
        else:
            seen.add(key)
        return result

    def copied(code):
        result = decode(code)
        current['copied_rows'] += len(result)
        return result

    def observer(run, name, *, rewrite=False):
        counters = Counter()

        @wraps(run)
        def counted(*args, **kwargs):
            nonlocal current
            previous = current
            current = rows.setdefault(name, counters)
            try:
                if not rewrite:
                    current['visits'] += 1
                    return run(*args, **kwargs)
                code = args[0]
                copied_before = current['copied_rows']
                result = run(*args, **kwargs)
                output = result[0] if isinstance(result, tuple) else result
                copied = current['copied_rows'] - copied_before
                if copied and output == code:
                    current['unchanged_copied_rows'] += copied
                current['calls'] += 1
                current['changed'] += output != code
                current['input_bytes'] += len(code)
                current['output_bytes'] += len(output)
                return result
            finally:
                current = previous

        return counted

    # Only direct _instructions calls in inline_calls read an expansion.
    # Body analysis and the tail comparator have their own nested scopes.
    instructions = wasm_inline._instructions
    fragment = observer(instructions, 'inline_fragments')

    def inline_instructions(code):
        if current is rows.get('inlining'):
            return fragment(code)
        return instructions(code)

    with ExitStack() as stack:
        stack.enter_context(patch.object(wasm_inline, '_instructions', inline_instructions))
        stack.enter_context(patch.object(wasm_code, '_DECODED', Cache()))
        stack.enter_context(patch.object(wasm_code, '_decode', decode_rows))
        # Also intercept direct imports of the mutable scalar list API.
        for module in (wasm_code, wasm_temps, direct_wasm_memory):
            if getattr(module, 'decode', None) is decode:
                stack.enter_context(patch.object(module, 'decode', copied))
        for name in PASSES:
            run = getattr(direct_wasm, name)
            stack.enter_context(patch.object(direct_wasm, name, observer(run, name, rewrite=True)))
        for owner, attr, name in SCOPES:
            stack.enter_context(patch.object(owner, attr, observer(getattr(owner, attr), name)))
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
