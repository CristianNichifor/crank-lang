"""Offline checks of when a job group may reuse an earlier run of the same inputs."""
import base64
import fnmatch
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/ci_reuse_tested_inputs.py'
WORKFLOWS = ROOT / '.github/workflows'
API = json.loads((ROOT / 'tests/fixtures/ci_reuse/api.json').read_text())
sys.path.insert(0, str(SCRIPT.parent))
import ci_reuse_tested_inputs as reuse  # noqa: E402

CACHE = 'compiler-archives-v1-Linux-x64-abc'
NAMES = 'units-x64 units-arm64 kernel'
TOOLS = {'TOOLS_X64': 'image ubuntu24 20261201 x86_64\ninstall clang-22 22.1.0', 'TOOLS_ARM64': 'image ubuntu24 20261201 aarch64'}
FILES = ('crank_lang/compiler.py', 'tests/test_compiler.py', 'docs/guide.md', 'docs/guides/portability.md',
         'README.md', 'benchmarks/kv.crk', 'examples/README.md', '.github/workflows/correctness.yml')

# Answers "gh api --method GET URL" from a table; an unknown URL fails like a 404.
FAKE_GH = '''#!{python} -IS
import base64, json, os, sys
assert sys.argv[1:4] == ["api", "--method", "GET"], sys.argv
answers = json.load(open(os.environ["GH_ANSWERS"]))
if sys.argv[4] not in answers:
    sys.exit("HTTP 404: " + sys.argv[4])
answer = answers[sys.argv[4]]
if isinstance(answer, dict) and "base64" in answer:
    sys.stdout.buffer.write(base64.b64decode(answer["base64"]))
else:
    print(json.dumps(answer))
'''


class Repository(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        for name in FILES:
            self.write(name, 'first\n')
        self.head = self.commit_all()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        patcher = mock.patch.dict(os.environ, {**TOOLS, 'GH_TOKEN': ''})
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, *arguments):
        return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                               '-c', 'commit.gpgsign=false', *arguments],
                              cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, name, text):
        (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / name).write_text(text)

    def commit_all(self):
        self.git('add', '.')
        self.git('commit', '-q', '-m', 'change')
        return self.git('rev-parse', 'HEAD')

    def side_commit(self, name):
        """A commit beside HEAD that changes NAME; HEAD stays."""
        self.git('checkout', '-q', '-b', f'side-{len(name)}-{os.urandom(2).hex()}')
        self.write(name, 'other\n')
        commit = self.commit_all()
        self.git('checkout', '-q', '-')
        return commit


class InputKeyTests(Repository):
    GROUPS = ('units-x64', 'corpus-x64', 'wasmtime-x64', 'units-arm64', 'kernel')

    def keys(self):
        return {name: reuse.key(name) for name in self.GROUPS}

    def changed_groups(self, name):
        before = self.keys()
        self.write(name, 'second\n')
        self.commit_all()
        after = self.keys()
        return sorted(group for group in before if before[group] != after[group])

    def test_patterns_keep_single_stars_in_one_directory(self):
        self.assertTrue(reuse.selected('README.md', reuse.FILES[:1]))
        self.assertFalse(reuse.selected('README.md', reuse.FILES))
        self.assertTrue(reuse.selected('examples/README.md', reuse.FILES))
        self.assertFalse(reuse.selected('docs/a/b.md', reuse.FILES))
        self.assertTrue(reuse.selected('docs/guide.md', reuse.INPUTS['everything']))
        self.assertFalse(reuse.selected('docs/guide.md', reuse.INPUTS['cachegrind']))

    def test_correctness_groups_read_every_file(self):
        everything = sorted(self.GROUPS)
        for name in ('crank_lang/compiler.py', 'tests/test_compiler.py', 'benchmarks/kv.crk', 'examples/README.md',
                     '.github/workflows/correctness.yml', 'docs/guide.md', 'README.md',
                     'docs/guides/portability.md'):
            with self.subTest(name):
                self.assertEqual(self.changed_groups(name), everything)

    def test_cachegrind_leaves_out_only_docs_and_top_level_markdown(self):
        for name, changes in (('docs/guide.md', False), ('README.md', False), ('examples/README.md', True),
                              ('tests/test_compiler.py', True)):
            with self.subTest(name):
                before = reuse.key('cachegrind', base=self.head)
                self.write(name, os.urandom(4).hex())
                self.commit_all()
                self.assertEqual(reuse.key('cachegrind', base=self.head) != before, changes)

    def test_tool_versions_are_in_the_key_of_their_architecture(self):
        before = self.keys()
        os.environ['TOOLS_X64'] += '\ninstall valgrind 1:3.22.0'
        after = self.keys()
        self.assertEqual(sorted(group for group in before if before[group] != after[group]),
                         ['corpus-x64', 'kernel', 'units-x64', 'wasmtime-x64'])
        os.environ['TOOLS_ARM64'] = ''
        with self.assertRaisesRegex(reuse.Doubt, 'no tool versions for arm64'):
            reuse.key('units-arm64')

    def test_each_group_and_architecture_has_its_own_key(self):
        self.assertEqual(len(set(self.keys().values())), len(self.GROUPS))

    def test_cachegrind_key_reads_the_base(self):
        base = self.head
        first = reuse.key('cachegrind', base=base)
        self.write('docs/guide.md', 'second\n')
        self.commit_all()
        self.assertEqual(reuse.key('cachegrind', base=base), first)
        self.write('benchmarks/kv.crk', 'second\n')
        candidate = self.commit_all()
        second = reuse.key('cachegrind', base=base)
        self.assertNotEqual(second, first)
        self.assertNotEqual(reuse.key('cachegrind', base=candidate), second)
        with self.assertRaisesRegex(reuse.Doubt, 'no base'):
            reuse.key('cachegrind')
        with self.assertRaisesRegex(reuse.Doubt, 'cannot fetch'):
            reuse.key('cachegrind', base='d' * 40)


def zipped(content):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('tested-inputs.json', json.dumps(content))
    return {'base64': base64.b64encode(buffer.getvalue()).decode()}


class ReuseDecisionTests(Repository):
    """The recorded shapes of tests/fixtures/ci_reuse/api.json, one run that passed."""

    def setUp(self):
        super().setUp()
        (self.root / 'bin').mkdir()
        gh = self.root / 'bin/gh'
        gh.write_text(FAKE_GH.replace('{python}', sys.executable))
        gh.chmod(0o755)
        self.marker = reuse.index('correctness.yml', NAMES.split())
        self.run = json.loads(json.dumps(API['run']).replace('HEAD_SHA', self.head))
        self.jobs = json.loads(json.dumps(API['jobs']))
        self.artifacts = json.loads(json.dumps(API['artifacts']).replace('HEAD_SHA', self.head)
                                    .replace('MARKER', self.marker))
        self.content = {'version': reuse.VERSION, 'commit': self.head, 'base': ''}
        self.caches_url = f'repos/o/r/actions/caches?key={CACHE}&ref=refs%2Fheads%2Fdev'
        self.listing_url = f'repos/o/r/actions/artifacts?name={self.marker}&per_page=100&page=1'

    def answers(self):
        return {self.caches_url: {'actions_caches': [{'key': CACHE}]},
                self.listing_url: self.artifacts,
                'repos/o/r/actions/runs/7': self.run,
                'repos/o/r/actions/runs/7/jobs?filter=latest&per_page=100': self.jobs,
                'repos/o/r/actions/artifacts/70/zip': zipped(self.content),
                **getattr(self, 'extra', {})}

    def decide(self, drop=(), **overrides):
        answers, output = self.root / 'answers.json', self.root / 'output'
        table = {url: value for url, value in self.answers().items() if url not in drop}
        answers.write_text(json.dumps(table))
        output.write_text('')
        environment = {**os.environ, 'PATH': f"{self.root / 'bin'}:{os.environ['PATH']}", 'GH_ANSWERS': str(answers),
                       'GITHUB_OUTPUT': str(output), 'GITHUB_REPOSITORY': 'o/r', 'GITHUB_REPOSITORY_ID': '1',
                       'GITHUB_EVENT_NAME': 'pull_request', 'GITHUB_REF': 'refs/pull/3/merge', 'GITHUB_RUN_ID': '99',
                       'WORKFLOW': 'correctness.yml', 'GROUP_NAMES': NAMES, 'CACHE_KEYS': CACHE + '\n',
                       'DOCS_ONLY': 'false', 'BASE': '', 'MARKER_FILE': str(self.root / 'marker.json'), **overrides}
        result = subprocess.run([sys.executable, str(SCRIPT)], cwd=self.repo, env=environment,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.log = result.stdout
        written = dict(line.split('=', 1) for line in output.read_text().splitlines())
        self.written_marker = written.pop('marker')
        return written

    def assert_runs(self, reason, groups=NAMES, **overrides):
        written = self.decide(**overrides)
        for group in groups.split():
            self.assertEqual(written[group], 'false', (group, self.log))
        self.assertIn(reason, self.log)

    def test_a_checked_run_is_reused_and_named(self):
        self.assertEqual(self.decide(), dict.fromkeys(NAMES.split(), 'true'), self.log)
        self.assertIn('units-x64: reused from run 7, https://github.com/o/r/actions/runs/7', self.log)
        self.assertEqual(self.written_marker, self.marker)
        written = json.loads((self.root / 'marker.json').read_text())
        self.assertEqual((written['commit'], set(written['keys'])), (self.head, set(NAMES.split())))

    def test_called_workflow_jobs_are_matched_by_caller_name(self):
        names = [job['name'] for job in self.jobs['jobs']]
        self.assertIn('units (x64 shards 0 4 8) / phase', names)
        for name in NAMES.split():
            for pattern in reuse.GROUPS[name].jobs:
                self.assertTrue(any(fnmatch.fnmatchcase(job, pattern) for job in names), pattern)
        self.assertFalse(fnmatch.fnmatchcase('units (x64 shards 0 4 8) / phase', 'units (arm64 shards *'))

    def test_a_push_to_dev_reuses_once_dev_has_the_caches(self):
        self.assertEqual(self.decide(GITHUB_EVENT_NAME='push', GITHUB_REF='refs/heads/dev'),
                         dict.fromkeys(NAMES.split(), 'true'), self.log)
        self.extra = {self.caches_url: {'actions_caches': [{'key': CACHE + '-other'}]}}
        self.assert_runs('dev has no cache', GITHUB_EVENT_NAME='push', GITHUB_REF='refs/heads/dev')

    def test_only_a_pull_request_or_a_push_to_dev_reuses(self):
        self.assert_runs('tests afresh', GITHUB_EVENT_NAME='workflow_dispatch')
        self.assert_runs('only a push to dev', GITHUB_EVENT_NAME='push', GITHUB_REF='refs/heads/bench/x')

    def test_a_docs_only_pull_request_leaves_no_marker(self):
        self.decide(DOCS_ONLY='true')
        self.assertEqual(self.written_marker, '')

    def test_a_missing_marker_runs(self):
        self.artifacts = {'total_count': 0, 'artifacts': []}
        self.assert_runs('no run left')

    def test_a_fork_run_is_rejected(self):
        self.run['head_repository']['id'] = 2
        self.assert_runs('comes from a fork')
        self.setUp()
        self.assert_runs('comes from a fork', GITHUB_REPOSITORY_ID='5')

    def test_another_workflow_is_rejected(self):
        self.run['path'] = '.github/workflows/other.yml'
        self.assert_runs('ran .github/workflows/other.yml')

    def test_other_events_are_rejected(self):
        self.run['event'] = 'workflow_dispatch'
        self.assert_runs('was a workflow_dispatch')
        self.run.update(event='push', head_branch='feature')
        self.assert_runs('was a push of feature')

    def test_a_push_run_must_have_tested_its_head(self):
        self.run.update(event='push', head_branch='dev')
        self.content['commit'] = self.side_commit('tests/test_compiler.py')
        self.assert_runs('but its marker names')

    def test_every_job_of_the_group_must_succeed(self):
        for conclusion in ('failure', 'skipped', 'cancelled', None):
            with self.subTest(conclusion=conclusion):
                job = next(job for job in self.jobs['jobs'] if job['name'] == 'units (arm64 shards 2 6 10) / phase')
                job.update(conclusion=conclusion, status='completed' if conclusion else 'in_progress')
                written = self.decide()
                self.assertEqual(written, {'units-x64': 'true', 'units-arm64': 'false', 'kernel': 'true'}, self.log)
                self.assertIn('jobs of run 7', self.log)
        self.jobs['jobs'] = [job for job in self.jobs['jobs'] if not job['name'].startswith('kernel check cache')]
        self.jobs['total_count'] = len(self.jobs['jobs'])
        self.assertEqual(self.decide()['kernel'], 'false', self.log)
        self.jobs['total_count'] += 100
        self.assert_runs('more jobs than one page')

    def test_a_head_with_other_inputs_is_rejected(self):
        self.run['head_sha'] = self.side_commit('crank_lang/compiler.py')
        self.assert_runs('its head')

    def test_a_tested_commit_with_other_inputs_is_rejected(self):
        self.content['commit'] = self.side_commit('tests/test_compiler.py')
        self.assert_runs('its tested commit')
        self.content['commit'] = 'e' * 40
        self.assert_runs('cannot fetch')

    def test_a_docs_difference_in_the_head_is_rejected_for_units(self):
        self.run['head_sha'] = self.side_commit('docs/guide.md')
        self.assert_runs('its head')

    def test_an_unreadable_marker_is_rejected(self):
        self.extra = {'repos/o/r/actions/artifacts/70/zip': {'base64': base64.b64encode(b'not a zip').decode()}}
        self.assert_runs('unreadable')

    def test_expired_markers_and_this_run_are_skipped(self):
        self.artifacts['artifacts'][0]['expired'] = True
        self.assert_runs('no candidate run')
        self.setUp()
        self.assert_runs('no candidate run', GITHUB_RUN_ID='7')

    def test_every_page_of_markers_is_searched(self):
        stale = {**self.artifacts['artifacts'][0], 'expired': True}
        self.extra = {self.listing_url: {'total_count': 101, 'artifacts': [stale] * 100},
                      self.listing_url.removesuffix('&page=1') + '&page=2': {'total_count': 101,
                                                                     'artifacts': self.artifacts['artifacts']}}
        self.assertEqual(self.decide(), dict.fromkeys(NAMES.split(), 'true'), self.log)

    def test_any_api_error_runs_everything(self):
        for url in self.answers():
            with self.subTest(url):
                self.assert_runs('HTTP 404', drop=(url,), GITHUB_EVENT_NAME='push', GITHUB_REF='refs/heads/dev')


class WorkflowTests(unittest.TestCase):
    def test_workflows_name_groups_whose_jobs_exist(self):
        for workflow in ('correctness.yml', 'benchmark-cachegrind.yml'):
            text = (WORKFLOWS / workflow).read_text()
            self.assertIn(f'WORKFLOW: {workflow}', text)
            self.assertEqual(text.count('name: ${{ steps.reuse.outputs.marker }}\n'), 1, 'one marker artifact per run')
            names = re.search(r'GROUP_NAMES: (.*)\n', text).group(1).split()
            # A matrix name such as "units (x64 shards ${{ matrix.shards }})" stands for any shard list.
            job_names = [re.sub(r'\$\{\{.*?\}\}', 'X', name) for name in re.findall(r'\n    name: (.*)\n', text)]
            for name in names:
                group = reuse.GROUPS[name]
                self.assertIn(f'      {name}: ${{{{ steps.reuse.outputs.{name} }}}}\n', text)
                self.assertIn(f'needs.reuse.outputs.{name} ', text)
                self.assertIn(f'TOOLS_{group.arch.upper()}: ${{{{ needs.tools-{group.arch}.outputs.versions }}}}', text)
                for pattern in group.jobs:
                    self.assertTrue(any(fnmatch.fnmatchcase(job, pattern) or fnmatch.fnmatchcase(f'{job} / phase', pattern)
                                        for job in job_names), (name, pattern))

    def test_cache_keys_are_the_ones_the_jobs_save(self):
        text = (WORKFLOWS / 'correctness.yml').read_text()
        prefix = 'compiler-archives-v1-${{ runner.os }}-'
        suffix = "-${{ hashFiles('scripts/ci_bootstrap.sh') }}\n"
        phase = (WORKFLOWS / 'correctness-phase.yml').read_text()
        self.assertIn(f'key: {prefix}${{{{ inputs.arch }}}}{suffix}', phase)
        for arch in ('x64', 'arm64'):
            self.assertIn(f'            {prefix}{arch}{suffix}', text)

    def test_tool_versions_cover_what_bootstrap_installs(self):
        bootstrap = (ROOT / 'scripts/ci_bootstrap.sh').read_text()
        versions = (ROOT / 'scripts/ci_tool_versions.sh').read_text()
        installed = re.search(r'apt-get (?:-o \S+ )*install --no-install-recommends -y (.*)\n', bootstrap).group(1).split()
        for package in installed:
            self.assertIn(package, versions)
        self.assertIn('extra-packages: valgrind', (WORKFLOWS / 'benchmark-cachegrind.yml').read_text())


if __name__ == '__main__':
    unittest.main()
