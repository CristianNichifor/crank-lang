#!/usr/bin/env python3
"""Run the unit tests that every other CI job skips because it lacks their tool.

The unit jobs have no GDB and no Valgrind, need not have libssl-dev or libsqlite3-dev, and do not
build the ports of the config parser. The job `kernel reproducible C (x64)` of correctness.yml installs
the tools and runs this script. A skipped test is a failure here: a missing
tool must not turn the job green.
"""
import os
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
TESTS = (
    'test_debug_inspect.InspectTests.test_inspect_paused_frame',
    'test_debug_lines.DebugLineTests.test_a_debugger_stops_at_a_source_line',
    'test_debug_lines.DebugLineTests.test_source_names_step_and_inspect_caller',
    'test_debug_names.DebugNameTests.test_plain_gdb_shows_source_names',
    'test_debug_names.DebugNameTests.test_the_adapter_shows_values',
    'test_bench_changed.CompilerThroughputTests.test_fallback_counts_a_trivial_command_with_the_real_valgrind',
    'test_config_hashed.HashedConfigTests.test_ports_match_oracle_on_targeted_vectors',
    'test_crypto.RunTests.test_vectors_of_nist',
    'test_crypto.RunTests.test_hmac_vectors_of_rfc_4231',
    'test_crypto.RunTests.test_hkdf_vectors_of_rfc_5869',
    'test_crypto.RunTests.test_vectors_of_wycheproof',
    'test_crypto.RunTests.test_random_input_against_python',
    'test_crypto.RunTests.test_pieces_cut_at_every_position',
    'test_crypto.RunTests.test_lengths_at_and_over_the_limits',
    'test_crypto.RunTests.test_every_changed_bit_and_length_of_a_tag_is_refused',
    'test_crypto.RunTests.test_each_allocation_that_fails_gives_an_error',
    'test_crypto.RunTests.test_a_function_of_openssl_that_fails_gives_an_error',
    'test_crypto.RunTests.test_a_failure_is_remembered_and_leaves_no_part_of_a_key',
    'test_crypto.RunTests.test_a_key_is_wiped_however_it_ends',
    'test_crypto.RunTests.test_address_and_undefined_behaviour_sanitizers',
    'test_crypto.RunTests.test_the_comparison_and_the_version_are_those_of_the_library',
    'test_crypto.RunTests.test_no_configuration_file_is_read',
    'test_crypto.RunTests.test_the_declarations_match_the_headers',
    'test_crypto.RunTests.test_the_programs_of_the_page',
    'test_tls.ClientTests.test_the_tests_inside_the_client_pass',
    'test_tls.ClientTests.test_bytes_go_both_ways_in_both_versions',
    'test_tls.ClientTests.test_only_a_right_certificate_is_accepted',
    'test_tls.ClientTests.test_the_roots_are_those_of_the_program_and_no_others',
    'test_tls.ClientTests.test_a_name_that_is_no_name_never_connects',
    'test_tls.ClientTests.test_a_server_that_offers_less_is_refused',
    'test_tls.ClientTests.test_a_new_handshake_is_refused',
    'test_tls.ClientTests.test_a_cut_at_every_byte_is_an_error',
    'test_tls.ClientTests.test_single_bytes_and_changed_bytes',
    'test_tls.ClientTests.test_what_is_no_tls_is_an_error',
    'test_tls.ClientTests.test_the_time_limit_holds_against_every_kind_of_waiting',
    'test_tls.ClientTests.test_much_data_in_every_size',
    'test_tls.ClientTests.test_after_an_end_and_after_an_error',
    'test_tls.ClientTests.test_each_allocation_that_fails_gives_an_error',
    'test_tls.ClientTests.test_a_function_of_openssl_that_fails_gives_an_error',
    'test_tls.ClientTests.test_address_and_undefined_behaviour_sanitizers',
    'test_tls.ClientTests.test_the_example_fetches_a_page',
    'test_tls.ClientTests.test_the_declarations_match_the_headers',
    'test_tls.ClientTests.test_the_example_resolves_a_granted_name',
    'test_sqlite_store.SqliteStoreTests.test_check_does_not_initialize_missing_empty_or_unrelated_files',
    'test_sqlite_store.SqliteStoreTests.test_check_schema_even_when_sqlite_integrity_is_ok',
    'test_sqlite_store.SqliteStoreTests.test_check_validates_records_after_sqlite_integrity',
    'test_sqlite_store.SqliteStoreTests.test_dump_rejects_non_replayable_rows_then_recovers_after_repair',
    'test_sqlite_store.SqliteStoreTests.test_check_reports_integrity_failure_even_with_valid_entries',
    'test_sqlite_store.SqliteStoreTests.test_check_reads_committed_rows_and_reports_exclusive_lock',
    'test_sqlite_store.SqliteStoreTests.test_commands_match_table_store_and_a_byte_dict',
    'test_sqlite_store.SqliteStoreTests.test_import_csv_matches_python_rows_and_replays_across_stores',
    'test_sqlite_store.SqliteStoreTests.test_export_csv_matches_python_writer_and_round_trips_between_stores',
    'test_sqlite_store.SqliteStoreTests.test_export_csv_ranges_match_byte_order_and_scan_after_changes',
    'test_sqlite_store.SqliteStoreTests.test_export_csv_validates_only_selected_sqlite_rows',
    'test_sqlite_store.SqliteStoreTests.test_export_csv_refuses_missing_store_and_bad_arguments_without_creating_files',
    'test_sqlite_store.SqliteStoreTests.test_export_csv_reports_failure_during_a_flush_and_at_the_end',
    'test_sqlite_store.SqliteStoreTests.test_export_csv_refuses_non_importable_rows_from_external_sqlite',
    'test_sqlite_store.SqliteStoreTests.test_import_csv_limits_apply_to_decoded_bytes',
    'test_sqlite_store.SqliteStoreTests.test_import_csv_rejects_malformed_rows_and_rolls_back',
    'test_sqlite_store.SqliteStoreTests.test_import_csv_record_positions_survive_split_crlf',
    'test_sqlite_store.SqliteStoreTests.test_import_csv_rolls_back_sqlite_schema_and_failed_writes',
    'test_sqlite_store.SqliteStoreTests.test_malformed_batch_leaves_no_changes',
    'test_sqlite_store.SqliteStoreTests.test_batch_size_boundary_matches_table_store',
    'test_sqlite_store.SqliteStoreTests.test_overlong_first_batch_rolls_back_schema_and_data',
    'test_sqlite_store.SqliteStoreTests.test_failed_sqlite_write_rolls_back_preceding_changes',
    'test_sqlite_store.SqliteStoreTests.test_import_preserves_the_constraint_error_when_sqlite_already_rolled_back',
    'test_sqlite_store.SqliteStoreTests.test_busy_writer_and_busy_commit_leave_no_changes',
    'test_sqlite_store.SqliteStoreTests.test_failed_native_calls_release_allocations',
    'test_sqlite_store.SqliteStoreTests.test_native_sanitizers_on_binary_batch_and_rollback',
    'test_doc_site_index.DocSiteIndexTests.test_refresh_uses_named_columns_after_an_external_table_rebuild',
    'test_doc_site_index.DocSiteIndexTests.test_matching_header_cannot_hide_an_incompatible_pages_table',
    'test_doc_site_index.DocSiteIndexTests.test_refresh_matches_rebuild_after_edits_moves_and_deletions',
    'test_doc_site_index.DocSiteIndexTests.test_list_folder_returns_only_descendants_in_path_order_from_the_snapshot',
    'test_doc_site_index.DocSiteIndexTests.test_list_rejects_malformed_folders_and_extra_arguments',
    'test_doc_site_index.DocSiteIndexTests.test_check_reports_byte_changes_in_path_order_without_refreshing',
    'test_doc_site_index.DocSiteIndexTests.test_refresh_repairs_unreadable_metadata_without_rewriting_healthy_pages',
    'test_doc_site_index.DocSiteIndexTests.test_check_does_not_create_a_missing_index',
    'test_doc_site_index.DocSiteIndexTests.test_failed_refresh_leaves_the_previous_index_readable',
    'test_doc_site_index.DocSiteIndexTests.test_busy_commit_rolls_back_refresh_and_allows_retry',
    'test_doc_site_index.DocSiteIndexTests.test_database_argument_is_a_filesystem_path',
    'test_doc_site_index.DocSiteIndexTests.test_refuses_a_foreign_database_and_leaves_it_intact',
)


def run(names):
    """Whether every named test ran and passed."""
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromNames(names))
    for test, reason in result.skipped:
        print(f'error: {test.id()} must run here, but was skipped: {reason}', file=sys.stderr)
    return result.wasSuccessful() and not result.skipped and result.testsRun == len(names)


if __name__ == '__main__':
    # Read when the test module is imported.
    os.environ['UNIFIED_PORT_TESTS'] = '1'
    sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
    sys.exit(0 if run(TESTS) else 1)
