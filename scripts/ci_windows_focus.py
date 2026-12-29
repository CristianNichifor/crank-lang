"""One Windows PR job. Scheduled and manual runs still exercise the full matrix."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
import zlib

from scripts import ci_platform_corpus

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'outputs/platform'
ALWAYS = {'test_windows_native_team.py', 'test_iocp_peers.py', 'test_shared_socket_peers.py',
          'test_msvc_emitted_c.py', 'test_net_batch_windows.py', 'test_windows_lto.py',
          'test_parallel_file_reads_cli.py', 'test_parallel_io_cli.py', 'test_connected_stream.py',
          'test_net_wait.py', 'test_wasm_grant_slots.py', 'test_wasm_grants_file.py',
          'test_wasm_worker_network.py', 'test_wasm_worker_io_cancel.py', 'test_c_export_errors.py'}
REQUIRED_PROBES = (
    'test_scoped_jobs_drain_cancel_and_retire_partial_startup',
    'test_two_stalls_and_one_ready_peer',
    'test_single_worker_rotates_stalled_grants',
    'test_file_and_ready_write_progress_beside_stalled_read',
    'test_alias_and_wrong_peer_are_rejected',
    'test_two_instances_cannot_consume_the_same_grant',
)
WORKER_PROBES = (
    'tests.test_wasm_worker_io_cancel.WasmWorkerCancellationTests.test_expired_file_read_preserves_sibling_result',
    'tests.test_wasm_worker_io_cancel.WasmWorkerCancellationTests.test_expired_scope_gates_both_file_reads',
    'tests.test_wasm_worker_io_cancel.WasmWorkerCancellationTests.test_cancelled_file_reads_preserve_handles_for_retry',
    'tests.test_wasm_worker_network.WasmWorkerNetworkTests.test_shared_socket_cancel_and_resume',
    'tests.test_wasm_grant_slots.SlotTests.test_two_stalls_and_one_ready_peer',
    'tests.test_wasm_grant_slots.SlotTests.test_single_worker_rotates_stalled_grants',
)
EXPORT_PROBES = (
    'tests.test_c_export_errors.WasmErrorTests.test_wasmtime',
    'tests.test_c_export_errors.WasmErrorTests.test_void_results_need_no_memory_helpers',
    'tests.test_c_export_errors.WasmErrorTests.test_node_sees_what_c_sees',
)
NATIVE_FILE_PROBES = (
    'tests.test_task_file_windows_cancel.WindowsTaskFileTests.test_interrupt_generated_read',
    'tests.test_task_file_windows_cancel.WindowsTaskFileTests.test_public_deadline_waits_without_a_wake',
    'tests.test_cancel_windows_pipe.WindowsPipeTests.test_borrowed_pipe_cancellation',
    'tests.test_cancel_windows_pipe.WindowsPipeTests.test_pending_overlapped_read',
)
ADDON_PROBES = (
    'test_host_watch.WatchTests.test_directory_and_file_changes',
    'test_file_lock.FileLockTests.test_lock_lifetime',
    'test_dir_capabilities.DirCapabilityTests.test_listing_lands_in_the_callers_arena',
    'test_dir_capabilities.DirCapabilityTests.test_hosts_refuse_an_unparsed_path',
    'test_dir_capabilities.DirCapabilityTests.test_walk_hidden_files_and_nested_directories',
    'test_worker_grant_parity.WorkerGrantParityTests.test_directory_operations_and_symlink_boundary',
    'test_worker_grant_parity.WorkerGrantParityTests.test_write_group_mutates_distinct_files_concurrently',
    'test_worker_grant_parity.WorkerGrantParityTests.test_windows_held_directory_rights_identity_and_cursor',
    'test_worker_grant_parity.WorkerGrantParityTests.test_windows_refuses_directory_grants',
    'test_worker_grant_parity.WorkerGrantParityTests.test_cross_mode_duplicate_rejects_and_closes_preopens',
    'test_worker_grant_parity.WorkerGrantParityTests.test_read_grants_refuse_directory_and_ungranted_file',
    'test_fs_metadata.FileMetadataTests.test_size_and_resize_agree_on_all_backends',
    'test_fs_metadata.FileMetadataTests.test_append_then_sync_resize_and_append',
    'test_general_file_io.GeneralFileIOTests.test_workers_write_and_sync_independent_handles',
    'test_host_capabilities.HostCapabilityTests.test_windows_wasm_directory_file_operations',
    'test_timed_copy.TimedCopyTests.test_deadline_and_replace_on_wasm',
    'test_search.SearchTests.test_the_sample',
    'test_search.SearchTests.test_max_count_resets_per_file_and_checks_the_binary_tail',
    'test_kv.StoreTests.test_every_command_and_the_same_bytes_on_every_backend',
    'test_kv.StoreTests.test_unit_tests_pass_on_every_backend',
    'test_link_check.LinkCheckTests.test_every_backend_prints_the_same',
    *(probe.removeprefix('tests.') for probe in WORKER_PROBES if '.test_wasm_worker_io_cancel.' in probe),
)
SMOKE = 'tests/pass/native-byte-equality.crk'


def changed_paths():
    # Checkout uses the PR merge result, whose first parent is the tested base.
    # windows-before-pr.yml has no merge result and names its base.
    base = os.environ.get('CRANK_CHANGE_BASE') or 'HEAD^1'

    def diff(*options):
        return subprocess.check_output(['git', 'diff', '--no-renames', *options], cwd=ROOT).decode('utf-8')

    changed = set(diff('--name-only', '-z', base, 'HEAD').split('\0')) - {''}
    if 'tests/conftest.py' in changed:
        # A removed platform exclusion makes the referenced module relevant
        # even when the file itself has not changed.
        patch = diff('--unified=0', base, 'HEAD', '--', 'tests/conftest.py')
        changed.update(re.findall(r'^[+-].*?(tests/test_[\w]+\.py)', patch, re.M))
    return changed


def select(changed, units, fixtures):
    # Keep explicit Windows coverage even for newly introduced test modules.
    names = {path.name for path in units if 'windows' in path.name or path.as_posix() in changed}
    names.update(ALWAYS)
    if any(p.startswith('tools/connected_stream/') or 'net' in p or 'socket' in p for p in changed):
        names.update({'test_net_batch.py', 'test_net_endpoints.py',
                      'test_wasm_net.py', 'test_parallel_peers.py', 'test_stream_workers.py'})
    if any(p.startswith(('runtime/c/', 'crank_lang/backends/c/')) or 'windows' in p for p in changed):
        names.update({'test_native_lto.py', 'test_native_parallel.py', 'test_native_subprocess.py',
                      'test_run_folders.py', 'test_os_host.py', 'test_task_file_scheduler.py'})
    selected = {path.as_posix() for path in units if path.name in names}
    missing = names - {path.name for path in units}
    if missing:
        raise ValueError(f'Windows test modules missing: {sorted(missing)}')
    available = {path.as_posix() for path in fixtures}
    if SMOKE not in available:
        raise ValueError('Windows smoke fixture missing')
    return sorted(selected), sorted({SMOKE} | (available & changed))


def check_units(xml):
    # pytest counts unittest subtests in totals without writing separate
    # testcase nodes. Require successful execution of the actual probe in
    # addition to pytest's exit status. This is never a full shard receipt.
    root = ET.fromstring(xml)
    if any(int(suite.attrib[key]) for suite in root.iter('testsuite') for key in ('failures', 'errors')):
        raise ValueError('Windows PR tests failed')
    passed = {case.get('name') for case in root.iter('testcase')
              if case.find('skipped') is None and case.find('error') is None and case.find('failure') is None}
    missing = set(REQUIRED_PROBES) - passed
    if missing:
        raise ValueError(f'Windows probes missing or unsuccessful: {sorted(missing)}')


def worker_probes(shard=None, probes=WORKER_PROBES):
    if shard is None:
        return probes
    if shard not in range(4):
        raise ValueError('invalid Windows unit shard')
    # Match the file partition in tests/conftest.py.
    def owner(probe):
        path = probe.rsplit('.', 2)[0].replace('.', '/') + '.py'
        return zlib.crc32(path.encode()) % 4
    return tuple(probe for probe in probes if owner(probe) == shard)


def check_workers(xml, shard=None):
    # JUnit only serializes the outer unittest, even for multiple backends.
    # Require the exact case once, with neither a skip nor an error.
    cases = {}
    for case in ET.fromstring(xml).iter('testcase'):
        name = f"{case.get('classname')}.{case.get('name')}"
        cases.setdefault(name, []).append(case)
    for probe in worker_probes(shard, WORKER_PROBES + EXPORT_PROBES + NATIVE_FILE_PROBES):
        found = cases.get(probe, [])
        if len(found) != 1 or len(found[0]):
            raise ValueError(f'Windows probe missing, duplicate or unsuccessful: {probe}')


def worker_report(xml, shard=None):
    for tool in ('node', 'clang', 'wasm-ld'):
        if not shutil.which(tool):
            raise RuntimeError(f'Windows worker checks require {tool}')
    check_workers(xml, shard)
    for probe in worker_probes(shard, WORKER_PROBES + EXPORT_PROBES):
        print(f'PASS Windows probe (Clang Wasm and Direct Wasm) {probe}', flush=True)
    for probe in worker_probes(shard, NATIVE_FILE_PROBES):
        print(f'PASS Windows native file probe {probe}', flush=True)


def addon_report():
    if not Path(os.environ['CRANK_NODE_DIR_ADDON']).is_file():
        raise RuntimeError('missing Windows Node directory adapter')
    sys.path.insert(0, str(ROOT / 'tests'))
    suite = unittest.defaultTestLoader.loadTestsFromNames(ADDON_PROBES)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful() or result.skipped or result.testsRun != len(ADDON_PROBES):
        raise RuntimeError('incomplete Windows directory adapter checks')
    for probe in ADDON_PROBES:
        print(f'PASS Windows Node directory adapter {probe}', flush=True)


def main():
    if sys.platform != 'win32':
        raise RuntimeError('Windows runner required')
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check-shard', type=int, choices=range(4))
    mode.add_argument('--addon', action='store_true')
    args = parser.parse_args()
    if args.addon:
        addon_report()
        return
    shard = args.check_shard
    junit = OUT / 'junit.xml'
    if shard is not None:
        worker_report(junit.read_bytes(), shard)
        return
    changed = changed_paths()
    units = [p.relative_to(ROOT) for p in (ROOT / 'tests').glob('test_*.py')]
    fixtures = [p.relative_to(ROOT) for p in ci_platform_corpus.files_with_tests(0, 1)]
    selected, corpus = select(changed, units, fixtures)
    OUT.mkdir(parents=True, exist_ok=True)
    plan = json.dumps(dict(scope='focused', units=selected, fixtures=corpus), indent=2)
    print(plan, flush=True)
    (OUT / 'selection.json').write_text(plan, encoding='utf-8')
    # Collect the directory so conftest can exclude whole POSIX-only modules
    # before import. A response file avoids the Windows command line limit.
    args = OUT / 'ignore.txt'
    args.write_text(''.join(f'--ignore={p.as_posix()}\n' for p in units if p.as_posix() not in selected),
                    encoding='utf-8')
    subprocess.run([sys.executable, '-m', 'pytest', '-n', 'auto', '-q', '-rfEs', '-p', 'no:cacheprovider',
                    '-o', 'faulthandler_timeout=240', f'--junitxml={junit}', f'@{args}', 'tests'],
                   cwd=ROOT, check=True)
    xml = junit.read_bytes()
    check_units(xml)
    worker_report(xml)
    with (OUT / 'focused.log').open('w', encoding='utf-8') as report:
        for path in corpus:
            for backend in ci_platform_corpus.BACKENDS:
                _, _, done, seconds = ci_platform_corpus.run(ROOT / path, backend)
                result = f'{path} [{backend}] exit {done.returncode} in {seconds:.1f} s'
                print(result, flush=True)
                print(result, done.stdout, done.stderr, file=report)
                if done.returncode:
                    raise RuntimeError(f'{result}\n{done.stdout}{done.stderr}')


if __name__ == '__main__':
    main()
