#!/usr/bin/env python3
"""Read one Windows workflow run via authenticated gh GETs. Never authorizes reuse."""
import argparse
import io
import json
import re
import subprocess
import xml.etree.ElementTree as ET
import zipfile

if __package__:
    from . import ci_windows_reuse as reuse
else:
    import ci_windows_reuse as reuse


ERRORS = (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, RuntimeError,
          subprocess.SubprocessError, ET.ParseError, zipfile.BadZipFile)


def get(endpoint):
    return subprocess.check_output(['gh', 'api', '--hostname', 'github.com', '--method', 'GET', endpoint],
                                   timeout=90, stderr=subprocess.PIPE)


def inspect(run, job, artifact, repo_id, base, result):
    name = job['name']
    aid = artifact['id']
    reuse.require(type(aid) is int and aid > 0, 'invalid artifact ID')
    reuse.require(not artifact['expired'], 'expired artifact')
    reuse.require(0 < artifact['size_in_bytes'] <= 65 * 1024 * 1024, 'invalid artifact size')
    result.update(artifact_id=aid, digest_verified=False)
    archive = get(f'{base}/actions/artifacts/{aid}/zip')
    reuse.check_archive(run, job, artifact, archive, repo_id, audit_only=True)
    result.update(digest_verified=True, digest=artifact['digest'])
    report = 'junit.xml' if name.startswith('units ') else 'corpus.log'
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        entries = bundle.namelist()
        if 'fingerprint.json' not in entries:
            result['issues'].append('missing fingerprint.json')
        if sorted(entries) not in ([report], sorted([report, 'fingerprint.json'])):
            result['issues'].append('artifact entries differ')
        reuse.require(entries.count(report) == 1, 'missing or duplicate report')
        reuse.require(bundle.getinfo(report).file_size <= 64 * 1024 * 1024, 'oversize report')
        reuse.check_report(name, bundle.read(report).decode('utf-8'))
        result['report_verified'] = True
        if entries.count('fingerprint.json') == 1:
            reuse.require(bundle.getinfo('fingerprint.json').file_size <= 65536, 'oversize fingerprint')
            stamp = json.loads(bundle.read('fingerprint.json'))
            reuse.require(stamp['format'] == 'crank.windows-fingerprint.v1' and stamp['run_id'] == run['id']
                          and stamp['attempt'] == 1 and stamp['job'] == name
                          and re.fullmatch('[0-9a-f]{40}', stamp['commit']), 'fingerprint identity differs')
            reuse.check_tools(stamp['tools'])
            result['claimed_commit'] = stamp['commit']


def audit(repo, run_id):
    reuse.require(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo) and
                  not {'.', '..'}.intersection(repo.split('/')), 'invalid repository')
    reuse.require(type(run_id) is int and run_id > 0, 'invalid run ID')
    base = f'repos/{repo}'
    repo_id = json.loads(get(base))['id']
    path = f'{base}/actions/runs/{run_id}'
    run = json.loads(get(path))
    reuse.require(run['id'] == run_id, 'run ID differs')
    reuse.check_run(run, repo_id, audit_only=True)
    jobs = json.loads(get(path + '/jobs?per_page=100'))
    reuse.check_job_inventory(jobs)
    page = json.loads(get(path + '/artifacts?per_page=100'))
    artifacts = page['artifacts']
    result = dict(repository=repo, run_id=run_id, head_sha=run['head_sha'], conclusion=run['conclusion'],
                  reuse_authorized=False, issues=[], jobs={})
    if run['status'] != 'completed' or run['conclusion'] != 'success':
        result['issues'].append('run did not succeed')
    if (page['total_count'] != len(artifacts) or len(artifacts) != len(reuse.JOBS)
            or len({a['id'] for a in artifacts}) != len(artifacts)):
        result['issues'].append('unexpected or incomplete artifact inventory')
    for job in jobs['jobs']:
        name = job['name']
        row = dict(job_id=job['id'], issues=[])
        result['jobs'][name] = row
        try:
            reuse.check_job(run, job)
            matches = [a for a in artifacts if a['name'] == reuse.artifact_name(run, name)]
            reuse.require(len(matches) == 1, 'missing or duplicate artifact')
            inspect(run, job, matches[0], repo_id, base, row)
        except ERRORS as error:
            row['issues'].append(str(error))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run_id', type=int)
    parser.add_argument('--repo', default='CristianNichifor/crank-lang')
    args = parser.parse_args()
    try:
        result = audit(args.repo, args.run_id)
    except ERRORS as error:
        parser.exit(1, f'Windows evidence audit failed: {error}\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
