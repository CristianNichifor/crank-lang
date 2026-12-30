"""The effects CLI reports lowered-IR summaries without executing programs."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class FunctionEffectsCliTests(unittest.TestCase):
    def run_cli(self, source_text):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'program.crk'
            source.write_text(source_text)
            return subprocess.run([sys.executable, ROOT / 'crank', 'effects', source],
                                  capture_output=True, text=True, timeout=20)

    def test_valid_report_is_deterministic_and_observational(self):
        source = 'fn scalar(x:i32)->i32 {return x} fn main()->i32 {return 0}'
        first = self.run_cli(source)
        second = self.run_cli(source)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        report = json.loads(first.stdout)
        self.assertEqual((report['schema'], report['version']), ('uni.function_effects', 3))
        self.assertIn('Informational', report['scope'])
        self.assertEqual(sorted(report['functions']), ['main', 'scalar'])
        self.assertFalse(report['functions']['scalar']['may_mutable_state'])
        self.assertEqual(report['functions']['scalar']['uses'], {})

    def test_every_spawn_names_its_batch_or_why_the_caller_runs_it(self):
        result = self.run_cli('''error Error { include task.Error, Odd = "odd" }
fn count(n: i64) -> i64 {
    mut sum: i64 = 0
    for i in 0..n { sum += i }
    return sum
}
fn shown(n: i64) -> i64 {
    print(n)
    return count(n)
}
fn shorter(n: i64) -> i64 { return n + 1 }
fn odd(n: i64) -> Error!i64 {
    if n == 1 { fail Error.Odd }
    return count(n)
}
fn work(host: ref Host, limit: i64) -> Error!void {
    try task_scope tasks = task.scope(task.parallel(host), task.Policy.join_all) {
        let a = try spawn tasks, count(limit)
        let b = try spawn tasks, count(limit)
        print("waits")
        let c = try spawn tasks, count(limit)
        print("waits")
        let d = try spawn tasks, shown(4)
        let e = try spawn tasks, shorter(5)
        let tiny = try spawn tasks, fixed(5)
        let local = try spawn tasks, count(4)
    }
    try task_scope quick = task.scope(task.parallel(host), task.Policy.fail_fast) {
        let f = try spawn quick, odd(6)
        let g = try spawn quick, odd(7)
    }
    try task_scope alone = task.scope(task.sequential(), task.Policy.join_all) {
        let h = try spawn alone, count(8)
    }
}
fn fixed(n: i64) -> i64 {
    mut total = n
    for i in 0..4 { total += i as i64 }
    return total
}
fn main(host: Host) { work(ref host, 1) catch |e| print(error_message(e)) }
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        tasks = {entry['task']: entry for entry in json.loads(result.stdout)['tasks']}
        self.assertEqual([tasks[name].get('beside') for name in 'ab'], [['b'], ['a']])
        self.assertEqual(tasks['a']['runs'], 'pool')
        self.assertEqual(tasks['tiny']['runs'], 'caller')
        self.assertEqual(tasks['tiny']['because'], tasks['e']['because'])
        self.assertEqual(tasks['local']['runs'], 'caller')
        self.assertEqual(tasks['local']['because'], tasks['e']['because'])
        self.assertEqual({name: tasks[name]['because'] for name in 'cdefgh'}, {
            'c': 'line 22 waits for it, and no other task is spawned before that',
            'd': 'it calls print on line 8',
            'e': 'it is so short that the pool costs more than it',
            'f': 'when it fails, a later task does not run',
            'g': 'a task before it can fail or cancel the scope, and then it does not run',
            'h': 'the scope has the executor task.sequential()'})
        self.assertEqual({tasks[name]['runs'] for name in 'cdefgh'}, {'caller'})

    def test_deadline_groups_only_describe_complete_eligible_scopes(self):
        text = (ROOT / 'tests/fixtures/task-file-deadline-group.crk').read_text()
        for source, eligible in ((text, True), (text.replace('let third', 'print(1) let third'), False)):
            with self.subTest(eligible=eligible):
                result = self.run_cli(source)
                self.assertEqual(result.returncode, 0, result.stderr)
                entries = json.loads(result.stdout)['tasks']
                self.assertEqual([entry['task'] for entry in entries], ['first', 'second', 'third'])
                for entry in entries:
                    self.assertEqual(entry['runs'], 'caller')
                    self.assertEqual('conditional' in entry, eligible)
                    if eligible:
                        condition = entry['conditional']
                        self.assertTrue(condition['deadline'])
                        self.assertIn('--file-read-deadlines', condition['condition'])
                        self.assertEqual(condition['fallback'], 'caller in spawn order')
                        self.assertEqual(condition['companions'],
                                         [dict(task=peer['task'], line=peer['line'])
                                          for peer in entries if peer is not entry])

    def test_read_candidates_identify_scoped_peers_and_keep_caller_scheduling(self):
        # The program opens real files when run. Effects must only inspect it.
        source = (ROOT / 'tests/fixtures/task-file-read-branches.crk').read_text()
        result = self.run_cli(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, self.run_cli(source).stdout)
        tasks = json.loads(result.stdout)['tasks']
        self.assertEqual(len(tasks), 4)
        for index, entry in enumerate(tasks):
            peer = tasks[index ^ 1]
            self.assertEqual(entry['runs'], 'caller')
            self.assertIn('because', entry)
            self.assertNotIn('beside', entry)
            self.assertNotIn('file_pair_excluded', entry)
            candidate = entry['conditional']
            self.assertEqual(candidate['kind'], 'guarded_file_read_pair')
            self.assertEqual(candidate['companion'], peer['task'])
            self.assertEqual(candidate['companion_line'], peer['line'])
            self.assertEqual(candidate['fallback'], 'caller in spawn order')
            self.assertIn('--parallel-file-reads', candidate['condition'])
            self.assertIn('distinct regular held files', candidate['condition'])

    def test_file_pair_exclusions_name_the_missing_requirement(self):
        source = (ROOT / 'tests/fixtures/task-file-read-branches.crk').read_text()
        for changed, reason in (
                (source.replace('task.parallel(host)', 'task.sequential()'), 'explicit task.parallel'),
                (source.replace('let second =', 'print("between") let second ='), 'adjacent'),
                (source.replace('if offset == 1', 'while offset == 1').split('} else {')[0]
                 + '} } fn main() {}', 'control flow')):
            with self.subTest(reason=reason):
                result = self.run_cli(changed)
                self.assertEqual(result.returncode, 0, result.stderr)
                entries = json.loads(result.stdout)['tasks']
                self.assertTrue(entries)
                for entry in entries:
                    self.assertEqual(entry['runs'], 'caller')
                    self.assertNotIn('conditional', entry)
                    self.assertIn(reason, entry['file_pair_excluded'])

    def test_file_read_resources_are_reported_without_changing_execution(self):
        result = self.run_cli('''import "core:host" as core_host
import "core:fs" as files
error Error { include files.Error, include task.Error }
fn forwarding(file: mut core_host.FileAccess, room: mut []u8) -> files.Error!usize {
    return files.read(mut file, mut room)
}
fn relay(file: mut core_host.FileAccess, room: mut []u8) -> files.Error!usize {
    return forwarding(mut file, mut room)
}
fn at(file: mut core_host.FileAccess, room: mut []u8, offset: u64) -> files.Error!usize {
    return files.read_at(mut file, mut room, offset)
}
fn changed_offset(file: mut core_host.FileAccess, room: mut []u8, offset: u64) -> files.Error!usize {
    return files.read_at(mut file, mut room, offset + 1)
}
fn read(file: mut core_host.FileAccess, room: mut []u8) -> files.Error!usize {
    return 0
}
fn printed(file: mut core_host.FileAccess, room: mut []u8) -> files.Error!usize {
    print("reading")
    return files.read(mut file, mut room)
}
fn position() -> u64 { print("position") return 1 }
fn work(host: ref Host, file: mut core_host.FileAccess, room: mut []u8) -> Error!void {
    try task_scope tasks = task.scope(task.parallel(host), task.Policy.join_all) {
        let a = try spawn tasks, files.read(mut file, mut room)
        let n = try task.join(move a)
        let b = try spawn tasks, relay(mut file, mut room)
        let m = try task.join(move b)
        let c = try spawn tasks, files.read_at(mut file, mut room, 1)
        let p = try task.join(move c)
        let d = try spawn tasks, read(mut file, mut room)
        let q = try task.join(move d)
        let e = try spawn tasks, printed(mut file, mut room)
        let r = try task.join(move e)
        let f = try spawn tasks, files.write(mut file, room)
        try task.join(move f)
        let g = try spawn tasks, files.read_at(mut file, mut room, position())
        let s = try task.join(move g)
        let h = try spawn tasks, at(mut file, mut room, 1)
        let t = try task.join(move h)
        let i = try spawn tasks, changed_offset(mut file, mut room, 1)
    }
}
fn main() {}
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        tasks = {entry['task']: entry for entry in report['tasks']}
        self.assertEqual({name: entry['file_read'] for name, entry in tasks.items() if 'file_read' in entry}, {
            name: {'operation': operation, 'file_argument': 0, 'buffer_argument': 1}
            for name, operation in [('a', 'read'), ('b', 'read'), ('c', 'read_at'), ('h', 'read_at')]})
        self.assertEqual({entry['runs'] for entry in tasks.values()}, {'caller'})
        self.assertIn('forwards', tasks['b']['file_pair_excluded'])
        self.assertIn('offset', tasks['g']['file_pair_excluded'])
        for name in 'defi':
            self.assertNotIn('file_pair_excluded', tasks[name])
        self.assertFalse(any('conditional' in entry for entry in tasks.values()))
        self.assertIn('files', report['functions']['work']['uses'])
        self.assertIn('output', report['functions']['work']['uses'])

    def test_malformed_source_keeps_checker_error_status(self):
        result = self.run_cli('fn main( {')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, '')
        self.assertTrue(result.stderr)

    def test_foreign_call_is_reported_without_invoking_foreign_code(self):
        result = self.run_cli('extern "C" fn foreign_value(x:i32)->i32; '
                              'fn main()->i32 {unsafe {return foreign_value(1)}}')
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report['functions']['main']['may_foreign'])
        self.assertTrue(report['functions']['main']['may_unknown'])
        self.assertEqual(report['functions']['main']['uses'],
                         {'extern': ['main', 'foreign_value'], 'unsafe': ['main', 'unsafe']})


if __name__ == '__main__':
    unittest.main()
