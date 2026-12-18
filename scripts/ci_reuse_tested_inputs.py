#!/usr/bin/env python3
"""Decide which job groups of a workflow may reuse an earlier green run.

Each group in GROUPS has a key: a hash of exactly the tracked files its jobs
read (INPUTS), and for a group that compares with a base commit, of the same
files at that base. A run uploads one empty marker artifact per group,
tested-inputs-<group>-<key>, whatever happens later (see the workflows); the
marker counts only once the run's jobs of that group concluded in success.

For every group named in GROUP_NAMES this writes to $GITHUB_OUTPUT:
- marker-<group>: the marker name to upload, or nothing for a docs-only pull
  request, whose jobs pass without testing anything;
- <group>: true only when all of this holds:
  - the event is a pull request, or a push to dev;
  - another run of WORKFLOW in this repository (not a fork) left the marker of
    the same key, and every job of the group there concluded in success;
  - on a push, dev already holds every cache in CACHE_KEYS, because pull
    requests can read only their own caches and those of their base branch.
Any doubt writes false and the group runs; an API error runs every group.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
from urllib.parse import urlencode

VERSION = 'v1'
# How many runs that left a marker are checked, newest first.
CANDIDATES = 5

# Rules over tracked paths, in order; the last rule that matches decides.
# A pattern's * stays within one directory, ** crosses directories. Drop a path
# only when no job of the group reads it; when unsure, keep it.
OUTSIDE_CORRECTNESS = [  # read by unit tests only, or by no correctness job
    '-docs/**', '-*.md', '-benchmarks/**', '-tools/bench/**', '-scripts/bench_*', '-.github/**',
    '+.github/workflows/correctness.yml', '+.github/workflows/correctness-phase.yml']
INPUTS = {
    # Unit tests read nearly everything: documentation, benchmarks, workflows.
    'everything': ['+**'],
    # The corpus, the kernel checks and the check cache build and run .crk
    # programs with the compiler; tests/ stays whole (fixtures, support files).
    'compiler': ['+**', *OUTSIDE_CORRECTNESS],
    # check_wasmtime.py also hashes the portability guide.
    'wasmtime': ['+**', *OUTSIDE_CORRECTNESS, '+docs/guides/portability.md'],
    # Benchmark programs and their C ports, built by the compiler; no tests.
    'cachegrind': ['+**', '-docs/**', '-*.md', '-tests/**', '-.github/**',
                   '+.github/workflows/benchmark-cachegrind.yml'],
}


class Group:
    def __init__(self, jobs, inputs, compares_base=False):
        self.jobs, self.inputs, self.compares_base = jobs, inputs, compares_base


# Job name patterns as the API lists them: a job of a called workflow is
# "<caller job name> / <called job name>", so patterns end in *.
GROUPS = {
    **{f'{phase}-{arch}': Group([f'{name} ({arch}{shards}*'], inputs)
       for arch in ('x64', 'arm64')
       for phase, name, shards, inputs in (('units', 'units', ' shards ', 'everything'),
                                           ('corpus', 'corpus', ' shards ', 'compiler'),
                                           ('wasmtime', 'Wasmtime', ')', 'wasmtime'))},
    'kernel': Group(['kernel K0 checks (x64)', 'kernel check cache (x64)'], 'compiler'),
    'cachegrind': Group(['cachegrind and paired timing (x64)'], 'cachegrind', compares_base=True),
}


class Doubt(Exception):
    """A reason to run the group."""


class ApiError(Doubt):
    """A failed API call: a reason to run everything."""


def pattern_regex(pattern):
    parts = re.split(r'(\*\*|\*|\?)', pattern)
    wild = {'**': '.*', '*': '[^/]*', '?': '[^/]'}
    return re.compile(''.join(wild.get(part, re.escape(part)) for part in parts) + r'\Z')


def selected(path, rules):
    keep = False
    for rule in rules:
        if pattern_regex(rule[1:]).match(path):
            keep = rule[0] == '+'
    return keep


def git(*arguments):
    return subprocess.run(['git', *arguments], check=True, capture_output=True, text=True, timeout=120).stdout


def inputs_hash(commit, rules):
    """Hash of mode, object and path of every tracked file under the rules."""
    digest = hashlib.sha256()
    for entry in git('ls-tree', '-r', '-z', '--full-tree', commit).split('\0'):
        if entry and selected(entry.partition('\t')[2], rules):
            digest.update(entry.encode() + b'\0')
    return digest.hexdigest()


def key(name, commit='HEAD', base=''):
    group = GROUPS[name]
    rules = INPUTS[group.inputs]
    parts = [VERSION, name, inputs_hash(commit, rules)]
    if group.compares_base:
        if not base:
            raise Doubt('no base commit to compare with')
        if subprocess.run(['git', 'cat-file', '-e', f'{base}^{{commit}}'], capture_output=True).returncode:
            raise Doubt(f'base {base} is not in the checkout')
        parts.append(inputs_hash(base, rules))
    return hashlib.sha256('\n'.join(parts).encode()).hexdigest()


def marker(name, value):
    return f'tested-inputs-{name}-{value}'


def api(path, **query):
    url = f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}" + (f'?{urlencode(query)}' if query else '')
    result = subprocess.run(['gh', 'api', '--method', 'GET', url], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise ApiError(f'GET {url} failed: {result.stderr.strip()}')
    return json.loads(result.stdout)


def require_dev_caches(keys):
    for cache_key in keys:
        caches = api('actions/caches', key=cache_key, ref='refs/heads/dev')['actions_caches']
        if not any(cache['key'] == cache_key for cache in caches):
            raise Doubt(f'dev has no cache {cache_key}; a full run fills it')


class Finder:
    """Looks up green runs by marker; caches each run's job list."""

    def __init__(self, workflow):
        self.path = f'.github/workflows/{workflow}'
        self.listings = {}

    def jobs(self, run_id):
        if run_id not in self.listings:
            run = api(f'actions/runs/{run_id}')
            listing = api(f'actions/runs/{run_id}/jobs', per_page=100)
            if listing['total_count'] != len(listing['jobs']):
                raise Doubt(f'run {run_id} has more jobs than one page lists')
            self.listings[run_id] = run, listing['jobs']
        return self.listings[run_id]

    def green_run(self, name, group, value):
        wanted = marker(name, value)
        artifacts = api('actions/artifacts', name=wanted, per_page=100)['artifacts']
        seen = []
        for artifact in artifacts:
            origin = artifact.get('workflow_run') or {}
            if (artifact['name'] != wanted or artifact.get('expired') or not origin.get('id')
                    or origin.get('head_repository_id') != origin.get('repository_id')
                    or str(origin['id']) == os.environ.get('GITHUB_RUN_ID')):
                continue
            if len(seen) == CANDIDATES:
                break
            run, jobs = self.jobs(origin['id'])
            if run.get('path') != self.path:
                continue
            states = {pattern: [job['conclusion'] or job['status'] for job in jobs
                                if fnmatch.fnmatchcase(job['name'], pattern)] for pattern in group.jobs}
            if all(state and set(state) == {'success'} for state in states.values()):
                return run
            seen.append(f"{run['html_url']}: {states}")
        raise Doubt(f'no green run left {wanted}' + (f"; checked {'; '.join(seen)}" if seen else ''))


def decide(names, keys):
    """Map each group to the run whose green jobs it reuses, or raise for all."""
    event = os.environ.get('GITHUB_EVENT_NAME')
    if event == 'push':
        if os.environ.get('GITHUB_REF') != 'refs/heads/dev':
            raise Doubt('only a push to dev reuses')
        require_dev_caches(os.environ.get('CACHE_KEYS', '').split())
    elif event != 'pull_request':
        raise Doubt(f'a {event} run tests afresh')
    finder = Finder(os.environ['WORKFLOW'])
    results = {}
    for name in names:
        try:
            if isinstance(keys[name], Doubt):
                raise keys[name]
            run = finder.green_run(name, GROUPS[name], keys[name])
            results[name] = True
            print(f"{name}: reused from run {run['id']}, {run['html_url']} (key {keys[name]})")
        except ApiError:
            raise
        except Exception as error:  # every other failure means doubt, and doubt runs the group
            results[name] = False
            print(f'{name}: runs: {type(error).__name__}: {error}')
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--key', metavar='GROUP', choices=GROUPS, help='print the key of GROUP and exit')
    parser.add_argument('--base', default=os.environ.get('BASE', ''), help='base commit of a comparing group')
    arguments = parser.parse_args()
    if arguments.key:
        print(key(arguments.key, base=arguments.base))
        return
    names = os.environ['GROUP_NAMES'].split()
    keys = {}
    for name in names:
        try:
            keys[name] = key(name, base=arguments.base)
        except Exception as error:
            keys[name] = error if isinstance(error, Doubt) else Doubt(f'{type(error).__name__}: {error}')
    docs_only = os.environ.get('DOCS_ONLY') == 'true'
    try:
        results = decide(names, keys)
    except Exception as error:  # every failure means doubt, and doubt runs everything
        print(f'running everything: {type(error).__name__}: {error}')
        results = dict.fromkeys(names, False)
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        for name in names:
            found = not isinstance(keys[name], Doubt) and not docs_only
            output.write(f"marker-{name}={marker(name, keys[name]) if found else ''}\n")
            output.write(f'{name}={str(results[name]).lower()}\n')


if __name__ == '__main__':
    main()
