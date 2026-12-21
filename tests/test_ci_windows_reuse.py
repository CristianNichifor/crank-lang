"""Exercise the Windows shadow proof without network access or Git writes."""
import copy
import hashlib
import io
import json
import zipfile
import unittest
from unittest.mock import patch

from scripts import ci_windows_audit as audit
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
        corpus = ('1 files with tests on win32; backends: interpreter, native, wasm, direct-wasm\n'
                  'ok   tests/pass/a.crk [native] 0.1 s\n'
                  'ok   tests/pass/a.crk [interpreter] 0.1 s\n'
                  'ok   tests/pass/a.crk [wasm] 0.1 s\n'
                  'ok   tests/pass/a.crk [direct-wasm] 0.1 s\n'
                  '4 of 4 runs passed; 0 file runs skipped by named backend gaps')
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

    def audit_responses(self, *, fingerprints=True):
        prior = self.evidence['prior']
        path = 'repos/owner/repo/actions/runs/1'
        files = []
        responses = {'repos/owner/repo': {'id': 42}, path: prior['run'],
                     path + '/jobs?per_page=100': prior['jobs'],
                     path + '/artifacts?per_page=100': dict(total_count=5, artifacts=files)}
        for aid, (name, receipt) in enumerate(prior['receipts'].items(), 1):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w') as bundle:
                if fingerprints:
                    stamp = dict(format='crank.windows-fingerprint.v1', job=name, run_id=1,
                                 attempt=1, commit=self.tested, tools=receipt['tools'])
                    bundle.writestr('fingerprint.json', json.dumps(stamp))
                bundle.writestr('junit.xml' if name.startswith('units') else 'corpus.log', receipt['report'])
            archive = stream.getvalue()
            responses[f'repos/owner/repo/actions/artifacts/{aid}/zip'] = archive
            files.append(dict(id=aid, name=reuse.artifact_name(prior['run'], name), expired=False,
                              size_in_bytes=len(archive), digest='sha256:' + hashlib.sha256(archive).hexdigest(),
                              workflow_run=dict(id=1, head_sha=self.head, repository_id=42, head_repository_id=42)))
        return responses

    def audit(self, responses):
        def gh(command, **kwargs):
            self.assertEqual(command[:-1], ['gh', 'api', '--hostname', 'github.com', '--method', 'GET'])
            value = responses[command[-1]]
            return value if isinstance(value, bytes) else json.dumps(value).encode()

        with patch.object(audit.subprocess, 'check_output', side_effect=gh):
            return audit.audit('owner/repo', 1)

    def test_audit_never_authorizes_reuse(self):
        result = self.audit(self.audit_responses())
        self.assertFalse(result['reuse_authorized'])
        self.assertEqual(result['issues'], [])
        self.assertEqual(set(result['jobs']), set(reuse.JOBS))
        for row in result['jobs'].values():
            self.assertTrue(row['digest_verified'] and row['report_verified'])
            self.assertEqual(row['issues'], [])
            self.assertEqual(row['claimed_commit'], self.tested)

    def test_full_platform_runs_are_auditable_but_not_reusable(self):
        for event in ('schedule', 'workflow_dispatch'):
            with self.subTest(event=event):
                self.evidence['prior']['run'].update(event=event, head_branch='dev')
                result = self.audit(self.audit_responses(fingerprints=False))
                self.assertFalse(result['reuse_authorized'])
                self.assertEqual(set(result['jobs']), set(reuse.JOBS))
                for row in result['jobs'].values():
                    self.assertTrue(row['digest_verified'] and row['report_verified'])
                    self.assertEqual(row['issues'], ['missing fingerprint.json'])
                self.verdict(False, 'unsupported event')
                prior = self.evidence['prior']
                responses = self.audit_responses()
                artifact = responses['repos/owner/repo/actions/runs/1/artifacts?per_page=100']['artifacts'][0]
                data = responses['repos/owner/repo/actions/artifacts/1/zip']
                with self.assertRaisesRegex(ValueError, 'unsupported event'):
                    reuse.artifact_receipt(prior['run'], prior['jobs']['jobs'][0], artifact, data, self.tested, 42)

    def test_audit_keeps_identity_and_inventory_checks(self):
        run = self.evidence['prior']['run']
        run.update(event='schedule', head_branch='dev')
        for change, reason in (({'run_attempt': 2}, 'reruns'), ({'path': 'other'}, 'workflow'),
                               ({'head_repository': {'id': 99}}, 'repository'),
                               ({'event': 'pull_request_target'}, 'unsupported event')):
            with self.subTest(change=change), patch.dict(run, change):
                with self.assertRaisesRegex(ValueError, reason):
                    self.audit(self.audit_responses())
        run.update(event='pull_request')
        self.evidence['prior']['jobs'] = dict(total_count=1, jobs=[dict(name='focused (windows-latest)')])
        with self.assertRaisesRegex(ValueError, 'job inventory'):
            self.audit(self.audit_responses())

    def test_audit_reports_missing_stamp_and_bad_totals_together(self):
        self.evidence['prior']['receipts'][self.unit_name]['report'] = (
            '<testsuite tests="3" errors="0" failures="0"><testcase/></testsuite>')
        rows = self.audit(self.audit_responses(fingerprints=False))['jobs']
        self.assertEqual(rows[self.unit_name]['issues'],
                         ['missing fingerprint.json', 'JUnit report declares 3 tests but lists 1 cases'])
        self.assertTrue(all('missing fingerprint.json' in row['issues'] for row in rows.values()))

    def test_audit_checks_inventory_and_digest_before_unzipping(self):
        responses = self.audit_responses()
        responses['repos/owner/repo/actions/artifacts/1/zip'] = b'changed'
        row = self.audit(responses)['jobs'][self.unit_name]
        self.assertFalse(row['digest_verified'])
        self.assertEqual(row['issues'], ['artifact digest differs'])
        self.evidence['prior']['jobs']['jobs'].pop()
        with self.assertRaisesRegex(ValueError, 'job inventory'):
            self.audit(responses)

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

    def test_corpus_rejects_unexpected_lines_and_wrong_skips(self):
        receipt = self.evidence['prior']['receipts']['corpus (windows-latest)']
        report = receipt['report']
        for changed in (report + '\nfailed: tests/pass/b.crk [wasm]',
                        report.replace('ok   tests/pass/a.crk [wasm]', 'FAIL tests/pass/a.crk [wasm]'),
                        report.replace('[native]', '[wasm]'),
                        report.replace('0 file runs skipped', '1 file runs skipped'),
                        report.replace('a.crk [native]', 'b.crk [native]'),
                        report.replace('4 of 4', '3 of 4')):
            receipt['report'] = changed
            with self.subTest(report=changed):
                self.verdict(False, 'test afresh')

    def test_windows_corpus_requires_native_and_all_other_backends(self):
        from scripts import ci_platform_corpus as corpus
        path = corpus.ROOT / 'tests/pass/a.crk'
        log = io.StringIO()
        with (patch.object(corpus.sys, 'platform', 'win32'),
              patch.object(corpus.sys, 'argv', ['corpus', '--jobs', '1']),
              patch.object(corpus, 'files_with_tests', return_value=[path]),
              patch.object(corpus, 'run', side_effect=lambda f, b: (f, b, unittest.mock.Mock(returncode=0), 0.1)),
              patch('sys.stdout', log)):
            self.assertEqual(corpus.main(), 0)
        reuse.check_report('corpus (windows-latest)', log.getvalue())
        self.assertIn('[native]', log.getvalue())

    def test_corpus_missing_result(self):
        receipt = self.evidence['prior']['receipts']['corpus (windows-latest)']
        receipt['report'] = receipt['report'].replace('ok   tests/pass/a.crk [wasm] 0.1 s\n', '')
        self.verdict(False, 'missing corpus results')


if __name__ == '__main__':
    unittest.main()
