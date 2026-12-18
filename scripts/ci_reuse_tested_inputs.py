#!/usr/bin/env python3
"""Decide whether a push to dev may reuse the checks of its pull request.

A squash merge often creates a commit whose tree was already tested: GitHub runs
pull requests on the merge commit of head and base, and each such run leaves an
empty marker artifact named after the tree it checked out (see --marker).

Every group in CHECKS ("output=job name, job name" per line) is written to
$GITHUB_OUTPUT as true only when all of this holds:
- the event is a push, and the pushed commit is the merge of a pull request;
- a pull_request run of WORKFLOW on that pull request's final head carries the
  marker of the pushed tree (and, with COMPARED_BASE, of the same base commit);
- every job of the group exists there and concluded in success;
- dev already holds every cache in CACHE_KEYS, because pull requests can read
  only their own caches and those of their base branch.
Any doubt, an API error included, writes false and everything runs.
"""
import argparse
import json
import os
import subprocess
from urllib.parse import urlencode


class Doubt(Exception):
    """A reason to run everything."""


def marker(tree, base=''):
    return f'tested-tree-{tree}' + (f'-base-{base}' if base else '')


def git(*arguments):
    return subprocess.run(['git', *arguments], check=True, capture_output=True, text=True, timeout=60).stdout.strip()


def api(path, **query):
    url = f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}" + (f'?{urlencode(query)}' if query else '')
    result = subprocess.run(['gh', 'api', '--method', 'GET', url], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise Doubt(f'GET {url} failed: {result.stderr.strip()}')
    return json.loads(result.stdout)


def merged_pull(commit):
    for pull in api(f'commits/{commit}/pulls'):
        if pull['merged_at'] and pull['merge_commit_sha'] == commit and pull['base']['ref'] == 'dev':
            return pull
    raise Doubt(f'{commit} is not the merge commit of a pull request into dev')


def tested_run(pull, workflow, name):
    runs = api(f'actions/workflows/{workflow}/runs', event='pull_request', head_sha=pull['head']['sha'],
               per_page=100)['workflow_runs']
    for run in runs:
        artifacts = api(f"actions/runs/{run['id']}/artifacts", name=name)['artifacts']
        if any(artifact['name'] == name for artifact in artifacts):
            return run
    raise Doubt(f"no {workflow} run of pull request #{pull['number']} tested this tree ({name})")


def require_dev_caches(keys):
    for key in keys:
        caches = api('actions/caches', key=key, ref='refs/heads/dev')['actions_caches']
        if not any(cache['key'] == key for cache in caches):
            raise Doubt(f'dev has no cache {key}; a full run fills it')


def decide(groups):
    """Map each group to whether its jobs passed on this tree."""
    if os.environ.get('GITHUB_EVENT_NAME') != 'push':
        raise Doubt('only a push can reuse a pull-request run')
    commit = os.environ['GITHUB_SHA']
    name = marker(git('rev-parse', f'{commit}^{{tree}}'), os.environ.get('COMPARED_BASE', ''))
    pull = merged_pull(commit)
    run = tested_run(pull, os.environ['WORKFLOW'], name)
    require_dev_caches(os.environ['CACHE_KEYS'].split())
    listing = api(f"actions/runs/{run['id']}/jobs", per_page=100)
    if listing['total_count'] != len(listing['jobs']):
        raise Doubt(f"run {run['id']} has more jobs than one page lists")
    results = {}
    for output, jobs in groups.items():
        states = {job: [item['conclusion'] or item['status'] for item in listing['jobs'] if item['name'] == job]
                  for job in jobs}
        results[output] = bool(states) and all(state == ['success'] for state in states.values())
        verb = 'reused from' if results[output] else 'not reused, must run; state in'
        print(f"{output}: {verb} pull request #{pull['number']}, {run['html_url']}: {states}")
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--marker', action='store_true', help='print the marker name of the checked-out tree and exit')
    if parser.parse_args().marker:
        print(marker(git('rev-parse', 'HEAD^{tree}'), os.environ.get('COMPARED_BASE', '')))
        return
    groups = {}
    for line in os.environ['CHECKS'].strip().splitlines():
        output, _, jobs = line.partition('=')
        groups[output.strip()] = [job.strip() for job in jobs.split(',') if job.strip()]
    try:
        results = decide(groups)
    except Exception as error:  # every failure means doubt, and doubt runs everything
        print(f'running everything: {type(error).__name__}: {error}')
        results = dict.fromkeys(groups, False)
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        for name, reused in results.items():
            output.write(f'{name}={str(reused).lower()}\n')


if __name__ == '__main__':
    main()
