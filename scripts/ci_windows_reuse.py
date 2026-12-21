#!/usr/bin/env python3
"""Offline shadow comparison of complete Windows platform run evidence.

Use only authenticated Actions metadata and job-scoped receipts. The verdict
is diagnostic and cannot control a workflow job.
"""
import hashlib
import io
import json
import zipfile
import re
import subprocess
import xml.etree.ElementTree as ET

WORKFLOW = '.github/workflows/platforms-windows.yml'
JOBS = {f'units {shard}/4 (windows-latest)': 'Unit tests' for shard in range(4)}
JOBS['corpus (windows-latest)'] = 'crank test over the pass corpus'
TOOLS = {'image_os', 'image_version', 'runner_arch', 'windows_version',
         'python', 'node', 'clang', 'wasm_ld', 'lld_link', 'git', 'bash',
         'pip_freeze', 'environment_digest', 'checkout_digest'}
EXECUTABLES = {'python', 'node', 'clang', 'wasm_ld', 'lld_link', 'git', 'bash'}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def git_object(commit, suffix):
    require(isinstance(commit, str) and re.fullmatch(r'[0-9a-f]{40}', commit), 'invalid commit')
    return subprocess.check_output(['git', 'rev-parse', '--verify', commit + suffix],
                                   text=True, timeout=30).strip()


def check_run(run, repository_id, *, audit_only=False):
    require(run['repository']['id'] == repository_id == run['head_repository']['id'], 'repository differs')
    require(run['path'] == WORKFLOW, 'workflow differs')
    require(run['run_attempt'] == 1, 'reruns require new tests')
    # Full matrix reports on the new triggers are available for inspection.
    # Neither the comparison nor the receipt builder opts into these events.
    require((audit_only and run['event'] in ('schedule', 'workflow_dispatch')) or
            run['event'] == 'pull_request' or
            (run['event'] == 'push' and run['head_branch'] == 'dev'), 'unsupported event')


def checked_tree(run, commit, trusted_commit):
    if run['event'] == 'push':
        require(commit == run['head_sha'], 'push did not test its head')
    else:
        require(git_object(commit, '^2') == run['head_sha'], 'PR checkout parent differs')
    tree = git_object(commit, '^{tree}')
    require(tree == git_object(run['head_sha'], '^{tree}'), 'head and tested tree differ')
    require(git_object(commit, ':' + WORKFLOW) == git_object(trusted_commit, ':' + WORKFLOW),
            'workflow differs from trusted revision')
    return tree


def check_tools(tools):
    require(set(tools) == TOOLS and all(isinstance(value, str) and value.strip()
                                        for value in tools.values()), 'incomplete tool evidence')
    require(tools['runner_arch'] == 'X64', 'runner architecture differs')
    for key in ('checkout_digest', 'environment_digest', 'pip_freeze'):
        require(re.fullmatch(r'[0-9a-f]{64}', tools[key]), f'invalid {key}')
    for key in EXECUTABLES:
        require(re.fullmatch(r'[0-9a-f]{64} [0-9a-f]{64}', tools[key]), f'invalid {key} fingerprint')


def check_report(name, report):
    if name.startswith('units '):
        root = ET.fromstring(report)
        suites = [root] if root.tag == 'testsuite' else list(root.findall('testsuite'))
        require(suites, 'missing JUnit report suites')
        for suite in suites:
            declared = int(suite.attrib['tests'])
            recorded = len(suite.findall('testcase'))
            require(declared == recorded,
                    f'JUnit report declares {declared} tests but lists {recorded} cases')
            require(int(suite.attrib['failures']) == 0 and int(suite.attrib['errors']) == 0,
                    'failed JUnit report')
            require(int(suite.get('skipped', 0)) == len(suite.findall('testcase/skipped')),
                    'JUnit report skip count differs')
        cases = [case for suite in suites for case in suite.findall('testcase')]
        require(any(case.find('skipped') is None for case in cases) and
                all(case.find('failure') is None and case.find('error') is None for case in cases),
                'no successful unit test or failed report')
    else:
        lines = report.strip().splitlines()
        require(len(lines) >= 3, 'incomplete or failed corpus report')
        plan = re.fullmatch(r'(\d+) files with tests on win32; backends: interpreter, native, wasm, direct-wasm', lines[0])
        complete = re.fullmatch(r'(\d+) of (\d+) runs passed; (\d+) file runs skipped by named backend gaps', lines[-1])
        require(plan and complete, 'incomplete or failed corpus report')
        files = int(plan[1])
        require(files > 0 and tuple(map(int, complete.groups())) == (files * 4, files * 4, 0),
                'corpus totals differ')
        pairs = [re.fullmatch(r'ok\s+(\S.*) \[(interpreter|native|wasm|direct-wasm)\]\s+\d+\.\d+ s', line)
                 for line in lines[1:-1]]
        require(len(pairs) == files * 4 and all(pairs), 'missing corpus results')
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            paths = [pair[1] for pair in pairs if pair[2] == backend]
            require(len(set(paths)) == len(paths) == files, 'duplicate or missing corpus results')
        require({pair[1] for pair in pairs} == {pair[1] for pair in pairs if pair[2] == 'interpreter'},
                'corpus backends tested different files')


def artifact_name(run, name):
    part = 'units-' + name.split()[1].split('/')[0] if name.startswith('units ') else 'corpus-0'
    return f"platform-{part}-windows-{run['id']}-1"


def check_archive(run, job, artifact, archive, repository_id, *, audit_only=False):
    check_run(run, repository_id, audit_only=audit_only)
    name = job['name']
    require(name in JOBS and job['run_id'] == run['id'] and job['run_attempt'] == 1, 'job differs')
    expected = artifact_name(run, name)
    origin = artifact['workflow_run']
    require(artifact['name'] == expected and artifact['expired'] is False and
            origin['id'] == run['id'] and origin['head_sha'] == run['head_sha'] and
            origin['repository_id'] == origin['head_repository_id'] == repository_id,
            'artifact provenance differs')
    require(artifact['digest'] == 'sha256:' + hashlib.sha256(archive).hexdigest(), 'artifact digest differs')


def artifact_receipt(run, job, artifact, archive, commit, repository_id):
    """Bind downloaded bytes to caller-authenticated Actions run, job and artifact metadata.

    A digest alone cannot authenticate its own source. The caller must obtain
    these records from the trusted repository and verify the job association.
    """
    check_archive(run, job, artifact, archive, repository_id)
    name = job['name']
    report = 'junit.xml' if name.startswith('units ') else 'corpus.log'
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        require(sorted(bundle.namelist()) == sorted([report, 'fingerprint.json']), 'artifact entries differ')
        require(bundle.getinfo('fingerprint.json').file_size <= 65536 and
                bundle.getinfo(report).file_size <= 64 * 1024 * 1024, 'oversize artifact entries')
        stamp = json.loads(bundle.read('fingerprint.json'))
        text = bundle.read(report).decode('utf-8')
    require(stamp['format'] == 'crank.windows-fingerprint.v1' and stamp['run_id'] == run['id'] and
            stamp['attempt'] == 1 and stamp['commit'] == commit and stamp['job'] == name,
            'fingerprint identity differs')
    check_tools(stamp['tools'])
    check_report(name, text)
    return dict(job_id=job['id'], run_id=run['id'], attempt=1, commit=commit, tools=stamp['tools'], report=text)


def check_job_inventory(page):
    jobs = page['jobs']
    require(page['total_count'] == len(jobs) == len(JOBS) and
            {job['name'] for job in jobs} == set(JOBS) and
            len({job['id'] for job in jobs}) == len(JOBS), 'incomplete or duplicate job inventory')


def check_job(run, job):
    name = job['name']
    require(job['run_id'] == run['id'] and job['run_attempt'] == 1 and
            job['status'] == 'completed' and job['conclusion'] == 'success', 'job did not succeed')
    require(job['labels'] == ['windows-latest'], 'job runner label differs')
    steps = [step for step in job['steps'] if step['name'] in (JOBS[name], 'Keep the report')]
    require(len(steps) == 2 and {step['name'] for step in steps} == {JOBS[name], 'Keep the report'} and
            all(step['status'] == 'completed' and step['conclusion'] == 'success' for step in steps),
            'test or report step did not succeed')


def verify(evidence, repository_id, trusted_commit):
    """Return a diagnostic eligibility verdict; uncertainty requires fresh tests."""
    try:
        prior, current = evidence['prior'], evidence['current']
        for data in (prior, current):
            check_run(data['run'], repository_id)
        require(prior['run']['id'] != current['run']['id'], 'same run')
        require(prior['run']['status'] == 'completed' and prior['run']['conclusion'] == 'success',
                'prior run did not succeed')
        require(checked_tree(prior['run'], prior['commit'], trusted_commit) ==
                checked_tree(current['run'], current['commit'], trusted_commit), 'tracked tree differs')
        check_job_inventory(prior['jobs'])
        require(set(prior['receipts']) == set(current['tools']) == set(JOBS), 'incomplete job evidence')
        for job in prior['jobs']['jobs']:
            name = job['name']
            check_job(prior['run'], job)
            receipt = prior['receipts'][name]
            require(receipt['run_id'] == job['run_id'] and receipt['job_id'] == job['id'] and
                    receipt['attempt'] == 1 and receipt['commit'] == prior['commit'], 'receipt provenance differs')
            check_tools(receipt['tools'])
            check_tools(current['tools'][name])
            require(receipt['tools'] == current['tools'][name], 'job tool or checkout evidence differs')
            check_report(name, receipt['report'])
        return True, 'identical complete Windows evidence (shadow only)'
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, OSError,
            subprocess.SubprocessError, ET.ParseError) as error:
        return False, f'test afresh: {error}'


def main():
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence', type=Path)
    parser.add_argument('--repository-id', type=int, required=True)
    parser.add_argument('--trusted-commit', required=True)
    args = parser.parse_args()
    try:
        eligible, reason = verify(json.loads(args.evidence.read_text(encoding='utf-8')),
                                  args.repository_id, args.trusted_commit)
    except (OSError, ValueError) as error:
        eligible, reason = False, str(error)
    print(json.dumps({'shadow_eligible': eligible, 'reason': reason}))


if __name__ == '__main__':
    main()
