"""One Windows PR job. Scheduled and manual runs still exercise the full matrix."""
import json
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

from scripts import ci_platform_corpus

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'outputs/platform'
ALWAYS = {'test_windows_native_team.py', 'test_iocp_peers.py', 'test_shared_socket_peers.py',
          'test_msvc_emitted_c.py', 'test_net_batch_windows.py', 'test_windows_lto.py',
          'test_parallel_file_reads_cli.py', 'test_parallel_io_cli.py', 'test_connected_stream.py',
          'test_net_wait.py', 'test_wasm_grant_slots.py', 'test_wasm_grants_file.py',
          'test_wasm_worker_network.py'}
REQUIRED_PROBES = (
    'test_scoped_jobs_drain_cancel_and_retire_partial_startup',
    'test_two_stalls_and_one_ready_peer',
    'test_single_worker_rotates_stalled_grants',
    'test_file_and_ready_write_progress_beside_stalled_read',
    'test_alias_and_wrong_peer_are_rejected',
    'test_two_instances_cannot_consume_the_same_grant',
)
SMOKE = 'tests/pass/native-byte-equality.crk'


def changed_paths():
    # Checkout uses the PR merge result, whose first parent is the tested base.
    def diff(*options):
        return subprocess.check_output(['git', 'diff', '--no-renames', *options], cwd=ROOT).decode('utf-8')

    changed = set(diff('--name-only', '-z', 'HEAD^1', 'HEAD').split('\0')) - {''}
    if 'tests/conftest.py' in changed:
        # A removed platform exclusion makes the referenced module relevant
        # even when the file itself has not changed.
        patch = diff('--unified=0', 'HEAD^1', 'HEAD', '--', 'tests/conftest.py')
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


def main():
    if sys.platform != 'win32':
        raise RuntimeError('Windows runner required')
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
    junit = OUT / 'junit.xml'
    subprocess.run([sys.executable, '-m', 'pytest', '-n', 'auto', '-q', '-rfEs', '-p', 'no:cacheprovider',
                    '-o', 'faulthandler_timeout=240', f'--junitxml={junit}', f'@{args}', 'tests'],
                   cwd=ROOT, check=True)
    check_units(junit.read_text(encoding='utf-8'))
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
