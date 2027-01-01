"""One row per builtin: what every pass that sorts builtins by effect needs to know.

The passes derive their sets from this table (having), so a builtin is added in one
place and no pass can lack it. This module imports nothing from the compiler.
"""
# What a row may say of its builtin. A row is the frozenset of what holds: building
# a record per row cost every compiler run more than the passes that read the table.
FIELDS = (
    'pure_scalar',         # computes a scalar from scalar arguments alone (frontend.PURE_SCALAR_INTRINSICS)
    'reserved',            # a name no declaration may take
    'settled_read',        # may build a scalar argument beside a mut argument of the same variable
    'key_policy_pure',     # a key policy body may call it
    'effect_summary',      # function effects know it; without this a caller gets every effect
    'io',                  # reads or writes outside the program
    'observes_state',      # reads process-wide state
    'allocates',           # may allocate
    'releases',            # may release storage
    'mutates_allocator',   # changes the state of an allocator it is given
    'no_native_callback',  # neither allocates through nor releases a native provider
    'no_owner_effect',     # its result holds no owner and no arena, so it needs no provenance rule
    'task_safe',           # a pool task may call it
    'task_allocates',      # costs an allocation in the task cost estimate
    'profile_pure',        # the resource profile counts nothing for it
    'profile_allocates',   # the resource profile counts an allocation
    'profile_host',        # the resource profile counts a host call
    'wasm_direct',         # the direct Wasm backend emits it
    'wasm_allocates',      # needs the direct Wasm allocator
)


def _row(fields):
    return frozenset(fields.split())


BUILTINS = {
    'Buffer': _row('reserved'),
    'IO': _row('reserved effect_summary io'),
    'Id': _row('reserved'),
    'Slab': _row('reserved'),
    '[]': _row('reserved'),
    '__time_monotonic_ns': _row('reserved effect_summary observes_state no_native_callback no_owner_effect profile_host'),
    '__time_sleep_ns': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    '__time_wall_ns': _row('reserved effect_summary observes_state no_native_callback no_owner_effect profile_host'),
    'allocator_buffer': _row('reserved effect_summary allocates mutates_allocator wasm_direct wasm_allocates'),
    'allocator_buffer_fill': _row('reserved effect_summary allocates mutates_allocator wasm_direct wasm_allocates'),
    'allocator_byte_builder_with_capacity': _row('reserved effect_summary allocates mutates_allocator task_safe task_allocates wasm_direct wasm_allocates'),
    'allocator_clone': _row('reserved effect_summary allocates mutates_allocator wasm_direct wasm_allocates'),
    'allocator_of': _row('reserved effect_summary allocates no_native_callback task_safe wasm_direct wasm_allocates'),
    'allocator_read_file': _row('reserved effect_summary io allocates mutates_allocator profile_host wasm_direct wasm_allocates'),
    'allocator_read_stdin': _row('reserved effect_summary io allocates mutates_allocator profile_host wasm_direct wasm_allocates'),
    'allocator_reserve': _row('reserved effect_summary allocates mutates_allocator wasm_direct wasm_allocates'),
    'allocator_slab_reserve': _row('reserved effect_summary allocates mutates_allocator wasm_direct wasm_allocates'),
    'arena': _row('reserved effect_summary allocates profile_allocates wasm_direct wasm_allocates'),
    'arena_from_address': _row('reserved effect_summary allocates wasm_direct wasm_allocates'),
    'arena_from_slice': _row('reserved effect_summary allocates wasm_direct wasm_allocates'),
    'arena_remaining': _row('reserved effect_summary no_native_callback profile_allocates wasm_direct wasm_allocates'),
    'arena_reserve': _row('reserved effect_summary allocates mutates_allocator profile_allocates wasm_direct wasm_allocates'),
    'arena_reset': _row('reserved effect_summary releases mutates_allocator no_native_callback profile_allocates wasm_direct wasm_allocates'),
    'assert': _row('reserved key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'assert_equal': _row('reserved key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'buffer': _row('reserved effect_summary allocates no_owner_effect task_safe task_allocates profile_allocates wasm_direct wasm_allocates'),
    'buffer.append': _row('reserved effect_summary allocates mutates_allocator task_safe task_allocates profile_allocates wasm_direct wasm_allocates'),
    'buffer.capacity': _row('reserved settled_read effect_summary no_native_callback no_owner_effect task_safe wasm_direct'),
    'buffer.extend': _row('reserved effect_summary allocates mutates_allocator task_safe task_allocates profile_allocates wasm_direct wasm_allocates'),
    'buffer.fill': _row('reserved effect_summary allocates no_owner_effect profile_allocates wasm_direct wasm_allocates'),
    'buffer.grow': _row('reserved effect_summary allocates mutates_allocator task_safe task_allocates profile_allocates wasm_direct wasm_allocates'),
    'buffer.pop': _row('reserved effect_summary releases mutates_allocator task_safe profile_allocates wasm_direct wasm_allocates'),
    'buffer.push': _row('reserved effect_summary allocates mutates_allocator task_safe task_allocates profile_allocates wasm_direct wasm_allocates'),
    'buffer.replace': _row('reserved effect_summary allocates releases mutates_allocator task_safe task_allocates wasm_direct wasm_allocates'),
    'buffer.reserve': _row('reserved effect_summary allocates no_owner_effect task_safe task_allocates profile_allocates wasm_direct wasm_allocates'),
    'buffer.swap': _row('reserved effect_summary no_native_callback task_safe wasm_direct wasm_allocates'),
    'buffer.swap_remove': _row('reserved effect_summary allocates releases mutates_allocator task_safe wasm_direct wasm_allocates'),
    'buffer.truncate': _row('reserved effect_summary mutates_allocator task_safe profile_allocates wasm_direct wasm_allocates'),
    'byte_builder.append_slice': _row('reserved effect_summary allocates mutates_allocator no_owner_effect task_safe task_allocates wasm_direct wasm_allocates'),
    'byte_builder.capacity': _row('reserved settled_read effect_summary no_native_callback no_owner_effect task_safe wasm_direct wasm_allocates'),
    'byte_builder.clear': _row('reserved effect_summary releases mutates_allocator no_owner_effect task_safe wasm_direct wasm_allocates'),
    'byte_builder.into_bytes': _row('reserved effect_summary wasm_direct wasm_allocates'),
    'byte_builder.len': _row('reserved settled_read effect_summary no_native_callback no_owner_effect task_safe wasm_direct wasm_allocates'),
    'byte_builder.reserve': _row('reserved effect_summary allocates mutates_allocator no_owner_effect task_safe task_allocates wasm_direct wasm_allocates'),
    'byte_builder.with_capacity': _row('reserved effect_summary allocates no_owner_effect wasm_direct wasm_allocates'),
    'byte_builder.with_capacity_in': _row('reserved effect_summary allocates mutates_allocator profile_allocates wasm_direct wasm_allocates'),
    'bytes_find': _row('reserved settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'bytes_move': _row('reserved effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'clone': _row('reserved effect_summary allocates no_owner_effect profile_allocates wasm_direct wasm_allocates'),
    'closure_env_address': _row('reserved effect_summary no_native_callback profile_pure wasm_direct'),
    'closure_env_read': _row('reserved effect_summary no_native_callback profile_pure wasm_direct'),
    'closure_in': _row('reserved'),
    'context': _row('reserved'),
    'error_message': _row('reserved task_safe'),
    'error_name': _row('reserved task_safe'),
    'f32_from_bits': _row('pure_scalar reserved settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'f32_to_bits': _row('pure_scalar reserved settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'f64_from_bits': _row('pure_scalar reserved settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'f64_to_bits': _row('pure_scalar reserved settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'fail': _row('reserved key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'float.sqrt': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'host_dir_change': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_dir_create': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_dir_list': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_dir_lock': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_dir_mode': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_dir_open': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_dir_open_file': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_dir_rename': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_close': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_read': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_read_cancel': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_read_at_cancel': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_write_cancel': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_stdin_read_cancel': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_stream_write_cancel': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_read_at': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_kind': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_modified_ns': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_size': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_sync': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_sync_data': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_truncate': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_write': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_file_writeback': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_process_close': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_process_read': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_process_inherit': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_process_pipeline': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_process_run': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_process_start': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_process_stop': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_process_wait_any': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_close': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_read': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_read_cancel': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_grant_claim': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_listen': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_grant_wait': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_grant_read': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_grant_write': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_serve': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_serve_read': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_serve_write': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_grant_close': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_take': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_write': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_net_write_cancel': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_path_open': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_random_fill': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'host_stdin_read': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'id_index': _row('reserved effect_summary'),
    'identity_token': _row('reserved effect_summary observes_state no_native_callback no_owner_effect wasm_direct'),
    'int.add_carry': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.byte_swap': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.checked_add': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.checked_mul': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.checked_sub': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.convert': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.count_ones': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.floor_div': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.floor_rem': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.leading_zeros': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.max_value': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.min_value': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.mul_wide': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.rotate_left': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.rotate_right': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.saturating_add': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.saturating_mul': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.saturating_sub': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.trailing_zeros': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.truncate': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.wrapping_add': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.wrapping_mul': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.wrapping_shift_left': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'int.wrapping_sub': _row('pure_scalar settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'key_equal': _row('reserved'),
    'key_hash': _row('reserved'),
    'key_policy_check': _row('reserved'),
    'live_allocations': _row('reserved effect_summary observes_state no_native_callback no_owner_effect profile_allocates wasm_direct wasm_allocates'),
    'load_little_endian': _row('reserved settled_read key_policy_pure effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'native_allocator': _row('reserved effect_summary allocates'),
    'os.args': _row('effect_summary io allocates mutates_allocator no_owner_effect profile_host wasm_direct wasm_allocates'),
    'os.env': _row('effect_summary io allocates mutates_allocator no_owner_effect profile_host wasm_direct wasm_allocates'),
    'print': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'read_host_file': _row('reserved'),
    'read_stdin': _row('reserved effect_summary io allocates no_owner_effect profile_host'),
    'slab_clear': _row('reserved effect_summary mutates_allocator no_owner_effect task_safe profile_allocates wasm_direct wasm_allocates'),
    'slab_push': _row('reserved effect_summary allocates mutates_allocator no_owner_effect task_safe task_allocates profile_allocates wasm_direct wasm_allocates'),
    'slab_reserve': _row('reserved effect_summary allocates no_owner_effect task_safe task_allocates profile_allocates wasm_direct wasm_allocates'),
    'store_little_endian': _row('reserved effect_summary no_native_callback no_owner_effect task_safe profile_pure wasm_direct'),
    'system_allocator': _row('reserved effect_summary allocates no_native_callback task_safe wasm_direct wasm_allocates'),
    'view': _row('reserved settled_read key_policy_pure effect_summary no_native_callback task_safe profile_pure wasm_direct'),
    'write_host_file': _row('reserved'),
    'write_stderr': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
    'write_stdout': _row('reserved effect_summary io no_native_callback no_owner_effect profile_host'),
}


def having(field):
    """The names of the builtins with this field set."""
    if field not in FIELDS: raise KeyError(field)
    return frozenset(name for name, row in BUILTINS.items() if field in row)
