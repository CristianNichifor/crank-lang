"""Offline checks of when a job group may reuse an earlier run of the same inputs."""
import fnmatch
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/ci_reuse_tested_inputs.py'
WORKFLOWS = ROOT / '.github/workflows'
sys.path.insert(0, str(SCRIPT.parent))
import ci_reuse_tested_inputs as reuse  # noqa: E402

CACHE = 'compiler-archives-v1-Linux-x64-abc'
NAMES = 'units-x64 kernel'
FILES = ('crank_lang/compiler.py', 'tests/test_compiler.py', 'tests/pass/a.crk', 'docs/guide.md',
         'docs/guides/portability.md', 'README.md', 'benchmarks/kv.crk', 'tools/bench/programs.py',
         'scripts/bench_cachegrind.py', '.github/workflows/correctness.yml',
         '.github/workflows/benchmark-cachegrind.yml', '.github/workflows/format.yml')

# Answers "gh api --method GET URL" from a table; an unknown URL fails like a 404.
FAKE_GH = '''#!{python} -IS
import json, os, sys
assert sys.argv[1:4] == ["api", "--method", "GET"], sys.argv
answers = json.load(open(os.environ["GH_ANSWERS"]))
if sys.argv[4] not in answers:
    sys.exit("HTTP 404: " + sys.argv[4])
print(json.dumps(answers[sys.argv[4]]))
'''


class InputKeyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.git('init', '-q')
        for name in FILES:
            self.write(name, 'first\n')
        self.commit_all()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)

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

    def keys(self, base=''):
        return {name: reuse.key(name, base=base) for name in ('units-x64', 'corpus-x64', 'wasmtime-x64', 'kernel')}

    def changed_groups(self, name):
        before = self.keys()
        self.write(name, 'second\n')
        self.commit_all()
        after = self.keys()
        return sorted(group for group in before if before[group] != after[group])

    def test_patterns_keep_single_stars_in_one_directory(self):
        self.assertTrue(reuse.selected('README.md', ['-**', '+*.md']))
        self.assertFalse(reuse.selected('docs/guide.md', ['-**', '+*.md']))
        self.assertTrue(reuse.selected('docs/a/b.md', ['+docs/**']))
        self.assertFalse(reuse.selected('docs/a/b.md', ['+**', '-docs/**']))
        self.assertTrue(reuse.selected('scripts/bench_x.py', ['-**', '+scripts/bench_*']))

    def test_compiler_change_changes_every_key(self):
        self.assertEqual(self.changed_groups('crank_lang/compiler.py'),
                         ['corpus-x64', 'kernel', 'units-x64', 'wasmtime-x64'])

    def test_docs_and_benchmarks_change_only_what_reads_them(self):
        self.assertEqual(self.changed_groups('docs/guide.md'), ['units-x64'])
        self.assertEqual(self.changed_groups('README.md'), ['units-x64'])
        self.assertEqual(self.changed_groups('benchmarks/kv.crk'), ['units-x64'])
        self.assertEqual(self.changed_groups('scripts/bench_cachegrind.py'), ['units-x64'])
        self.assertEqual(self.changed_groups('.github/workflows/benchmark-cachegrind.yml'), ['units-x64'])
        self.assertEqual(self.changed_groups('docs/guides/portability.md'), ['units-x64', 'wasmtime-x64'])

    def test_own_workflow_and_tests_are_inputs(self):
        self.assertEqual(self.changed_groups('.github/workflows/correctness.yml'),
                         ['corpus-x64', 'kernel', 'units-x64', 'wasmtime-x64'])
        self.assertEqual(self.changed_groups('tests/test_compiler.py'),
                         ['corpus-x64', 'kernel', 'units-x64', 'wasmtime-x64'])

    def test_each_group_and_architecture_has_its_own_key(self):
        self.assertEqual(len(set(self.keys().values())), 4)
        self.assertNotEqual(reuse.key('units-x64'), reuse.key('units-arm64'))

    def test_cachegrind_key_reads_benchmarks_and_the_base_but_not_tests(self):
        base = self.git('rev-parse', 'HEAD')
        first = reuse.key('cachegrind', base=base)
        self.write('tests/test_compiler.py', 'second\n')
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
        with self.assertRaisesRegex(reuse.Doubt, 'not in the checkout'):
            reuse.key('cachegrind', base='d' * 40)


class ReuseDecisionTests(InputKeyTests):
    def setUp(self):
        super().setUp()
        self.root = self.repo.parent / (self.repo.name + '-tools')
        (self.root / 'bin').mkdir(parents=True)
        self.addCleanup(subprocess.run, ['rm', '-rf', str(self.root)])
        gh = self.root / 'bin/gh'
        gh.write_text(FAKE_GH.replace('{python}', sys.executable))
        gh.chmod(0o755)
        self.jobs = [{'name': name, 'status': 'completed', 'conclusion': 'success'}
                     for name in ('units (x64 shards 0 4 8) / phase', 'units (x64 shards 1 5 9) / phase',
                                  'kernel K0 checks (x64)', 'kernel check cache (x64)')]
        self.caches_url = f'repos/o/r/actions/caches?key={CACHE}&ref=refs%2Fheads%2Fdev'
        self.answers = {self.caches_url: {'actions_caches': [{'key': CACHE}]}}
        self.run_with(7)

    def run_with(self, run_id, path='.github/workflows/correctness.yml', jobs=None, **origin):
        """Run RUN_ID of PATH left both markers of this checkout and lists JOBS."""
        for name in NAMES.split():
            url = f'repos/o/r/actions/artifacts?name={reuse.marker(name, reuse.key(name))}&per_page=100'
            artifacts = self.answers.setdefault(url, {'artifacts': []})['artifacts']
            artifacts.append({'name': reuse.marker(name, reuse.key(name)), 'expired': False,
                              'workflow_run': {'id': run_id, 'repository_id': 1, 'head_repository_id': 1,
                                               **origin}})
        self.answers[f'repos/o/r/actions/runs/{run_id}'] = {
            'id': run_id, 'path': path, 'html_url': f'https://example.invalid/runs/{run_id}'}
        self.answers[f'repos/o/r/actions/runs/{run_id}/jobs?per_page=100'] = {
            'total_count': len(jobs or self.jobs), 'jobs': jobs or self.jobs}

    def decide(self, **overrides):
        answers, output = self.root / 'answers.json', self.root / 'output'
        answers.write_text(json.dumps(self.answers))
        output.write_text('')
        environment = {**os.environ, 'PATH': f"{self.root / 'bin'}:{os.environ['PATH']}", 'GH_ANSWERS': str(answers),
                       'GITHUB_OUTPUT': str(output), 'GITHUB_REPOSITORY': 'o/r', 'GITHUB_EVENT_NAME': 'push',
                       'GITHUB_REF': 'refs/heads/dev', 'GITHUB_RUN_ID': '99', 'WORKFLOW': 'correctness.yml',
                       'GROUP_NAMES': NAMES, 'CACHE_KEYS': CACHE + '\n', 'DOCS_ONLY': 'false', 'BASE': '',
                       **overrides}
        result = subprocess.run([sys.executable, str(SCRIPT)], cwd=self.repo, env=environment,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.log = result.stdout
        written = dict(line.split('=', 1) for line in output.read_text().splitlines())
        self.markers = {name: written.pop(f'marker-{name}') for name in environment['GROUP_NAMES'].split()}
        return written

    def assert_runs_everything(self, reason, **overrides):
        self.assertEqual(self.decide(**overrides), {'units-x64': 'false', 'kernel': 'false'}, self.log)
        self.assertIn(reason, self.log)

    def test_same_inputs_with_passed_jobs_are_reused_and_named(self):
        for event in ('push', 'pull_request'):
            with self.subTest(event):
                self.assertEqual(self.decide(GITHUB_EVENT_NAME=event), {'units-x64': 'true', 'kernel': 'true'})
                self.assertIn('reused from run 7, https://example.invalid/runs/7', self.log)
                self.assertEqual(self.markers['kernel'], reuse.marker('kernel', reuse.key('kernel')))

    def test_only_a_pull_request_or_a_push_to_dev_reuses(self):
        self.assert_runs_everything('tests afresh', GITHUB_EVENT_NAME='workflow_dispatch')
        self.assert_runs_everything('only a push to dev', GITHUB_REF='refs/heads/bench/x')

    def test_a_docs_only_pull_request_leaves_no_marker(self):
        self.decide(GITHUB_EVENT_NAME='pull_request', DOCS_ONLY='true')
        self.assertEqual(self.markers, {'units-x64': '', 'kernel': ''})

    def test_other_inputs_run(self):
        self.write('crank_lang/compiler.py', 'second\n')
        self.commit_all()
        self.assert_runs_everything('HTTP 404')

    def test_a_group_needs_every_job_present_and_successful(self):
        for conclusion, status in (('failure', 'completed'), ('skipped', 'completed'), ('cancelled', 'completed'),
                                   (None, 'in_progress')):
            with self.subTest(conclusion=conclusion):
                self.jobs[1].update(conclusion=conclusion, status=status)
                self.run_with(7)
                self.assertEqual(self.decide(), {'units-x64': 'false', 'kernel': 'true'}, self.log)
        self.run_with(7, jobs=self.jobs[2:])
        self.assertEqual(self.decide(), {'units-x64': 'false', 'kernel': 'true'}, self.log)

    def test_an_older_green_run_is_found_past_a_red_one(self):
        red = [{**job, 'conclusion': 'failure'} for job in self.jobs]
        for url, value in self.answers.items():
            if 'artifacts?' in url:
                value['artifacts'].reverse()
        self.run_with(8, jobs=red)
        for url, value in self.answers.items():
            if 'artifacts?' in url:
                value['artifacts'].reverse()
        self.assertEqual(self.decide(), {'units-x64': 'true', 'kernel': 'true'}, self.log)
        self.assertIn('runs/7', self.log)

    def test_untrusted_or_unrelated_runs_are_ignored(self):
        for change in ({'head_repository_id': 2}, {'id': 99}):
            with self.subTest(change):
                self.setUp()
                for url, value in self.answers.items():
                    if 'artifacts?' in url:
                        value['artifacts'][0]['workflow_run'].update(change)
                self.assert_runs_everything('no green run left')
        self.setUp()
        for url, value in self.answers.items():
            if 'artifacts?' in url:
                value['artifacts'][0]['expired'] = True
        self.assert_runs_everything('no green run left')
        self.setUp()
        self.run_with(7, path='.github/workflows/other.yml')
        self.assert_runs_everything('no green run left')

    def test_a_cut_job_list_runs_the_group(self):
        self.answers['repos/o/r/actions/runs/7/jobs?per_page=100']['total_count'] = 101
        self.assert_runs_everything('more jobs than one page')

    def test_a_push_needs_the_caches_only_dev_can_fill(self):
        self.answers[self.caches_url] = {'actions_caches': [{'key': CACHE + '-longer'}]}
        self.assert_runs_everything('dev has no cache')
        self.assertEqual(self.decide(GITHUB_EVENT_NAME='pull_request'), {'units-x64': 'true', 'kernel': 'true'})

    def test_any_api_error_runs_everything(self):
        for url in list(self.answers):
            with self.subTest(url):
                answer = self.answers.pop(url)
                self.assert_runs_everything('HTTP 404')
                self.answers[url] = answer

    def test_a_group_without_a_base_runs_and_leaves_no_marker(self):
        written = self.decide(GROUP_NAMES='cachegrind kernel', GITHUB_EVENT_NAME='pull_request')
        self.assertEqual(written, {'cachegrind': 'false', 'kernel': 'true'}, self.log)
        self.assertEqual(self.markers['cachegrind'], '')
        self.assertIn('no base commit', self.log)


class WorkflowTests(unittest.TestCase):
    def test_workflows_name_groups_whose_jobs_exist(self):
        for workflow in ('correctness.yml', 'benchmark-cachegrind.yml'):
            text = (WORKFLOWS / workflow).read_text()
            self.assertIn(f'WORKFLOW: {workflow}', text)
            names = re.search(r'GROUP_NAMES: (.*)\n', text).group(1).split()
            # A matrix name such as "units (x64 shards ${{ matrix.shards }})" stands for any shard list.
            job_names = [re.sub(r'\$\{\{.*?\}\}', 'X', name) for name in re.findall(r'\n    name: (.*)\n', text)]
            for name in names:
                self.assertIn(f'      {name}: ${{{{ steps.reuse.outputs.{name} }}}}\n', text)
                self.assertIn(f'name: ${{{{ steps.reuse.outputs.marker-{name} }}}}\n', text)
                self.assertIn(f'needs.reuse.outputs.{name} ', text)
                for pattern in reuse.GROUPS[name].jobs:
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

    def test_input_rules_name_paths_that_exist(self):
        tracked = subprocess.run(['git', 'ls-files'], cwd=ROOT, check=True, capture_output=True,
                                 text=True).stdout.splitlines()
        for name, rules in reuse.INPUTS.items():
            for rule in rules:
                with self.subTest(name=name, rule=rule):
                    self.assertTrue(any(reuse.pattern_regex(rule[1:]).match(path) for path in tracked))


if __name__ == '__main__':
    unittest.main()
