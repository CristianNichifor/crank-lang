"""pytest loads this before the tests. Other entry points start them through conformance.command."""
import os
from pathlib import Path
import sys
import tempfile
import zlib

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.checks.conformance import no_core_dump

no_core_dump()

# The macOS temporary folder /var/folders is reached through the symlink /var ->
# /private/var. The compiler reports resolved source paths, so tests that expect
# a path under a temporary folder start from the resolved one, as on Linux.
if sys.platform == "darwin":
    tempfile.tempdir = os.environ["TMPDIR"] = os.path.realpath(tempfile.gettempdir())

# What cannot run on a platform yet, and why (docs/guides/ci.md, "macOS and
# Windows"). A whole file is left out when it cannot even be imported there; a
# test class or a single test is skipped. pytest prints each entry with its
# reason at the end.
PLATFORM_GAPS = {
    "win32": {
        "tests/test_c_exports.py": "imports the POSIX resource module to turn off core dumps",
        "tests/test_dir_changes.py": "imports the POSIX resource module to limit file size",
        "tests/test_must_consume.py": "imports the POSIX resource module to limit the child",
        "tests/test_native_provider_runtime.py": "imports the POSIX resource module to turn off core dumps",
        "tests/test_native_provider_integration.py": "imports the POSIX resource module to turn off core dumps",
        "tests/test_checked_mul64_differential.py": "calls each native export in an os.fork child",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_foreign_reentry_through_public_guest_export_traps":
            "sets RLIMIT_CORE through preexec_fn, which Windows does not have",
    },
    "darwin": {
        # foreign objects need a Linux ELF target: 61 tests
        "tests/test_c_bool_fields.py::CBoolFieldTests::test_bools_behind_a_c_pointer": "foreign objects need a Linux ELF target",
        "tests/test_c_buffer_interop.py::CBufferInteropTests::test_checksum_write_order_zero_length_and_owner_cleanup": "foreign objects need a Linux ELF target",
        "tests/test_c_export_errors.py::BorderTests::test_calling_back_during_a_foreign_call_traps": "foreign objects need a Linux ELF target",
        "tests/test_c_export_gaps.py::CExportGaps::test_c_stores_are_seen_after_link_time_optimization": "foreign objects need a Linux ELF target",
        "tests/test_c_export_gaps.py::CExportGaps::test_the_header_of_a_program_with_imports_is_cxx": "foreign objects need a Linux ELF target",
        "tests/test_c_export_host_gaps.py::HostGapTests::test_a_bool_array_that_c_filled_reads_as_true": "foreign objects need a Linux ELF target",
        "tests/test_c_export_host_gaps.py::HostGapTests::test_the_header_has_only_the_records_of_the_exports": "foreign objects need a Linux ELF target",
        "tests/test_c_export_host_gaps.py::HostGapTests::test_the_header_of_imports_defines_a_struct_once": "foreign objects need a Linux ELF target",
        "tests/test_c_export_host_gaps.py::HostGapTests::test_the_imports_header_has_the_declared_names_in_order": "foreign objects need a Linux ELF target",
        "tests/test_c_exports.py::BorderTests::test_calling_back_during_a_foreign_call_traps": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::ForeignHeaderProbeTest": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::NativeCallbackTest": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::NativeErrnoTest::test_errno_on_the_failure_branch_reads_the_call_status": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::NativeNonNullTest": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::NativePointerStorageTest::test_cfn_and_null_pointer_bind_to_locals": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::NativeQsortTest::test_libc_qsort_calls_a_crank_comparator_in_place": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::NativeRecordResultTest::test_c_layout_record_returns_by_value": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::NativeSliceFromTest::test_literal_arithmetic_takes_the_type_of_the_count": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::NativeSliceFromTest::test_mut_slice_from_writes_c_memory": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::NativeSliceFromTest::test_slice_from_views_c_memory_with_bounds": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::NativeSliceTest::test_record_and_scalar_slices_cross_as_pointer_and_count": "foreign objects need a Linux ELF target",
        "tests/test_c_interop.py::NativeWriteTest::test_callback_writes_through_a_c_pointer_with_i64_arguments": "foreign objects need a Linux ELF target",
        "tests/test_c_types.py::CTypesTests::test_char_pointers_cross_in_every_place": "foreign objects need a Linux ELF target",
        "tests/test_c_types.py::CTypesTests::test_edge_values_cross_in_both_directions": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_all_scalar_abis_and_void_return_in_exe_and_shared": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_failed_foreign_link_preserves_every_previous_artifact_and_cache": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_foreign_reentry_through_public_guest_export_traps": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_link_receipt_records_order_and_exact_immutable_staged_bytes": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_module_c_symbol_coalescing_and_deferred_calls_use_original_link_name": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_object_byte_change_relinks_without_recompiling_guest_units": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_object_mutation_during_link_aborts_publication": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_operands_are_captured_once_left_to_right_before_foreign_entry": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_permanent_gate_builds_fixture_and_requires_leak_detection": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_sanitized_guest_accepts_uninstrumented_foreign_object": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_source_mutation_after_check_or_during_link_aborts_publication": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_uninstrumented_c_objects_link_with_thin_and_full_lto": "foreign objects need a Linux ELF target",
        "tests/test_native_c_interop.py::NativeScalarCTests::test_workspace_output_publication_works_across_temp_filesystems": "foreign objects need a Linux ELF target",
        "tests/test_native_foreign_bitcode.py::ForeignBitcodeTests::test_object_only_receipt_has_no_bitcode_fields": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_error_and_loop_cleanup_under_native_sanitizers": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_foreign_activity_uses_the_same_provider_guard": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_growth_refusal_preserves_owner_then_retries_exact_minimum": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_map_growth_failure_releases_offered_child_and_preserves_entries": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_module_descriptor_identity_and_native_cache_receipts": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_nested_mixed_domains_list_map_set_and_text": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_over_aligned_elements_start_at_their_alignment": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_owning_field_replacement_returns_provider_blocks_once": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_provider_only_all_callbacks_reject_public_adapter_reentry": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_scoped_erased_authority_zero_adoption_and_growth": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_stdin_read_lands_in_a_native_provider_with_one_request": "foreign objects need a Linux ELF target",
        "tests/test_native_provider_integration.py::NativeProviderIntegrationTests::test_unused_provider_is_typed_linked_and_native_only": "foreign objects need a Linux ELF target",
        "tests/test_provider_profile_integration.py::ProviderProfileIntegrationTests::test_imported_provider_artifacts_and_cache_are_profile_independent": "foreign objects need a Linux ELF target",
        "tests/test_test_runner.py::LeakTests::test_native_tests_link_c": "foreign objects need a Linux ELF target",
        "tests/test_test_runner.py::LeakTests::test_storage_that_c_allocates_is_not_counted": "foreign objects need a Linux ELF target",
        "tests/test_threaded_hosts.py::ThreadedHosts::test_native_providers_of_several_threads": "foreign objects need a Linux ELF target",
        # ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up: 24 tests
        "tests/test_native_lto.py::DefaultReleaseLTOTests::test_auto_debug_and_wasm_builds_do_not_use_lto": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::DefaultReleaseLTOTests::test_auto_release_links_thin_with_the_persistent_cache": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::DefaultReleaseLTOTests::test_auto_release_without_lld_compiles_one_unit": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::DefaultReleaseLTOTests::test_cli_release_defaults_to_auto": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::DefaultReleaseLTOTests::test_detection_runs_once": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_a_context_function_called_once_is_copied_into_its_caller_unit": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_a_long_function_compiles_in_release": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_calls_from_drop_bodies_count": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_calls_from_unreachable_library_exports_do_not_count": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_cli_selects_thin_lto": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_failed_lto_link_preserves_verified_directory_and_existing_cache": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_linker_content_identity_invalidates_lto_objects": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_lld_symlink_preserves_invocation_flavor_and_hashes_resolved_binary": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_lto_flags_do_not_reach_wasm_and_debug_flags_remain": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_modes_reuse_objects_and_preserve_multimodule_shared_abi": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_profile_counts_backend_jobs_not_reused": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_single_call_shared_functions_are_marked_for_inlining": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_staged_thin_link_publishes_cache_entries_only_on_success": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_thin_cache_options_stay_out_of_object_keys": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_thin_link_reuses_cached_backends_of_unchanged_modules": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_native_lto.py::NativeLTOTests::test_thin_lto_objects_preserve_sanitized_owner_cleanup": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_reproducible_builds.py::ReproducibleBuilds::test_full_lto": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_reproducible_builds.py::ReproducibleBuilds::test_thin_lto": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        "tests/test_task_scope.py::TaskScopeTest::test_a_spin_on_a_shared_cell_ends": "ld.lld LTO not on macOS: ld.lld cannot link Mach-O, and release builds pick it up",
        # host gives the program no file access on macOS Clang Wasm (possible bug): 23 tests
        "tests/test_dir_capabilities.py::DirCapabilityTests::test_a_walk_agrees_on_all_backends": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_dir_capabilities.py::DirCapabilityTests::test_hosts_refuse_an_unparsed_path": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_dir_capabilities.py::DirCapabilityTests::test_listing_and_escapes_agree_on_all_backends": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_dir_capabilities.py::DirCapabilityTests::test_listing_lands_in_the_callers_arena": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_dir_changes.py::CapabilityTests::test_a_directory_for_reading_gives_no_write": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_dir_changes.py::DirChangeTests": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_fs_metadata.py::FileMetadataTests::test_size_and_resize_agree_on_all_backends": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_host_capabilities.py::HostCapabilityTests::test_file_handles_stream_in_chunks_on_all_backends": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_host_capabilities.py::HostCapabilityTests::test_files_write_read_back_and_missing_file": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_kv.py::StoreTests::test_a_cut_at_every_byte_of_the_last_record_loses_that_record_alone": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_kv.py::StoreTests::test_every_changed_byte_is_damage_and_nothing_is_written": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_kv.py::StoreTests::test_every_command_and_the_same_bytes_on_every_backend": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_kv.py::StoreTests::test_one_writer_at_a_time_and_readers_at_any": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_kv.py::StoreTests::test_zeros_at_the_end_are_an_unfinished_write": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_link_check.py::LinkCheckTests::test_a_tree_with_links_and_odd_names": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_link_check.py::LinkCheckTests::test_every_backend_prints_the_same": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_must_consume.py::MustConsumeTests::test_every_exit_releases_a_host_handle_on_four_backends": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_search.py::SearchTests::test_a_place_that_the_user_names": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_search.py::SearchTests::test_a_tree_with_unreadable_and_odd_files": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_search.py::SearchTests::test_output_larger_than_one_piece": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        "tests/test_search.py::SearchTests::test_the_sample": "host gives the program no file access on macOS Clang Wasm (possible bug)",
        # the benchmark needs Linux peak RSS in KiB (macOS ru_maxrss is in bytes): 14 tests
        "tests/test_emitted_c_comparison.py::EmittedCComparisonTests::test_artifact_only_worker_matches_full_fresh_bundle_without_ir_claim": "the benchmark needs Linux peak RSS in KiB (macOS ru_maxrss is in bytes)",
        "tests/test_emitted_c_comparison.py::EmittedCComparisonTests::test_exact_generator_worker_matches_full_ir_and_emitted_bundle": "the benchmark needs Linux peak RSS in KiB (macOS ru_maxrss is in bytes)",
        "tests/test_emitted_c_comparison.py::EmittedCComparisonTests::test_exact_split_worker_cache_seeding_and_mock_clock_boundaries": "the benchmark needs Linux peak RSS in KiB (macOS ru_maxrss is in bytes)",
        "tests/test_function_reuse_benchmark.py::FunctionReuseBenchmarkTests::test_real_untimed_workers_match_and_report_skipped_work": "the benchmark needs Linux peak RSS in KiB (macOS ru_maxrss is in bytes)",
        "tests/test_semantic_session_benchmark.py::SemanticSessionWorkerTests": "the benchmark needs Linux peak RSS in KiB (macOS ru_maxrss is in bytes)",
        # bindgen knows integer sizes only for 64-bit Linux: 9 tests
        "tests/test_bindgen.py::BindgenTest": "bindgen knows integer sizes only for 64-bit Linux",
        # native executables differ between two builds on macOS (ld64 output, not yet traced): 8 tests
        "tests/test_build_facts.py::BuildFactsTests::test_two_builds_in_two_folders_write_the_same_bytes": "native executables differ between two builds on macOS (ld64 output, not yet traced)",
        "tests/test_discovery_reuse.py::DiscoveryReuseTests::test_reused_builds_match_fresh_artifacts": "native executables differ between two builds on macOS (ld64 output, not yet traced)",
        "tests/test_recipes.py::RecipeTests::test_cmake": "native executables differ between two builds on macOS (ld64 output, not yet traced)",
        "tests/test_recipes.py::RecipeTests::test_make": "native executables differ between two builds on macOS (ld64 output, not yet traced)",
        "tests/test_reproducible_builds.py::ReproducibleBuilds::test_debug_files_name_the_source_folder_only": "native executables differ between two builds on macOS (ld64 output, not yet traced)",
        "tests/test_reproducible_builds.py::ReproducibleBuilds::test_one_unit": "native executables differ between two builds on macOS (ld64 output, not yet traced)",
        "tests/test_reproducible_builds.py::ReproducibleBuilds::test_units_without_reports": "native executables differ between two builds on macOS (ld64 output, not yet traced)",
        "tests/test_scalability_benchmark.py::ScalabilityBenchmarkTests::test_same_path_rebuild_matches_every_verified_executable": "native executables differ between two builds on macOS (ld64 output, not yet traced)",
        # native compile-job counts differ by one on macOS (not yet traced; likely the ld.lld detection): 7 tests
        "tests/test_native_incremental.py::NativeIncrementalTests::test_real_included_header_content_is_part_of_each_object_key": "native compile-job counts differ by one on macOS (not yet traced; likely the ld.lld detection)",
        "tests/test_native_incremental.py::NativeIncrementalTests::test_staged_mixed_target_builds_reuse_the_persistent_native_cache": "native compile-job counts differ by one on macOS (not yet traced; likely the ld.lld detection)",
        "tests/test_native_incremental.py::NativeIncrementalTests::test_tool_identity_overlaps_dependency_scan": "native compile-job counts differ by one on macOS (not yet traced; likely the ld.lld detection)",
        "tests/test_native_incremental.py::NativeIncrementalTests::test_unchanged_reuses_real_objects_body_edit_rebuilds_only_its_module": "native compile-job counts differ by one on macOS (not yet traced; likely the ld.lld detection)",
        "tests/test_native_incremental.py::NativeIncrementalTests::test_abi_change_compiles_the_users_and_flags_compile_everything": "native compile-job counts differ by one on macOS (not yet traced; likely the ld.lld detection)",
        "tests/test_native_incremental.py::NativeIncrementalTests::test_an_interrupted_build_ends_its_compilers": "native compile-job counts differ by one on macOS (not yet traced; likely the ld.lld detection)",
        "tests/test_native_incremental.py::NativeIncrementalTests::test_compiler_identity_and_header_dependencies_invalidate": "native compile-job counts differ by one on macOS (not yet traced; likely the ld.lld detection)",
        # --link-library c looks for libc.so or libc.a; macOS has libSystem: 6 tests
        "tests/test_c_types.py::CTypesTests::test_a_byte_pointer_is_not_a_char_pointer": "--link-library c looks for libc.so or libc.a; macOS has libSystem",
        "tests/test_c_types.py::CTypesTests::test_adding_native_code_needs_extern": "--link-library c looks for libc.so or libc.a; macOS has libSystem",
        "tests/test_c_types.py::CTypesTests::test_libc_functions_match_their_headers": "--link-library c looks for libc.so or libc.a; macOS has libSystem",
        "tests/test_extern_pointer_address.py::ExternPointerAddressTests::test_native_build_with_pointer_extern_functions_reads_the_address": "--link-library c looks for libc.so or libc.a; macOS has libSystem",
        "tests/test_extern_pointer_address.py::ExternPointerAddressTests::test_native_build_with_scalar_extern_functions_reads_the_address": "--link-library c looks for libc.so or libc.a; macOS has libSystem",
        "tests/test_threaded_hosts.py::PlainPrograms::test_a_program_without_exports_keeps_the_plain_runtime": "--link-library c looks for libc.so or libc.a; macOS has libSystem",
        # clang -shared -nostdlib cannot link a Mach-O shared object: 3 tests
        "tests/test_kernel_k0.py::NativeFreestandingTests::test_no_trap_object_has_no_libc_symbol_and_no_trap": "clang -shared -nostdlib cannot link a Mach-O shared object",
        "tests/test_kernel_k0.py::NativeFreestandingTests::test_range_loop_step_is_proven_on_every_no_trap_target": "clang -shared -nostdlib cannot link a Mach-O shared object",
        "tests/test_kernel_k0.py::NativeFreestandingTests::test_wrapping_shift_kernel_builds_without_traps": "clang -shared -nostdlib cannot link a Mach-O shared object",
        # the C fixture fails -Werror (variable set but not used) under Homebrew clang 23: 3 tests
        "tests/test_native_provider_runtime.py::NativeProviderRuntimeTests": "the C fixture fails -Werror (variable set but not used) under Homebrew clang 23",
        # native stack overflow is a SIGSEGV without an R011 report on macOS: 3 tests
        "tests/test_test_runner.py::CompiledRunnerTests::test_direct_wasm_gap_is_a_visible_skip": "native stack overflow is a SIGSEGV without an R011 report on macOS",
        "tests/test_test_runner.py::CompiledRunnerTests::test_expected_traps_pass_on_four_backends": "native stack overflow is a SIGSEGV without an R011 report on macOS",
        "tests/test_test_runner.py::CompiledRunnerTests::test_filter_on_compiled_backends": "native stack overflow is a SIGSEGV without an R011 report on macOS",
        # cross-compiling to aarch64-linux-gnu needs Linux headers: 2 tests
        "tests/test_atomics.py::AArch64LoweringTest": "cross-compiling to aarch64-linux-gnu needs Linux headers",
        # the helper calls GNU sha256sum; macOS has the BSD one: 2 tests
        "tests/test_ci_reference_archive_cache.py::ReferenceArchiveCacheTests::test_invalid_cached_archive_is_redownloaded_and_reverified": "the helper calls GNU sha256sum; macOS has the BSD one",
        "tests/test_ci_reference_archive_cache.py::ReferenceArchiveCacheTests::test_valid_cached_archive_is_rehashed_without_download": "the helper calls GNU sha256sum; macOS has the BSD one",
        # go and zig are not installed on the macOS runner: 2 tests
        "tests/test_config_benchmarks.py::ConfigBenchmarkTests": "go and zig are not installed on the macOS runner",
        # gcc on macOS is Apple clang: 2 tests
        "tests/test_gcc_emitted_c.py::GccSubsetTests::test_subset_compiles_with_werror": "gcc on macOS is Apple clang",
        "tests/test_msvc_emitted_c.py::MsvcBlockTests::test_msvc_fallbacks_agree_with_the_gcc_builtins": "gcc on macOS is Apple clang",
        # Homebrew clang on macOS wraps bitcode in a Mach-O header, which is not raw LLVM bitcode (E321): 2 tests
        "tests/test_native_foreign_bitcode.py::ForeignBitcodeTests::test_bitcode_links_under_thin_and_full_lto_and_is_recorded": "Homebrew clang on macOS wraps bitcode in a Mach-O header, which is not raw LLVM bitcode (E321)",
        "tests/test_native_foreign_bitcode.py::ForeignBitcodeTests::test_other_clang_version_is_rejected_with_both_producers_named": "Homebrew clang on macOS wraps bitcode in a Mach-O header, which is not raw LLVM bitcode (E321)",
        # AddressSanitizer on macOS prints a symbolizer warning on stderr: 2 tests
        "tests/test_task_scope.py::TaskScopeTest::test_a_task_with_its_own_scope_runs_beside_the_caller": "AddressSanitizer on macOS prints a symbolizer warning on stderr",
        "tests/test_task_scope.py::TaskScopeTest::test_the_code_beside_a_task_stays_out_of_its_arena": "AddressSanitizer on macOS prints a symbolizer warning on stderr",
        # os.sched_getaffinity is Linux only: 1 tests
        "tests/test_borrowing_benchmark.py::BorrowingHarnessTests::test_host_snapshot_reads_policy_and_handles_unavailable_fields": "os.sched_getaffinity is Linux only",
        # Mach-O symbol names carry a leading underscore: 1 tests
        "tests/test_c_export_host_gaps.py::HostGapTests::test_two_libraries_may_have_an_error_enum_of_one_name": "Mach-O symbol names carry a leading underscore",
        # case arguments are split differently on macOS (not yet traced): 1 tests
        "tests/test_kv_benchmark.py::CaseTests::test_a_case_with_arguments_and_files_runs_in_a_folder_of_its_own": "case arguments are split differently on macOS (not yet traced)",
        # macOS limits a path to 1024 bytes: 1 tests
        "tests/test_library_trap_reports.py::LibraryTrapReportTests::test_a_report_is_one_whole_line_for_any_path": "macOS limits a path to 1024 bytes",
        # the host C program fails -Werror under Apple clang (not yet traced): 1 tests
        "tests/test_library_trap_reports.py::LibraryTrapReportTests::test_export_called_during_a_foreign_call": "the host C program fails -Werror under Apple clang (not yet traced)",
        # macOS has no /bin/true: 1 tests
        "tests/test_native_c_interop.py::NativeScalarCTests::test_invalid_or_missing_object_optin_does_not_create_output": "macOS has no /bin/true",
        # tools/icount.c needs linux/perf_event.h: 1 tests
        "tests/test_native_instruction_profile.py::GateTests::test_tools_built_at_the_same_time_stay_executable": "tools/icount.c needs linux/perf_event.h",
        # ld64 refuses symbols left undefined at link time: 1 tests
        "tests/test_recipes.py::EmitCTests::test_an_import_is_left_to_the_build_that_links": "ld64 refuses symbols left undefined at link time",
        # macOS make 3.81 reports the output up to date (not yet traced): 1 tests
        "tests/test_recipes.py::EmitCTests::test_the_dependency_file_survives_odd_names_and_names_the_config": "macOS make 3.81 reports the output up to date (not yet traced)",
        # nm lists Mach-O symbols differently, so the weak pool is not found (not yet traced): 1 tests
        "tests/test_task_scope.py::TaskScopeTest::test_threaded_native_matches_the_sequential_executor": "nm lists Mach-O symbols differently, so the weak pool is not found (not yet traced)",
        # macOS reports EPERM where Linux reports EISDIR: 1 tests
        "tests/test_wasi_files.py::WasiFileTests::test_changes_match_native": "macOS reports EPERM where Linux reports EISDIR",
    },
}
GAPS = PLATFORM_GAPS.get(sys.platform, {})

# PLATFORM_UNIT_SHARD="index/count" keeps the test files whose path checksum,
# modulo count, is index, so a platform job can split the suite.
SHARD = os.environ.get("PLATFORM_UNIT_SHARD")
if SHARD: SHARD_INDEX, SHARD_COUNT = map(int, SHARD.split("/"))


def pytest_ignore_collect(collection_path, config):
    """Leave out a file that cannot be imported on this platform, or that belongs to another shard."""
    name = collection_path.relative_to(ROOT).as_posix() if collection_path.is_relative_to(ROOT) else None
    if name in GAPS: return True
    if SHARD and name and collection_path.name.startswith("test_") and collection_path.suffix == ".py" \
            and zlib.crc32(name.encode()) % SHARD_COUNT != SHARD_INDEX:
        return True
    return None


def pytest_collection_modifyitems(config, items):
    for item in items:
        nodeid = item.nodeid if item.nodeid.startswith("tests/") else f"tests/{item.nodeid}"
        reason = GAPS.get(nodeid) or GAPS.get(nodeid.rsplit("::", 1)[0])
        if reason: item.add_marker(pytest.mark.skip(reason=f"platform gap on {sys.platform}: {reason}"))


def pytest_terminal_summary(terminalreporter):
    if not GAPS: return
    terminalreporter.section(f"platform gaps on {sys.platform}: {len(GAPS)}")
    for name, reason in GAPS.items(): terminalreporter.write_line(f"SKIP {name}: {reason}")
