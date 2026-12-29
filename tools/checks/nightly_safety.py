#!/usr/bin/env python3
"""Runs the generators of random programs about memory safety for a night, with new seeds each night.

    python3 tools/checks/nightly_safety.py views --night 57 --minutes 50
    python3 tools/checks/nightly_safety.py --list

Night N takes the seeds from N * STRIDE on, so no two nights share one, after a small fixed range that starts at 0
and keeps what earlier nights found. The generators of a group share the processors by weight until the time is
over. A generator answers two questions about each program: what its model calls unsafe is refused, and an accepted
program prints what the model says on every backend, native under AddressSanitizer and UBSan, tasks also under
ThreadSanitizer.

It prints, and writes to the job summary, the seeds of each generator, the programs made, refused, accepted and
found, and for each finding the command that repeats it. The folder of --output keeps the programs of the findings,
shrunk where a shrinker knows them, the complete logs and a report as JSON.
"""
import argparse
import ast
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks.number_programs import reduced  # noqa: E402

STRIDE = 1_000_000
ENOUGH = 20  # findings after which a generator gets no more seeds
FINDINGS = 3  # of a generator that are repeated and kept as programs; the log has them all
SHRINKING = 150  # seconds for a program that differs between a backend and the interpreter
BACKENDS = ('native', 'release', 'clang-wasm', 'direct-wasm')
LONGEST = 600  # seconds for a chunk of seeds before it counts as one that hangs


@dataclass
class Generator:
    """A tool of tools/checks with --seeds A:B. `chunk` seeds take a minute or so."""
    tool: str
    chunk: int
    fixed: int  # the seeds 0:fixed run every night
    options: tuple = ()
    weight: int = 1
    show: tuple = ('--show',)  # beside --seed: what prints the program
    name: str = ''
    tasks: bool = False  # --sanitize names the sanitizers of its programs

    def __post_init__(self): self.name = self.name or self.tool

    def command(self, seeds, *more): return ['python3', f'tools/checks/{self.tool}.py', '--seeds', seeds, *self.options, *more]


WITH_MODEL = ()  # --seed alone prints the program and what the model says
GROUPS = {
    'views': [Generator('stale_views', 10, 20, weight=2, show=WITH_MODEL), Generator('temporary_views', 10, 36, show=WITH_MODEL)],
    'records': [Generator('returned_views', 40, 80, show=WITH_MODEL), Generator('view_records', 40, 80, show=WITH_MODEL),
                Generator('field_arguments', 40, 80, show=WITH_MODEL), Generator('lent_fields', 6, 12, weight=2, show=WITH_MODEL),
                Generator('plain_arguments', 40, 80, show=WITH_MODEL)],
    'ownership': [Generator('ownership_programs', 96, 192, ('--everywhere',), show=('--shrink',)),
                  Generator('ownership_programs', 96, 192, ('--everywhere', '--records'), show=('--shrink',), name='ownership_programs --records')],
    'features': [Generator('feature_programs', 12, 3, ('--family', family), show=WITH_MODEL, name=family)
                 for family in ('reassigned-views', 'trait-collisions', 'unread-errors', 'borrowed-match-exits',
                                'borrowed-map-pairs')],
    'destruction': [Generator('destruction_programs', 8, 24, weight=3), Generator('record_programs', 2, 4)],
    'tasks': [Generator('task_sharing', 48, 48, weight=2, tasks=True), Generator('task_exits', 6, 6, tasks=True)],
    'values': [Generator('order_programs', 48, 48), Generator('closure_programs', 64, 64), Generator('arm_programs', 8, 8),
               Generator('error_programs', 8, 8)],
}


@dataclass
class Progress:
    generator: Generator
    next: int
    first: int
    programs: int = 0
    refused: int = 0
    accepted: int = 0
    seconds: float = 0.0
    findings: list = field(default_factory=list)  # (seeds, what)
    problems: int = 0
    fixed_done: bool = False


def tally(output):
    """(programs, refused, accepted, problems) from the last lines of a tool, or None where it did not come to its end."""
    if ended := re.search(r'^(\{.*\}) (?:findings (\d+)|(\d+) problems)\s*\Z', output, re.M):
        refused = accepted = 0
        for name, count in ast.literal_eval(ended[1]).items():
            if 'accepted' in name: accepted += count
            elif re.search(r'refused|\bE\d{3}\b|too deep', name): refused += count
        return refused + accepted, refused, accepted, int(ended[2] or ended[3])
    if ended := re.search(r'^(\d+) programs, (\d+) (?:programs )?with a problem\s*\Z', output, re.M): return int(ended[1]), 0, int(ended[1]), int(ended[2])
    if ended := re.search(r'^(\d+) programs, (\d+) findings, \d+ s$', output, re.M):
        counts = {name: int(count) for count, name in re.findall(r'^ +(\d+) (.+)$', output, re.M)}
        refused, accepted = (sum(count for name, count in counts.items() if word in name) for word in (' refused ', ' accepted'))
        return int(ended[1]), refused, accepted, int(ended[2])
    return None


def problems(output):
    """[(seeds, what)] of the lines that a tool prints for a finding."""
    found = []
    for line in output.splitlines():
        if named := re.match(r'(?:FINDING )?seeds? (\[[\d, ]+\]|\d+): (.*)', line):
            seeds = ast.literal_eval(named[1])
            found.append((seeds if isinstance(seeds, list) else [seeds], named[2]))
    return found


def thread_sanitizer():
    """Whether a program under ThreadSanitizer starts on this machine."""
    with tempfile.TemporaryDirectory() as folder:
        source, program = Path(folder) / 'probe.c', Path(folder) / 'probe'
        source.write_text('int main(void) { return 0; }\n', encoding='utf-8')
        made = subprocess.run(['clang', '-fsanitize=thread', '-o', str(program), str(source)], capture_output=True)
        return made.returncode == 0 and subprocess.run([str(program)], capture_output=True).returncode == 0


class Night:
    def __init__(self, group, night, seconds, jobs, output):
        self.output, self.jobs, self.end = output, jobs, time.monotonic() + seconds
        self.present = [g for g in GROUPS[group] if (ROOT / 'tools' / 'checks' / f'{g.tool}.py').exists()]
        self.notes = [f'{g.tool}: not in this tree' for g in GROUPS[group] if g not in self.present]
        self.sanitizers = []
        if any(generator.tasks for generator in self.present):
            threads = thread_sanitizer()
            self.sanitizers = [part for name in ['thread'] * threads + ['address,undefined'] for part in ('--sanitize', name)]
            if not threads: self.notes.append('ThreadSanitizer does not start on this machine: tasks ran under AddressSanitizer and UBSan only')
        self.progress = [Progress(generator, night * STRIDE, night * STRIDE) for generator in self.present]
        self.running, self.longest = {}, 0.0

    def start(self, progress, first, stop):
        generator = progress.generator
        command = generator.command(f'{first}:{stop}', *(self.sanitizers if generator.tasks else ()))
        log = self.output / f'{generator.name.replace(" ", "")}-{first}.log'
        print(f'{generator.name}: seeds {first}:{stop}', flush=True)
        with log.open('wb') as file:
            process = subprocess.Popen([sys.executable, *command[1:]], cwd=ROOT, stdout=file, stderr=subprocess.STDOUT, env=os.environ | {'PYTHONPATH': str(ROOT)})
        self.running[process] = progress, first, stop, log, time.monotonic()

    def next_chunk(self):
        """The fixed seeds of every generator first; then the generator that had the least time for its weight."""
        for progress in self.progress:
            if not progress.fixed_done:
                progress.fixed_done = True
                return progress, 0, progress.generator.fixed
        going = [progress for progress in self.progress if len(progress.findings) < ENOUGH]
        if not going or self.end - time.monotonic() < max(60, self.longest): return None
        waiting = {progress.generator.name: sum(time.monotonic() - started for of, _, _, _, started in self.running.values() if of is progress) for progress in self.progress}
        chosen = min(going, key=lambda p: (p.seconds + waiting[p.generator.name]) / p.generator.weight)
        first, chosen.next = chosen.next, chosen.next + chosen.generator.chunk
        return chosen, first, chosen.next

    def finish(self, process, killed=False):
        progress, first, stop, log, started = self.running.pop(process)
        took = time.monotonic() - started
        progress.seconds += took
        if first: self.longest = max(self.longest, took)
        output = log.read_text(encoding='utf-8', errors='replace')
        ended = tally(output)
        if killed or ended is None:
            why = f'no end after {took:.0f} s' if killed else f'exit {process.returncode}: {output.strip().splitlines()[-1][:300] if output.strip() else "no output"}'
            progress.problems += 1
            progress.findings.append((list(range(first, stop)), why))
            return
        programs, refused, accepted, count = ended
        progress.programs += programs
        progress.refused += refused
        progress.accepted += accepted
        progress.problems += count
        progress.findings += problems(output)
        if not progress.findings and process.returncode: progress.findings.append((list(range(first, stop)), f'exit {process.returncode}'))
        if not process.returncode: log.unlink()  # nothing in it that the report does not say

    def run(self):
        more = True
        while more or self.running:
            while more and len(self.running) < self.jobs:
                chunk = self.next_chunk()
                if chunk is None: more = False
                else: self.start(*chunk)
            time.sleep(0.2)
            for process, (_, _, _, _, started) in list(self.running.items()):
                if process.poll() is not None: self.finish(process)
                elif time.monotonic() - started > LONGEST:
                    process.kill()
                    process.wait()
                    self.finish(process, killed=True)


def repeat(generator, seeds, what, output, sanitizers, end):
    """(the command that repeats a finding, the files with its program, the smallest first). No work starts after the time `end`."""
    def run(command, seconds=LONGEST):
        seconds = min(seconds, end - time.monotonic())
        try: return subprocess.run([sys.executable, *command[1:]], cwd=ROOT, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=max(seconds, 0.01),
                                   env=os.environ | {'PYTHONPATH': str(ROOT)})
        except subprocess.TimeoutExpired: return subprocess.CompletedProcess(command, None, '', '')
    options = sanitizers if generator.tasks else []
    if len(seeds) > 1:  # programs that ran together: the one that fails alone, if there is one
        for seed in seeds if len(seeds) <= 12 else ():
            if run(generator.command(f'{seed}:{seed + 1}', *options)).returncode == 1:
                seeds = [seed]
                break
    command = shlex.join(generator.command(f'{seeds[0]}:{seeds[-1] + 1}', *options))
    if len(seeds) > 1 or generator.tool == 'task_exits': return command, []
    kept = output / f'{generator.name.replace(" ", "")}-{seeds[0]}.crk'
    one = ['python3', f'tools/checks/{generator.tool}.py', '--seed', str(seeds[0]), *(o for o in generator.options if o != '--everywhere'), *generator.show]
    kept.write_text(run(one).stdout, encoding='utf-8')
    files = [kept.name]
    backend = re.split('[:,]', what)[0]
    if generator.show == ('--show',) and backend in BACKENDS and (left := end - time.monotonic()) > 0:
        shrunk = reduced(kept.read_text(encoding='utf-8'), 'native' if backend.startswith('native') else backend, min(left, SHRINKING))
        if shrunk:
            kept.with_suffix('.smaller.crk').write_text(shrunk, encoding='utf-8')
            files.insert(0, kept.with_suffix('.smaller.crk').name)
    return command, files


def summary(group, number, night, repeated):
    lines = [f'### Random programs: {group}, night {number}', '', '| generator | seeds | programs | refused | accepted | found | minutes |',
             '| --- | --- | --: | --: | --: | --: | --: |']
    for p in night.progress:
        lines.append(f'| {p.generator.name} | 0:{p.generator.fixed}, {p.first}:{p.next} | {p.programs} | {p.refused} | {p.accepted} | {p.problems} | {p.seconds / 60:.0f} |')
    total = [sum(getattr(p, name) for p in night.progress) for name in ('programs', 'refused', 'accepted', 'problems')]
    lines.append(f'| **all** |  | {" | ".join(map(str, total))} | {sum(p.seconds for p in night.progress) / 60:.0f} |')
    lines += ['', *(f'- {note}' for note in night.notes)]
    for name, what, command, files in repeated:
        lines += ['', f'**{name}**: {what[:300]}', '', '```sh', command, '```', *(f'Program: `{file}` in the artifact.' for file in files)]
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('group', nargs='?', choices=GROUPS)
    parser.add_argument('--night', type=int, default=int(os.environ.get('GITHUB_RUN_NUMBER', 1)), help='number of the run: 1 or more')
    parser.add_argument('--minutes', type=float, default=45, help='no chunk of seeds starts that would end later')
    parser.add_argument('--jobs', type=int, default=os.cpu_count())
    parser.add_argument('--output', type=Path, default=ROOT / 'outputs' / 'nightly-safety')
    parser.add_argument('--list', action='store_true', help='print the groups and stop')
    given = parser.parse_args(argv)
    if given.list or given.group is None:
        for name, generators in GROUPS.items(): print(name + ':', ', '.join(generator.name for generator in generators))
        return 0
    if given.night < 1: parser.error('--night is 1 or more: the seeds from 0 on are the fixed ones')
    shutil.rmtree(given.output / given.group, ignore_errors=True)
    output = (given.output / given.group).resolve()
    output.mkdir(parents=True)
    print(f'night {given.night}: seeds from {given.night * STRIDE} to {(given.night + 1) * STRIDE}, beside the fixed ones from 0', flush=True)
    night = Night(given.group, given.night, given.minutes * 60, given.jobs, output)
    night.run()
    repeated = []
    for progress in night.progress:
        for seeds, what in progress.findings[:FINDINGS]:
            repeated.append((progress.generator.name, what, *repeat(progress.generator, seeds, what, output, night.sanitizers, night.end + LONGEST)))
    text = summary(given.group, given.night, night, repeated)
    print(text)
    if path := os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(path, 'a', encoding='utf-8') as file: file.write(text)
    report = {'group': given.group, 'night': given.night, 'notes': night.notes, 'generators': [
        {'name': p.generator.name, 'seeds': [[0, p.generator.fixed], [p.first, p.next]], 'programs': p.programs, 'refused': p.refused, 'accepted': p.accepted,
         'found': p.problems, 'minutes': round(p.seconds / 60, 1), 'findings': [{'seeds': seeds, 'what': what} for seeds, what in p.findings]} for p in night.progress]}
    (output / 'report.json').write_text(json.dumps(report, indent=1) + '\n', encoding='utf-8')
    return 1 if any(p.problems or p.findings for p in night.progress) else 0


if __name__ == '__main__':
    sys.exit(main())
