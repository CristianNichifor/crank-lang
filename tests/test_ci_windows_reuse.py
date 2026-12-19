"""Exercise the Windows shadow proof without network access or Git writes."""
import copy
import hashlib
import io
import json
import zipfile
import unittest
from unittest.mock import patch

from scripts import ci_windows_reuse as reuse


class WindowsReuseTests(unittest.TestCase):
    def setUp(self):
        self.head = 'a' * 40
        self.current = 'b' * 40
        self.trusted = 'c' * 40
        self.tested = 'd' * 40
        run = dict(repository={'id': 42}, head_repository={'id': 42}, path=reuse.WORKFLOW,
                   event='pull_request', head_branch='feature', run_attempt=1, id=1,
                   head_sha=self.head, status='completed', conclusion='success')
        tools = dict.fromkeys(reuse.TOOLS, 'version')
        tools.update(dict.fromkeys(reuse.EXECUTABLES, 'c' * 64 + ' ' + 'd' * 64))
        tools.update(runner_arch='X64', checkout_digest='a' * 64, environment_digest='b' * 64,
                     pip_freeze='e' * 64)
        unit = '<testsuites><testsuite tests="1" failures="0" errors="0"><testcase name="test"/></testsuite></testsuites>'
        corpus = ('1 files with tests on win32; backends: interpreter, wasm, direct-wasm\n'
                  'SKIP backend native for 1 files: known gap\n'
                  'ok   tests/pass/a.crk [interpreter]  0.1s\n'
                  'ok   tests/pass/a.crk [wasm]  0.1s\n'
                  'ok   tests/pass/a.crk [direct-wasm]  0.1s\n'
                  '3 of 3 runs passed; 1 file runs skipped by named backend gaps\nfailed: none')
        jobs, receipts = [], {}
        for index, (name, step) in enumerate(reuse.JOBS.items()):
            jobs.append(dict(name=name, id=index, run_id=1, run_attempt=1, status='completed', conclusion='success',
                             labels=['windows-latest'],
                             steps=[dict(name=label, status='completed', conclusion='success')
                                    for label in (step, 'Keep the report')]))
            receipts[name] = dict(run_id=1, job_id=index, attempt=1, commit=self.tested,
                                  tools=copy.deepcopy(tools), report=unit if name.startswith('units') else corpus)
        self.evidence = {'prior': dict(run=run, commit=self.tested, jobs={'total_count': 5, 'jobs': jobs}, receipts=receipts),
                         'current': dict(run=dict(run, event='push', id=2, head_branch='dev', head_sha=self.current),
                                         commit=self.current, tools={name: copy.deepcopy(tools) for name in reuse.JOBS})}
        self.unit_name = next(iter(reuse.JOBS))

    def git_object(self, commit, suffix):
        if suffix == '^2':
            return self.head
        if suffix == '^{tree}':
            return 'tree'
        return 'workflow'

    def verdict(self, expected, reason):
        with patch.object(reuse, 'git_object', side_effect=self.git_object):
            result, actual = reuse.verify(self.evidence, 42, self.trusted)
        self.assertEqual(result, expected, actual)
        self.assertIn(reason, actual)

    def test_downloaded_artifact_binding(self):
        prior = self.evidence['prior']
        for job in prior['jobs']['jobs']:
            name = job['name']
            with self.subTest(name=name):
                receipt = prior['receipts'][name]
                stamp = dict(format='crank.windows-fingerprint.v1', job=name, run_id=1,
                             attempt=1, commit=self.tested, tools=receipt['tools'])
                stream = io.BytesIO()
                with zipfile.ZipFile(stream, 'w') as bundle:
                    bundle.writestr('fingerprint.json', json.dumps(stamp))
                    bundle.writestr('junit.xml' if name.startswith('units') else 'corpus.log', receipt['report'])
                archive = stream.getvalue()
                part = f"units-{job['id']}" if name.startswith('units') else 'corpus-0'
                artifact = dict(name=f'platform-{part}-windows-1-1', expired=False,
                                digest='sha256:' + hashlib.sha256(archive).hexdigest(),
                                workflow_run=dict(id=1, head_sha=self.head, repository_id=42, head_repository_id=42))

                def read(metadata=artifact, data=archive, commit=self.tested):
                    return reuse.artifact_receipt(prior['run'], job, metadata, data, commit, 42)

                self.assertEqual(read(), receipt)
                with self.assertRaisesRegex(ValueError, 'digest'):
                    read(data=archive + b'changed')
                with self.assertRaisesRegex(ValueError, 'identity'):
                    read(commit=self.current)
                for changed in (dict(artifact, expired=True), dict(artifact, name='other'),
                                dict(artifact, workflow_run=dict(artifact['workflow_run'], id=2))):
                    with self.assertRaisesRegex(ValueError, 'provenance'):
                        read(metadata=changed)

    def test_exact_pr_to_dev_shadow_match(self):
        self.verdict(True, 'shadow only')

    def test_run_provenance(self):
        for field, value, reason in [('run_attempt', 2, 'reruns'), ('path', 'other', 'workflow'),
                                     ('head_repository', {'id': 99}, 'repository'),
                                     ('event', 'workflow_dispatch', 'event'), ('conclusion', 'failure', 'succeed')]:
            with self.subTest(field=field):
                original = self.evidence['prior']['run'][field]
                self.evidence['prior']['run'][field] = value
                self.verdict(False, reason)
                self.evidence['prior']['run'][field] = original

    def test_source_and_workflow_objects(self):
        for suffix, reason in [('^{tree}', 'tracked tree'), (':' + reuse.WORKFLOW, 'workflow')]:
            with self.subTest(suffix=suffix):
                def objects(commit, field):
                    return 'other' if commit == self.current and field == suffix else self.git_object(commit, field)
                with patch.object(reuse, 'git_object', side_effect=objects):
                    result, actual = reuse.verify(self.evidence, 42, self.trusted)
                self.assertFalse(result)
                self.assertIn(reason, actual)

    def test_missing_shard_or_skipped_step(self):
        jobs = self.evidence['prior']['jobs']['jobs']
        missing = jobs.pop(0)
        self.verdict(False, 'job inventory')
        jobs.append(missing)
        missing['steps'][0]['conclusion'] = 'skipped'
        self.verdict(False, 'test or report step')

    def test_duplicate_job(self):
        self.evidence['prior']['jobs']['jobs'][0] = self.evidence['prior']['jobs']['jobs'][1]
        self.verdict(False, 'job inventory')

    def test_runner_label_and_pull_request_parent(self):
        job = self.evidence['prior']['jobs']['jobs'][0]
        job['labels'] = ['self-hosted']
        self.verdict(False, 'runner label')
        job['labels'] = ['windows-latest']
        self.evidence['prior']['run']['head_sha'] = self.current
        self.verdict(False, 'PR checkout parent')

    def test_malformed_git_object_is_rejected_before_running_git(self):
        with patch.object(reuse.subprocess, 'check_output') as command:
            with self.assertRaisesRegex(ValueError, 'invalid commit'):
                reuse.git_object('--help', '^{tree}')
            command.assert_not_called()

    def test_missing_tool_and_different_tools(self):
        tools = self.evidence['current']['tools'][self.unit_name]
        tools.pop('lld_link')
        self.verdict(False, 'tool evidence')
        tools['lld_link'] = 'd' * 64 + ' ' + 'd' * 64
        self.verdict(False, 'differs')

    def test_receipt_must_belong_to_actual_job(self):
        self.evidence['prior']['receipts'][self.unit_name]['job_id'] = 999
        self.verdict(False, 'provenance')

    def test_missing_or_failed_report(self):
        receipt = self.evidence['prior']['receipts'][self.unit_name]
        receipt['report'] = '<testsuite tests="1" failures="0" errors="0"/>'
        self.verdict(False, 'JUnit report')
        receipt['report'] = '<testsuite tests="1" failures="0" errors="0" skipped="1"><testcase><skipped/></testcase></testsuite>'
        self.verdict(False, 'no successful unit test')

    def test_unreconciled_junit_counts_require_fresh_tests(self):
        receipt = self.evidence['prior']['receipts'][self.unit_name]
        report = receipt['report']
        receipt['report'] = report.replace('tests="1"', 'tests="2854"')
        self.verdict(False, 'declares 2854 tests but lists 1 cases')
        receipt['report'] = report.replace('tests="1"', 'tests="1" skipped="1"')
        self.verdict(False, 'skip count differs')

    def test_corpus_missing_result(self):
        receipt = self.evidence['prior']['receipts']['corpus (windows-latest)']
        receipt['report'] = receipt['report'].replace('ok   tests/pass/a.crk [wasm]  0.1s\n', '')
        self.verdict(False, 'missing corpus results')


if __name__ == '__main__':
    unittest.main()
