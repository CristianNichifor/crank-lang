#!/usr/bin/env python3
"""Decide which job groups of a workflow may reuse an earlier green run.

Each group in GROUPS has a key: a hash of the tracked files it reads (see
INPUTS), of the tool versions its runner would
use (TOOLS_<ARCH>, from ci_tool_versions.sh), and for a group that compares
with a base commit, of the same files at that base.

Every run uploads one marker artifact, tested-inputs-<index>, whose JSON names
the commit it tested, its base and every group key. The index hashes the files
and tools common to all groups, so it only finds candidate runs; nothing in the
marker is trusted. A group of this run is reused only when one candidate run:
- belongs to this repository (not a fork), runs this workflow file, and was a
  pull request or a push to dev;
- concluded every job of the group in success (a job of a called workflow is
  listed as "<caller job> / <called job>", so patterns end in *);
- yields this run's key when recomputed with git at its head commit, and at the
  commit its marker says it tested (the head itself for a push), with the base
  its marker names.
This run must itself be a pull request or a push to dev; on a push, dev must
already hold every cache in CACHE_KEYS, because pull requests can read only
their own caches and those of their base branch.

Written to $GITHUB_OUTPUT: marker (the name to upload, empty for a docs-only
pull request, whose jobs pass without testing anything) and, per group in
GROUP_NAMES, true or false. A missing marker or a failed check runs the group;
an API error runs every group.
"""
import argparse
import base64
import fnmatch
import hashlib
import io
import json
import os
import re
import subprocess
import zipfile
from urllib.parse import urlencode

VERSION = 'v2'
PAGE = 100

# Rules over tracked paths, in order; the last rule that matches decides.
# A pattern's * stays within one directory, ** crosses directories.
FILES = ['+**', '-docs/**', '-*.md']
INPUTS = {
    # Unit tests run documentation examples; every phase receipt inventories
    # every tracked file (ci_verify.py), check_wasmtime.py hashes the
    # portability guide and the kernel check copies the whole checkout.
    'everything': ['+**'],
    # bench_cachegrind.py and the compiler name documentation only in comments
    # and write their own reports; nothing they run opens docs/ or *.md.
    'cachegrind': FILES,
}


class Group:
    def __init__(self, jobs, inputs, arch, compares_base=False):
        self.jobs, self.inputs, self.arch, self.compares_base = jobs, inputs, arch, compares_base


GROUPS = {
    **{f'{phase}-{arch}': Group([f'{name} ({arch}{shards}*'], inputs, arch)
       for arch in ('x64', 'arm64')
       for phase, name, shards in (('units', 'units', ' shards '), ('corpus', 'corpus', ' shards '),
                                   ('wasmtime', 'Wasmtime', ')'))
       for inputs in ('everything',)},
    'kernel': Group(['kernel K0 checks (x64)', 'kernel reproducible C (x64)', 'kernel check cache (x64)'], 'everything', 'x64'),
    'cachegrind': Group(['cachegrind and paired timing (x64)'], 'cachegrind', 'x64', compares_base=True),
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
    return subprocess.run(['git', *arguments], check=True, capture_output=True, text=True, timeout=300).stdout


def have(commit):
    """Make COMMIT available, fetching it when the checkout lacks it."""
    if not re.fullmatch(r'[0-9a-f]{40}', commit or ''):
        raise Doubt(f'{commit!r} is not a commit id')
    present = lambda: subprocess.run(['git', 'cat-file', '-e', f'{commit}^{{commit}}'],
                                     capture_output=True).returncode == 0
    if not present():
        token = os.environ.get('GH_TOKEN', '')
        header = base64.b64encode(f'x-access-token:{token}'.encode()).decode()
        auth = ['-c', f'http.https://github.com/.extraheader=AUTHORIZATION: basic {header}'] if token else []
        subprocess.run(['git', *auth, 'fetch', '--no-tags', '--depth=1', 'origin', commit],
                       capture_output=True, timeout=300)
    if not present():
        raise Doubt(f'cannot fetch {commit}')
    return commit


def files_hash(commit, rules):
    """Hash of mode, object and path of every tracked file under the rules."""
    digest = hashlib.sha256()
    for entry in git('ls-tree', '-r', '-z', '--full-tree', commit).split('\0'):
        if entry and selected(entry.partition('\t')[2], rules):
            digest.update(entry.encode() + b'\0')
    return digest.hexdigest()


def tools(arch):
    text = os.environ.get(f'TOOLS_{arch.upper()}', '').strip()
    if not text:
        raise Doubt(f'no tool versions for {arch}')
    return text


def key(name, commit='HEAD', base=''):
    group = GROUPS[name]
    rules = INPUTS[group.inputs]
    parts = [VERSION, name, files_hash(commit, rules), hashlib.sha256(tools(group.arch).encode()).hexdigest()]
    if group.compares_base:
        if not base:
            raise Doubt('no base commit to compare with')
        parts.append(files_hash(have(base), rules))
    return hashlib.sha256('\n'.join(parts).encode()).hexdigest()


def index(workflow, names):
    """The marker name: the files and tools every group shares; only a locator."""
    arches = sorted({GROUPS[name].arch for name in names})
    shared = [os.environ.get(f'TOOLS_{arch.upper()}', '').strip() for arch in arches]
    parts = [VERSION, workflow, files_hash('HEAD', FILES), *arches, *shared]
    return 'tested-inputs-' + hashlib.sha256('\n'.join(parts).encode()).hexdigest()


def gh(path, binary=False, **query):
    url = f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}" + (f'?{urlencode(query)}' if query else '')
    result = subprocess.run(['gh', 'api', '--method', 'GET', url], capture_output=True, timeout=120)
    if result.returncode:
        raise ApiError(f'GET {url} failed: {result.stderr.decode(errors="replace").strip()}')
    return result.stdout if binary else json.loads(result.stdout)


def require_dev_caches(keys):
    for cache_key in keys:
        caches = gh('actions/caches', key=cache_key, ref='refs/heads/dev')['actions_caches']
        if not any(cache['key'] == cache_key for cache in caches):
            raise Doubt(f'dev has no cache {cache_key}; a full run fills it')


def markers(name):
    """Every artifact named NAME, all pages."""
    found, page = [], 1
    while True:
        listing = gh('actions/artifacts', name=name, per_page=PAGE, page=page)
        found += [artifact for artifact in listing['artifacts'] if artifact['name'] == name]
        if len(listing['artifacts']) < PAGE:
            return found
        page += 1


def marker_content(artifact):
    data = gh(f"actions/artifacts/{artifact['id']}/zip", binary=True)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return json.loads(archive.read('tested-inputs.json'))
    except (zipfile.BadZipFile, KeyError, ValueError) as error:
        raise Doubt(f"marker {artifact['id']} is unreadable: {error}")


class Candidate:
    """One run that left the marker, checked before any group trusts it."""

    def __init__(self, artifact, workflow):
        self.run = gh(f"actions/runs/{artifact['workflow_run']['id']}")
        run = self.run
        repository = os.environ.get('GITHUB_REPOSITORY_ID', '')
        if not (run['repository']['id'] == (run.get('head_repository') or {}).get('id')
                and (not repository or str(run['repository']['id']) == repository)):
            raise Doubt(f"run {run['id']} comes from a fork")
        if run['path'] != f'.github/workflows/{workflow}':
            raise Doubt(f"run {run['id']} ran {run['path']}")
        if not (run['event'] == 'pull_request' or (run['event'] == 'push' and run['head_branch'] == 'dev')):
            raise Doubt(f"run {run['id']} was a {run['event']} of {run['head_branch']}")
        listing = gh(f"actions/runs/{run['id']}/jobs", filter='latest', per_page=PAGE)
        if listing['total_count'] != len(listing['jobs']):
            raise Doubt(f"run {run['id']} has more jobs than one page lists")
        self.jobs = listing['jobs']
        content = marker_content(artifact)
        self.tested, self.base = content.get('commit', ''), content.get('base', '')
        if run['event'] == 'push' and self.tested != run['head_sha']:
            raise Doubt(f"run {run['id']} pushed {run['head_sha']} but its marker names {self.tested}")

    def green(self, name, wanted):
        group = GROUPS[name]
        states = {pattern: [job['conclusion'] or job['status'] for job in self.jobs
                            if fnmatch.fnmatchcase(job['name'], pattern)] for pattern in group.jobs}
        if not all(state and set(state) == {'success'} for state in states.values()):
            raise Doubt(f"jobs of run {self.run['id']}: {states}")
        for label, commit in (('head', self.run['head_sha']), ('tested commit', self.tested)):
            if key(name, have(commit), self.base) != wanted:
                raise Doubt(f"run {self.run['id']}: its {label} {commit} has other inputs")


def decide(names, keys, wanted_index):
    """Map each group to whether a checked run passed its key."""
    event = os.environ.get('GITHUB_EVENT_NAME')
    if event == 'push':
        if os.environ.get('GITHUB_REF') != 'refs/heads/dev':
            raise Doubt('only a push to dev reuses')
        require_dev_caches(os.environ.get('CACHE_KEYS', '').split())
    elif event != 'pull_request':
        raise Doubt(f'a {event} run tests afresh')
    workflow = os.environ['WORKFLOW']
    results = {name: False for name in names}
    reasons = {name: [] for name in names}
    for name in names:
        if isinstance(keys[name], Doubt):
            reasons[name].append(str(keys[name]))
    found = markers(wanted_index)
    if not found:
        for name in names:
            reasons[name].append(f'no run left {wanted_index}')
    for artifact in found:
        open_groups = [name for name in names if not results[name] and not isinstance(keys[name], Doubt)]
        run_id = (artifact.get('workflow_run') or {}).get('id')
        if not open_groups or artifact.get('expired') or not run_id or str(run_id) == os.environ.get('GITHUB_RUN_ID'):
            continue
        try:
            candidate = Candidate(artifact, workflow)
        except ApiError:
            raise
        except Doubt as error:
            for name in open_groups:
                reasons[name].append(str(error))
            continue
        for name in open_groups:
            try:
                candidate.green(name, keys[name])
                results[name] = True
                print(f"{name}: reused from run {run_id}, {candidate.run['html_url']} (key {keys[name]})")
            except ApiError:
                raise
            except Exception as error:
                reasons[name].append(f'{type(error).__name__}: {error}')
    for name in names:
        if not results[name]:
            print(f"{name}: runs: {'; '.join(reasons[name]) or 'no candidate run'}")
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
    name = index(os.environ['WORKFLOW'], names)
    content = {'version': VERSION, 'commit': git('rev-parse', 'HEAD').strip(), 'base': arguments.base,
               'keys': {group: value for group, value in keys.items() if isinstance(value, str)}}
    with open(os.environ.get('MARKER_FILE', 'tested-inputs.json'), 'w') as output:
        json.dump(content, output, indent=1)
    try:
        results = decide(names, keys, name)
    except Exception as error:  # every failure here means doubt, and doubt runs everything
        print(f'running everything: {type(error).__name__}: {error}')
        results = dict.fromkeys(names, False)
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        output.write(f"marker={'' if os.environ.get('DOCS_ONLY') == 'true' else name}\n")
        for group in names:
            output.write(f'{group}={str(results[group]).lower()}\n')


if __name__ == '__main__':
    main()
