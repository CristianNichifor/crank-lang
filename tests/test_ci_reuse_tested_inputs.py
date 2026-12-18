"""Offline checks of when a push to dev may reuse its pull request's checks."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/ci_reuse_tested_tree.py'
WORKFLOWS = ROOT / '.github/workflows'
BASE = 'b' * 40
HEAD = 'c' * 40
CACHE = 'compiler-archives-v1-Linux-x64-abc'
GROUPS = 'phases=correctness (x64), correctness (arm64)\nkernel=kernel K0 checks (x64)\n'

# Answers "gh api --method GET URL" from a table; an unknown URL fails like a 404.
FAKE_GH = '''#!{python} -IS
import json, os, sys
assert sys.argv[1:4] == ["api", "--method", "GET"], sys.argv
answers = json.load(open(os.environ["GH_ANSWERS"]))
if sys.argv[4] not in answers:
    sys.exit("HTTP 404: " + sys.argv[4])
print(json.dumps(answers[sys.argv[4]]))
'''


class ReuseTestedTreeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        (self.repo / 'file').write_text('tested\n')
        self.commit = self.commit_all()
        self.tree = self.git('rev-parse', 'HEAD^{tree}')
        (self.root / 'bin').mkdir()
        gh = self.root / 'bin/gh'
        gh.write_text(FAKE_GH.replace('{python}', sys.executable))
        gh.chmod(0o755)
        self.use_marker(f'tested-tree-{self.tree}')

    def git(self, *arguments):
        return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                               '-c', 'commit.gpgsign=false', *arguments],
                              cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def commit_all(self):
        self.git('add', '.')
        self.git('commit', '-q', '-m', 'change')
        return self.git('rev-parse', 'HEAD')

    def use_marker(self, name, workflow='correctness.yml'):
        """A merged pull request whose run 7 left the marker NAME and passed."""
        self.jobs = [{'name': job, 'status': 'completed', 'conclusion': 'success'}
                     for job in ('correctness (x64)', 'correctness (arm64)', 'kernel K0 checks (x64)')]
        self.pull = {'number': 12, 'merged_at': '2026-12-12T00:00:00Z', 'merge_commit_sha': self.commit,
                     'base': {'ref': 'dev'}, 'head': {'sha': HEAD}}
        self.pulls_url = f'repos/o/r/commits/{self.commit}/pulls'
        self.caches_url = f'repos/o/r/actions/caches?key={CACHE}&ref=refs%2Fheads%2Fdev'
        self.jobs_url = 'repos/o/r/actions/runs/7/jobs?per_page=100'
        self.artifacts_url = f'repos/o/r/actions/runs/7/artifacts?name={name}'
        self.answers = {
            self.pulls_url: [self.pull],
            f'repos/o/r/actions/workflows/{workflow}/runs?event=pull_request&head_sha={HEAD}&per_page=100':
                {'workflow_runs': [{'id': 7, 'html_url': 'https://example.invalid/runs/7'}]},
            self.artifacts_url: {'artifacts': [{'name': name}]},
            self.caches_url: {'actions_caches': [{'key': CACHE}]},
            self.jobs_url: {'total_count': 3, 'jobs': self.jobs},
        }

    def decide(self, **overrides):
        answers, output = self.root / 'answers.json', self.root / 'output'
        answers.write_text(json.dumps(self.answers))
        output.write_text('')
        environment = {**os.environ, 'PATH': f"{self.root / 'bin'}:{os.environ['PATH']}", 'GH_ANSWERS': str(answers),
                       'GITHUB_OUTPUT': str(output), 'GITHUB_REPOSITORY': 'o/r', 'GITHUB_EVENT_NAME': 'push',
                       'GITHUB_SHA': self.commit, 'WORKFLOW': 'correctness.yml', 'CHECKS': GROUPS,
                       'CACHE_KEYS': CACHE + '\n', 'COMPARED_BASE': '', **overrides}
        result = subprocess.run([sys.executable, str(SCRIPT)], cwd=self.repo, env=environment,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.log = result.stdout
        return dict(line.split('=') for line in output.read_text().splitlines())

    def assert_runs_everything(self, reason, **overrides):
        self.assertEqual(self.decide(**overrides), {'phases': 'false', 'kernel': 'false'}, self.log)
        self.assertIn(reason, self.log)

    def test_same_tree_with_passed_checks_is_reused_and_named(self):
        self.assertEqual(self.decide(), {'phases': 'true', 'kernel': 'true'}, self.log)
        self.assertIn('https://example.invalid/runs/7', self.log)

    def test_only_a_push_reuses(self):
        self.assert_runs_everything('only a push', GITHUB_EVENT_NAME='pull_request')
        self.assert_runs_everything('only a push', GITHUB_EVENT_NAME='workflow_dispatch')

    def test_commit_must_be_the_merge_of_a_pull_request_into_dev(self):
        for change in ({'merged_at': None}, {'merge_commit_sha': HEAD}, {'base': {'ref': 'other'}}):
            with self.subTest(change):
                self.answers[self.pulls_url] = [{**self.pull, **change}]
                self.assert_runs_everything('is not the merge commit')
        self.answers[self.pulls_url] = []
        self.assert_runs_everything('is not the merge commit')

    def test_a_different_tree_runs_everything(self):
        (self.repo / 'file').write_text('another pull request landed first\n')
        self.commit = self.commit_all()
        self.answers[f'repos/o/r/commits/{self.commit}/pulls'] = [{**self.pull, 'merge_commit_sha': self.commit}]
        self.assert_runs_everything('HTTP 404')
        tree = self.git('rev-parse', 'HEAD^{tree}')
        self.answers[f'repos/o/r/actions/runs/7/artifacts?name=tested-tree-{tree}'] = {'artifacts': []}
        self.assert_runs_everything('tested this tree')

    def test_each_group_needs_every_job_present_and_successful(self):
        for conclusion, status in (('failure', 'completed'), ('skipped', 'completed'), ('cancelled', 'completed'),
                                   (None, 'in_progress')):
            with self.subTest(conclusion=conclusion):
                self.jobs[1].update(conclusion=conclusion, status=status)
                self.assertEqual(self.decide(), {'phases': 'false', 'kernel': 'true'}, self.log)
        del self.jobs[1]
        self.answers[self.jobs_url]['total_count'] = 2
        self.assertEqual(self.decide(), {'phases': 'false', 'kernel': 'true'}, self.log)

    def test_unfinished_kernel_checks_run_again_alone(self):
        self.jobs[2].update(conclusion=None, status='in_progress')
        self.assertEqual(self.decide(), {'phases': 'true', 'kernel': 'false'}, self.log)

    def test_a_cut_job_list_runs_everything(self):
        self.answers[self.jobs_url]['total_count'] = 101
        self.assert_runs_everything('more jobs than one page')

    def test_a_cache_only_dev_can_fill_runs_everything(self):
        self.answers[self.caches_url] = {'actions_caches': [{'key': CACHE + '-longer'}]}
        self.assert_runs_everything('dev has no cache')

    def test_any_api_error_runs_everything(self):
        for url in list(self.answers):
            with self.subTest(url):
                answer = self.answers.pop(url)
                self.assert_runs_everything('HTTP 404')
                self.answers[url] = answer

    def test_compared_base_is_part_of_the_marker(self):
        name = f'tested-tree-{self.tree}-base-{BASE}'
        printed = subprocess.run([sys.executable, str(SCRIPT), '--marker'], cwd=self.repo, check=True,
                                 env={**os.environ, 'COMPARED_BASE': BASE}, capture_output=True, text=True).stdout
        self.assertEqual(printed.strip(), name)
        self.use_marker(name)
        self.assertEqual(self.decide(COMPARED_BASE=BASE), {'phases': 'true', 'kernel': 'true'}, self.log)
        self.assert_runs_everything('HTTP 404', COMPARED_BASE='d' * 40)

    def test_workflows_ask_for_jobs_that_exist(self):
        for workflow in ('correctness.yml', 'benchmark-cachegrind.yml'):
            text = (WORKFLOWS / workflow).read_text()
            self.assertIn(f'WORKFLOW: {workflow}', text)
            block = re.search(r'CHECKS: \|\n((?: {12}\S.*\n)+)', text).group(1)
            for line in block.splitlines():
                for job in line.partition('=')[2].split(','):
                    self.assertIn(f'    name: {job.strip()}\n', text)

    def test_cache_keys_are_the_ones_the_jobs_save(self):
        text = (WORKFLOWS / 'correctness.yml').read_text()
        prefix = 'compiler-archives-v1-${{ runner.os }}-'
        suffix = "-${{ hashFiles('scripts/ci_bootstrap.sh') }}\n"
        phase = (WORKFLOWS / 'correctness-phase.yml').read_text()
        self.assertIn(f'key: {prefix}${{{{ inputs.arch }}}}{suffix}', phase)
        for arch in ('x64', 'arm64'):
            self.assertIn(f'            {prefix}{arch}{suffix}', text)


if __name__ == '__main__':
    unittest.main()
