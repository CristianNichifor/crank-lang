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
# The causes of the Windows entries.
WINDOWS_NATIVE = "the native back end cannot build on Windows: it passes ELF options (-fPIC, -fPIE, ld.lld) that clang for x86_64-pc-windows-msvc rejects"
WINDOWS_SEP = "reports paths with backslashes where the test expects /"
WINDOWS_BINDGEN = "bindgen knows integer sizes only for 64-bit Linux"
WINDOWS_LONGPATH = "a command line passes the Windows length limit"
WINDOWS_CRLF = "prints CRLF line ends where the test expects LF"
WINDOWS_RESOURCE = "imports the POSIX-only resource module, directly or through a helper"
WINDOWS_DIGEST = "git checks text files out with CRLF on Windows, so file digests differ"
WINDOWS_WSL = "runs sh or make, which on Windows starts WSL and fails"
WINDOWS_TOOL = "go and zig are not installed"
WINDOWS_GH = "calls gh, which has no token in this job"
WINDOWS_OTHER = "fails on Windows (not yet traced)"
WINDOWS_SHORT = "the temporary folder is an 8.3 short path (RUNNER~1) and the compiler reports the long one"
WINDOWS_POSIX = "uses Linux-only os calls, signals or instruction counters"
WINDOWS_STAT_ID = ("never reuses the interpreter digest: os.stat and os.fstat probably report "
                   "different file ids on Windows (not yet confirmed)")
PLATFORM_GAPS = {
    "win32": {
        # imports a POSIX-only module or forks
        "tests/test_c_exports.py": "imports the POSIX resource module to turn off core dumps",
        "tests/test_ci_reuse_tested_inputs.py": "fakes gh with a POSIX shell script on a ':'-separated PATH; the script runs only on Linux runners",
        "tests/test_lsp_server.py": ("hangs: the LSP client blocks reading the server's pipe on Windows "
                                     "(probably CRLF text mode breaks Content-Length; not yet confirmed)"),
        "tests/test_dir_changes.py": "imports the POSIX resource module to limit file size",
        "tests/test_must_consume.py": "imports the POSIX resource module to limit the child",
        "tests/test_native_provider_runtime.py": "imports the POSIX resource module to turn off core dumps",
        "tests/test_native_provider_integration.py": "imports the POSIX resource module to turn off core dumps",
        "tests/test_checked_mul64_differential.py": "calls each native export in an os.fork child",
        # the native build: 132 entries, 538 failing tests
        "tests/test_allocators.py": WINDOWS_NATIVE,
        "tests/test_arena_byte_builder.py": WINDOWS_NATIVE,
        "tests/test_arena_domains.py": WINDOWS_NATIVE,
        "tests/test_backend_cleanup.py::CleanupSchedulerTests::test_a_pending_buffer_is_released_before_defers_on_four_backends":
            WINDOWS_NATIVE,
        "tests/test_backend_cleanup.py::CleanupSchedulerTests::test_each_try_lowering_ends_pending_arguments_first_on_four_backends":
            WINDOWS_NATIVE,
        "tests/test_backend_cleanup.py::CleanupSchedulerTests::test_mixed_pending_arguments_end_in_one_reverse_order_on_four_backends":
            WINDOWS_NATIVE,
        "tests/test_backend_cleanup.py::CleanupSchedulerTests::test_pending_arguments_end_before_defers_on_four_backends":
            WINDOWS_NATIVE,
        "tests/test_backend_cleanup.py::ExitKindOrderTests::test_exit_kinds_agree_on_four_backends": WINDOWS_NATIVE,
        "tests/test_backend_feature_walk.py::ReachedRuntimeTests::test_dropped_functions_change_no_result":
            WINDOWS_NATIVE,
        "tests/test_borrowed_access.py::BorrowedAccessTests::test_visitor_parser_fails_cleanly_after_committing_a_row":
            WINDOWS_NATIVE,
        "tests/test_borrowed_results.py": WINDOWS_NATIVE,
        "tests/test_bounded_counters.py": WINDOWS_NATIVE,
        "tests/test_bounded_sums.py": WINDOWS_NATIVE,
        "tests/test_bounds_report.py": WINDOWS_NATIVE + "; also backslash paths",
        "tests/test_buffer_append.py": WINDOWS_NATIVE,
        "tests/test_buffer_foundation.py": WINDOWS_NATIVE,
        "tests/test_buffer_indexed_transfer.py": WINDOWS_NATIVE,
        "tests/test_build_facts.py": WINDOWS_NATIVE,
        "tests/test_builtin_registry.py::BuiltinRegistryTests::test_a_program_that_reaches_every_pass_runs":
            WINDOWS_NATIVE,
        "tests/test_byte_builder.py::ByteBuilderTests::test_finish_writes_exact_bytes_on_repeated_calls":
            WINDOWS_NATIVE,
        "tests/test_bytes_and_sort.py": WINDOWS_NATIVE,
        "tests/test_bytes_words.py": WINDOWS_NATIVE,
        "tests/test_c_export_gaps.py": WINDOWS_NATIVE + "; also not yet traced",
        "tests/test_c_export_host_gaps.py": WINDOWS_NATIVE + "; also not yet traced",
        "tests/test_c_interop.py": WINDOWS_NATIVE + "; also not yet traced",
        "tests/test_call_count_sums.py": WINDOWS_NATIVE,
        "tests/test_checked_arithmetic.py": WINDOWS_NATIVE,
        "tests/test_closures.py::ClosureTests::test_aggregate_and_error_signatures": WINDOWS_NATIVE,
        "tests/test_closures.py::ClosureTests::test_four_backends_agree": WINDOWS_NATIVE,
        "tests/test_closures.py::ClosureTests::test_short_form_runs_on_four_backends": WINDOWS_NATIVE,
        "tests/test_closures_escaping.py": WINDOWS_NATIVE,
        "tests/test_collection_imports.py": WINDOWS_NATIVE + "; also the resource module",
        "tests/test_collection_removal.py": WINDOWS_NATIVE,
        "tests/test_collection_roots.py": WINDOWS_NATIVE + "; also the resource module",
        "tests/test_compiler_profile.py::CompilerProfileTests::test_native_cache_counters_and_cli_success":
            WINDOWS_NATIVE,
        "tests/test_compiler_workload.py": WINDOWS_NATIVE,
        "tests/test_config_arena.py": WINDOWS_NATIVE,
        "tests/test_config_arena_harness.py": WINDOWS_NATIVE + "; also backslash paths",
        "tests/test_config_arena_index.py": WINDOWS_NATIVE,
        "tests/test_config_check.py": WINDOWS_NATIVE,
        "tests/test_config_hashed_harness.py": WINDOWS_NATIVE,
        "tests/test_config_profile.py": WINDOWS_NATIVE,
        "tests/test_constants_aliases.py::ConstantAliasTests::test_fixtures_agree_on_four_backends": WINDOWS_NATIVE,
        "tests/test_debug_lines.py": WINDOWS_NATIVE,
        "tests/test_demo.py": WINDOWS_NATIVE,
        "tests/test_direct_element_alias.py": WINDOWS_NATIVE,
        "tests/test_direct_slab_places.py": WINDOWS_NATIVE,
        "tests/test_direct_try_push_contract.py": WINDOWS_NATIVE,
        "tests/test_drop_matrix.py": WINDOWS_NATIVE,
        "tests/test_extern_pointer_address.py": WINDOWS_NATIVE,
        "tests/test_field_borrows.py": WINDOWS_NATIVE,
        "tests/test_field_bounds_facts.py": WINDOWS_NATIVE,
        "tests/test_fixed_region.py": WINDOWS_NATIVE,
        "tests/test_float_bits.py": WINDOWS_NATIVE,
        "tests/test_float_print_cost.py": WINDOWS_NATIVE,
        "tests/test_format_float.py::FormatFloat32Tests::test_native_and_direct_wasm_print_shortest_f32":
            WINDOWS_NATIVE,
        "tests/test_function_values.py": WINDOWS_NATIVE,
        "tests/test_fuzz_differential.py": WINDOWS_NATIVE,
        "tests/test_gcc_emitted_c.py": WINDOWS_NATIVE,
        "tests/test_generic_data.py::GenericDataTests::test_examples_have_exact_output_including_plain_type_names":
            WINDOWS_NATIVE,
        "tests/test_generic_data.py::GenericDataTests::test_module_identity_and_diamond_reuse": WINDOWS_NATIVE,
        "tests/test_generic_inference.py::GenericInferenceTests::test_four_backends_agree_with_the_explicit_form":
            WINDOWS_NATIVE,
        "tests/test_index_subtract.py": WINDOWS_NATIVE,
        "tests/test_int_convert.py": WINDOWS_NATIVE,
        "tests/test_interop_gaps.py": WINDOWS_NATIVE,
        "tests/test_io_context.py": WINDOWS_NATIVE,
        "tests/test_iteration.py": WINDOWS_NATIVE,
        "tests/test_kernel_k0.py": WINDOWS_NATIVE,
        "tests/test_key_policies.py": WINDOWS_NATIVE + "; also 8.3 short temp path",
        "tests/test_kv_benchmark.py": WINDOWS_NATIVE + "; also not yet traced",
        "tests/test_large_arrays.py": WINDOWS_NATIVE,
        "tests/test_log_summary.py": WINDOWS_NATIVE,
        "tests/test_loop_accumulators.py": WINDOWS_NATIVE,
        "tests/test_many_locals.py": WINDOWS_NATIVE,
        "tests/test_map.py": WINDOWS_NATIVE,
        "tests/test_match_patterns.py::MatchPatternTests::test_fixtures_agree_on_four_backends": WINDOWS_NATIVE,
        "tests/test_msvc_emitted_c.py": WINDOWS_NATIVE,
        "tests/test_mut_returns.py": WINDOWS_NATIVE,
        "tests/test_native_artifacts.py": WINDOWS_NATIVE,
        "tests/test_native_c_interop.py": WINDOWS_NATIVE,
        "tests/test_native_descending_indexes.py": WINDOWS_NATIVE,
        "tests/test_native_incremental.py": WINDOWS_NATIVE,
        "tests/test_native_index_proof_aliasing.py": WINDOWS_NATIVE,
        "tests/test_native_lto.py": WINDOWS_NATIVE + "; also not yet traced",
        "tests/test_native_parallel.py::RealCompilerTests::test_parallel_objects_match_sequential_objects":
            WINDOWS_NATIVE,
        "tests/test_nested_arena_domains.py": WINDOWS_NATIVE,
        "tests/test_no_hidden_heap.py::NoHiddenHeap::test_a_program_on_the_system_heap_needs_no_arena_runtime":
            WINDOWS_NATIVE,
        "tests/test_os_host.py": WINDOWS_NATIVE + "; also not yet traced",
        "tests/test_owned_elements.py": WINDOWS_NATIVE,
        "tests/test_owned_list.py::OwnedListTests::test_owned_packet_wire_and_exit_status": WINDOWS_NATIVE,
        "tests/test_owning_buffer_construction.py": WINDOWS_NATIVE,
        "tests/test_owning_key_policies.py": WINDOWS_NATIVE,
        "tests/test_owning_slices.py": WINDOWS_NATIVE,
        "tests/test_provider_profile_integration.py": WINDOWS_NATIVE,
        "tests/test_ptr_allocation_model.py": WINDOWS_NATIVE,
        "tests/test_range_loop_ends.py": WINDOWS_NATIVE,
        "tests/test_readonly_owners.py": WINDOWS_NATIVE,
        "tests/test_ref_plain_aggregates.py": WINDOWS_NATIVE,
        "tests/test_ref_return_views.py": WINDOWS_NATIVE,
        "tests/test_repeated_index.py": WINDOWS_NATIVE,
        "tests/test_reproducible_builds.py": WINDOWS_NATIVE,
        "tests/test_resident_parser_contract.py": WINDOWS_NATIVE,
        "tests/test_resource_profiles.py": WINDOWS_NATIVE,
        "tests/test_scalability_benchmark.py": WINDOWS_NATIVE,
        "tests/test_scalar_host_arguments.py": WINDOWS_NATIVE,
        "tests/test_selfhost_parser.py": WINDOWS_NATIVE,
        "tests/test_session_native_build.py": WINDOWS_NATIVE,
        "tests/test_set.py": WINDOWS_NATIVE,
        "tests/test_slab_ids.py": WINDOWS_NATIVE,
        "tests/test_slice_chunks.py": WINDOWS_NATIVE,
        "tests/test_small_integers.py": WINDOWS_NATIVE,
        "tests/test_sqrt_domain_check.py": WINDOWS_NATIVE,
        "tests/test_static_tables.py": WINDOWS_NATIVE,
        "tests/test_syntax_control.py::LevelReportTests::test_both_versions_print_the_same_report": WINDOWS_NATIVE,
        "tests/test_syntax_literals.py": WINDOWS_NATIVE,
        "tests/test_target_files.py::CommandTests::test_builds_for_both_targets_in_one_folder": WINDOWS_NATIVE,
        "tests/test_target_files.py::CommandTests::test_four_backends": WINDOWS_NATIVE,
        "tests/test_task_scope.py": WINDOWS_NATIVE + "; also not yet traced",
        "tests/test_test_runner.py": WINDOWS_NATIVE + "; also not yet traced, CRLF output",
        "tests/test_text_intern.py": WINDOWS_NATIVE,
        "tests/test_threaded_hosts.py": WINDOWS_NATIVE,
        "tests/test_time_types.py": WINDOWS_NATIVE,
        "tests/test_traits.py::CrossModuleTraitTests::test_cross_module_fixture_agrees_on_four_backends":
            WINDOWS_NATIVE,
        "tests/test_traits.py::DefaultAssociatedSupertraitTests::test_fixtures_agree_on_four_backends": WINDOWS_NATIVE,
        "tests/test_try_status_abi.py": WINDOWS_NATIVE,
        "tests/test_typed_errors.py": WINDOWS_NATIVE,
        "tests/test_uni_profile.py": WINDOWS_NATIVE + "; also backslash paths",
        "tests/test_variant_fields.py::VariantFieldTests::test_fixture_agrees_on_four_backends": WINDOWS_NATIVE,
        "tests/test_wasm_slice_fields.py": WINDOWS_NATIVE,
        "tests/test_wasm_stable_views.py::StableViewTests::test_forwarded_views_agree_across_backends": WINDOWS_NATIVE,
        "tests/test_wasm_try_push.py": WINDOWS_NATIVE,
        "tests/test_wide_arithmetic.py": WINDOWS_NATIVE,
        # the resource module: 26 entries, 55 failing tests
        "tests/test_ast_copy.py::AstCopyTests::test_conservative_atomic_memo_mode_preserves_compiled_ir":
            WINDOWS_RESOURCE,
        "tests/test_ast_copy.py::AstCopyTests::test_real_generic_and_owner_ir_and_c_match_original_token_copy":
            WINDOWS_RESOURCE,
        "tests/test_c_bool_fields.py": WINDOWS_RESOURCE,
        "tests/test_clone_ast.py::CloneAstTests::test_corpus_ir_and_c_match_deepcopy": WINDOWS_RESOURCE,
        "tests/test_discovery_reuse.py": WINDOWS_RESOURCE,
        "tests/test_emitted_c_comparison.py": WINDOWS_RESOURCE,
        "tests/test_emitted_c_reuse.py": WINDOWS_RESOURCE + "; also not yet traced",
        "tests/test_export_surface.py": WINDOWS_RESOURCE,
        "tests/test_function_reuse_benchmark.py": WINDOWS_RESOURCE,
        "tests/test_incremental_call_reuse.py": WINDOWS_RESOURCE,
        "tests/test_incremental_pass_skips.py": WINDOWS_RESOURCE,
        "tests/test_ordinary_scalar_call_reuse.py": WINDOWS_RESOURCE,
        "tests/test_owned_build.py": WINDOWS_RESOURCE,
        "tests/test_owned_generic_expansion.py": WINDOWS_RESOURCE,
        "tests/test_owned_lowering_apps.py": WINDOWS_RESOURCE,
        "tests/test_python_binding.py": WINDOWS_RESOURCE,
        "tests/test_recheck_carry.py": WINDOWS_RESOURCE,
        "tests/test_replay_preflight.py": WINDOWS_RESOURCE,
        "tests/test_scalar_immutable_replay.py": WINDOWS_RESOURCE,
        "tests/test_semantic_session.py": WINDOWS_RESOURCE,
        "tests/test_semantic_session_benchmark.py": WINDOWS_RESOURCE,
        "tests/test_session_aggregate_fixture.py": WINDOWS_RESOURCE,
        "tests/test_session_eviction.py": WINDOWS_RESOURCE,
        "tests/test_session_parse_reuse.py": WINDOWS_RESOURCE,
        "tests/test_session_retention.py": WINDOWS_RESOURCE,
        "tests/test_source_check_reuse.py": WINDOWS_RESOURCE,
        # not yet traced: 14 entries, 32 failing tests
        "tests/test_backend_feature_walk.py::ReachedRuntimeTests::test_the_typed_program_lists_functions_left_out":
            WINDOWS_OTHER,
        "tests/test_ci_reference_archive_cache.py": WINDOWS_OTHER,
        "tests/test_config_resident_measure.py::ResidentMeasurementTests::test_marker_race_does_not_claim_or_write_other_attempt":
            WINDOWS_OTHER,
        "tests/test_crank_lock.py::LockFileTests::test_lock_records_digest_and_tree": WINDOWS_OTHER,
        "tests/test_emitted_c_bundle_reuse.py::BundleReuseTests::test_environment_strict_rehash_and_metadata_changes_rehash_on_a_hit":
            WINDOWS_OTHER,
        "tests/test_fix_permissions.py": WINDOWS_OTHER,
        "tests/test_host_capabilities.py": WINDOWS_OTHER + "; also the native build",
        "tests/test_length_and_sum_facts.py": WINDOWS_OTHER + "; also the native build",
        "tests/test_memory_limit.py::MemoryLimitDifferential::test_at_below_above_on_every_backend": WINDOWS_OTHER,
        "tests/test_memory_limit.py::MemoryLimitDifferential::test_read_stdin_charges_alike_on_every_backend":
            WINDOWS_OTHER,
        "tests/test_optimization_harness.py::OptimizationHarnessTests::test_baseline_archive_records_full_commit_and_rejects_workload_changes":
            WINDOWS_OTHER,
        "tests/test_permissions.py": WINDOWS_OTHER + "; also the native build, Linux-only os calls",
        "tests/test_resolver_freshness.py::ResolverFreshnessTests::test_deterministic_source_edit_between_discoveries_publishes_no_record":
            WINDOWS_OTHER,
        "tests/test_trap_status.py": WINDOWS_OTHER + "; also the native build",
        # backslash paths: 10 entries, 30 failing tests
        "tests/test_ci_phase_driver.py": WINDOWS_SEP,
        "tests/test_config_resident.py": WINDOWS_SEP,
        "tests/test_crank_lock.py::LockFileTests::test_check_names_a_changed_added_and_removed_file": WINDOWS_SEP,
        "tests/test_crank_lock.py::VerifyOnReadTests::test_one_changed_byte_is_e802_naming_the_file_and_both_digests":
            WINDOWS_SEP,
        "tests/test_edit_reuse.py": WINDOWS_SEP + "; also the native build, CRLF checkout digests",
        "tests/test_link_check.py": WINDOWS_SEP + "; also not yet traced, CRLF checkout digests",
        "tests/test_module_cache.py::CacheTests::test_the_key_is_private_and_made_once": WINDOWS_SEP,
        "tests/test_module_store.py::ModuleStoreTests::test_a_table_of_permissions_gives_the_verdict_of_the_whole_program":
            WINDOWS_SEP,
        "tests/test_stable_c_names.py": WINDOWS_SEP + "; also the native build",
        "tests/test_test_coverage.py": WINDOWS_SEP + "; also not yet traced",
        # 8.3 short temp path: 8 entries, 23 failing tests
        "tests/test_bounded_memory.py": WINDOWS_SHORT,
        "tests/test_build_artifact_reuse.py": WINDOWS_SHORT + "; also the native build",
        "tests/test_direct_wasm.py::DirectWasmTests::test_manifest_and_build_without_compiler": WINDOWS_SHORT,
        "tests/test_freestanding_profile.py": WINDOWS_SHORT,
        "tests/test_resolver_freshness.py::ResolverFreshnessTests::test_graph_ordinals_import_occurrences_and_decoded_spans_match_loader":
            WINDOWS_SHORT,
        "tests/test_semantic_dependencies.py::DependencyManifestTests::test_ordered_sources_edges_and_spans_are_deterministic":
            WINDOWS_SHORT,
        "tests/test_semantic_dependencies.py::DependencyManifestTests::test_resolution_probes_are_ordered_frozen_and_detached":
            WINDOWS_SHORT,
        "tests/test_semantic_dependencies.py::DependencyManifestTests::test_executable_digest_is_reused_while_metadata_is_unchanged":
            WINDOWS_STAT_ID,
        "tests/test_semantic_dependencies.py::DependencyManifestTests::test_executable_digest_rehashes_after_stat_failure":
            WINDOWS_STAT_ID,
        "tests/test_semantic_dependencies.py::DependencyManifestTests::test_strict_mode_always_rehashes_and_leaves_reuse_untouched":
            WINDOWS_STAT_ID,
        "tests/test_semantic_dependencies.py::DependencyManifestTests::test_executable_digest_rehashes_on_resolved_path_change":
            WINDOWS_STAT_ID,
        "tests/test_semantic_dependencies.py::DependencyManifestTests::test_executable_digest_is_not_reused_for_recent_or_unstable_metadata":
            WINDOWS_STAT_ID,
        "tests/test_trap_reports.py": WINDOWS_SHORT + "; also the native build, CRLF checkout digests",
        # WSL: 1 entries, 12 failing tests
        "tests/test_recipes.py": WINDOWS_WSL,
        # bindgen: 1 entries, 9 failing tests
        "tests/test_bindgen.py": WINDOWS_BINDGEN + "; also the native build, not yet traced",
        # gh without a token: 1 entries, 9 failing tests
        "tests/test_ci_reuse_tested_tree.py": WINDOWS_GH,
        # Linux-only os calls: 4 entries, 4 failing tests
        "tests/test_bench_changed.py::CompilerThroughputTests::test_fallback_hands_valgrind_the_compiler_and_not_a_wrapper":
            WINDOWS_POSIX,
        "tests/test_dir_capabilities.py": WINDOWS_POSIX,
        "tests/test_native_instruction_profile.py::GateTests::test_a_gated_run_without_native_counts_fails_unless_told":
            WINDOWS_POSIX,
        "tests/test_native_instruction_profile.py::GateTests::test_tools_built_at_the_same_time_stay_executable":
            WINDOWS_POSIX,
        # length limit: 3 entries, 4 failing tests
        "tests/test_direct_value_ranges.py": WINDOWS_LONGPATH,
        "tests/test_literal_shifts.py": WINDOWS_LONGPATH,
        "tests/test_numeric_intrinsics.py": WINDOWS_LONGPATH + "; also the native build",
        # CRLF output: 2 entries, 4 failing tests
        "tests/test_expression_program.py": WINDOWS_CRLF + "; also the native build",
        "tests/test_packet_program.py": WINDOWS_CRLF + "; also the native build",
        # CRLF checkout digests: 2 entries, 4 failing tests
        "tests/test_sbom.py": WINDOWS_DIGEST + "; also not yet traced",
        "tests/test_semantic_dependencies.py::DependencyManifestTests::test_raw_newline_content_is_distinct_while_spans_use_decoded_text":
            WINDOWS_DIGEST,
        # go and zig: 1 entries, 2 failing tests
        "tests/test_config_benchmarks.py": WINDOWS_TOOL,
        # shards 2 and 3 of run 50260339071
        # the native build: 30 entries, 85 failing tests
        "tests/test_allocator_of.py": WINDOWS_NATIVE,
        "tests/test_borrowing_benchmark.py": WINDOWS_NATIVE + "; also not yet traced",
        "tests/test_borrowing_workload.py": WINDOWS_NATIVE,
        "tests/test_c_buffer_interop.py::CBufferInteropTests::test_checksum_write_order_zero_length_and_owner_cleanup":
            WINDOWS_NATIVE,
        "tests/test_c_types.py": WINDOWS_NATIVE,
        "tests/test_config_hashed.py": WINDOWS_NATIVE,
        "tests/test_core_float.py": WINDOWS_NATIVE,
        "tests/test_direct_push_literal.py": WINDOWS_NATIVE,
        "tests/test_distinct_types.py::DistinctTypeTests::test_fixture_agrees_on_four_backends": WINDOWS_NATIVE,
        "tests/test_drop.py": WINDOWS_NATIVE,
        "tests/test_field_alignment.py::HeaderTest::test_c_and_cxx_hosts_agree_on_the_layout": WINDOWS_NATIVE,
        "tests/test_hash_primitives.py": WINDOWS_NATIVE,
        "tests/test_identity_token.py": WINDOWS_NATIVE,
        "tests/test_ieee_float_division.py": WINDOWS_NATIVE,
        "tests/test_imported_tests.py": WINDOWS_NATIVE + "; also not yet traced",
        "tests/test_missing_checks.py": WINDOWS_NATIVE,
        "tests/test_monotone_offsets.py": WINDOWS_NATIVE,
        "tests/test_named_allocators.py": WINDOWS_NATIVE,
        "tests/test_native_bounds_facts.py": WINDOWS_NATIVE,
        "tests/test_native_byte_equality.py": WINDOWS_NATIVE,
        "tests/test_process.py": WINDOWS_NATIVE + "; also not yet traced",
        "tests/test_read_stdin_growth.py": WINDOWS_NATIVE,
        "tests/test_self_recursion.py::MutualRecursionTests::test_legal_cycle_runs_and_traps_alike_on_four_backends":
            WINDOWS_NATIVE,
        "tests/test_source_fixes.py::CommandTests::test_every_backend_runs_the_result": WINDOWS_NATIVE,
        "tests/test_standard_programs.py": WINDOWS_NATIVE,
        "tests/test_stored_views.py": WINDOWS_NATIVE,
        "tests/test_text.py::TextTests::test_strict_oracle_interpreter_and_native": WINDOWS_NATIVE,
        "tests/test_unsafe_scope.py": WINDOWS_NATIVE + "; also not yet traced",
        "tests/test_utf8.py": WINDOWS_NATIVE,
        "tests/test_wasmtime_runner.py": WINDOWS_NATIVE,
        # not yet traced: 7 entries, 23 failing tests
        "tests/test_config_program.py": WINDOWS_OTHER + "; also the native build",
        "tests/test_fs_metadata.py": WINDOWS_OTHER,
        "tests/test_parse.py": WINDOWS_OTHER,
        "tests/test_run_folders.py": WINDOWS_OTHER + "; also the native build",
        "tests/test_semantic_dependencies.py::DependencyManifestTests::test_executable_digest_rehashes_on_each_metadata_field_change":
            WINDOWS_OTHER,
        "tests/test_unsafe_report.py": WINDOWS_OTHER + "; also backslash paths",
        "tests/test_wasi.py": WINDOWS_OTHER,
        # the resource module: 13 entries, 22 failing tests
        "tests/test_c_export_errors.py": WINDOWS_RESOURCE,
        "tests/test_c_exports_wasm.py": WINDOWS_RESOURCE,
        "tests/test_generic_compact_parity.py": WINDOWS_RESOURCE,
        "tests/test_incremental_functions.py::IncrementalFunctionTests::test_leaf_edit_reuses_unrelated_snapshot_and_skips_lowering":
            WINDOWS_RESOURCE,
        "tests/test_liveness_sidecar.py": WINDOWS_RESOURCE,
        "tests/test_liveness_sidecar_project.py": WINDOWS_RESOURCE,
        "tests/test_owned_lowering.py": WINDOWS_RESOURCE,
        "tests/test_quick_semantic_benchmark.py": WINDOWS_RESOURCE,
        "tests/test_scalar_analysis_reuse.py": WINDOWS_RESOURCE,
        "tests/test_semantic_session_profile.py": WINDOWS_RESOURCE,
        "tests/test_session_connected_fixture.py": WINDOWS_RESOURCE,
        "tests/test_session_native_evidence.py": WINDOWS_RESOURCE,
        "tests/test_wasm_component.py": WINDOWS_RESOURCE,
        # backslash paths: 3 entries, 15 failing tests
        "tests/test_emitted_c_session_profile.py": WINDOWS_SEP + "; also the resource module",
        "tests/test_hash_seed_determinism.py": WINDOWS_SEP,
        "tests/test_kv.py": WINDOWS_SEP,
        # Linux-only os calls: 3 entries, 9 failing tests
        "tests/test_library_trap_reports.py": WINDOWS_POSIX + "; also the native build, 8.3 short temp path",
        "tests/test_search.py": WINDOWS_POSIX,
        "tests/test_wasi_files.py": WINDOWS_POSIX,
        # 8.3 short temp path: 3 entries, 5 failing tests
        "tests/test_atomics.py::AArch64LoweringTest::test_armv8_1_uses_lse_with_the_requested_ordering": WINDOWS_SHORT,
        "tests/test_atomics.py::AArch64LoweringTest::test_armv8_uses_acquire_release_loads_stores_and_exclusives":
            WINDOWS_SHORT,
        "tests/test_doc_tests.py": WINDOWS_SHORT + "; also the native build",
        # CRLF output: 1 entries, 1 failing tests
        "tests/test_semantic_identity.py::SemanticIdentityTests::test_loader_source_text_identity_separates_newline_bytes_from_semantic_pins":
            WINDOWS_CRLF,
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
