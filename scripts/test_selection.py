#!/usr/bin/env python3
"""Choose the unit test modules worth running before a push. CI runs all of them; this is a filter, never a proof.

`python3 scripts/preflight.py --quick` runs the choice:

- every changed test module;
- every fast module (FAST_SECONDS), related or not, because a name or an import does not tell which program a
  compiler change breaks;
- the slow modules most related to the change, as many as the time budget holds.

A module is related when it reaches a changed file: through the Python imports and file names in its source, the
tools and helpers it uses, and the Crank modules of its programs. A direct use counts more than one through another
compiler module, and a file few modules reach counts more than one that all of them reach.

`unit_times.json` lists only the slow modules and the long tests; CI divides its unit shards by it. A module missing there counts as fast, and an entry of a module that no
longer exists has no effect, so a stale file costs time or a slow module, never a wrong result. Refresh it from the
unit receipts of several CI runs, which record each test's time; the median of the runs counts:

    gh run download RUN --pattern 'correctness-units-*-x64-*' --dir DIR/RUN
    python3 scripts/test_selection.py --refresh DIR
"""
import argparse
import ast
from collections import defaultdict
import json
import math
from pathlib import Path
import re
import statistics
import subprocess
import sys
import unittest

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_units import ASSUMED_SECONDS, TIMES, flatten, load_times  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FAST_SECONDS = 5
# A single test is listed from here on, so that CI can put the long ones of one module on several shards.
LONG_TEST_SECONDS = 5
# The times are those of the x64 runners, whose jobs end last. The ARM64 runners need this much less, and the local
# check counts in their seconds.
X64_SLOWDOWN = 1.4
# A use with one more file in between counts this much less.
DECAY = 0.3
PART_SECONDS = 30
# How much its length holds a slow module back. Of 0, 0.25, 0.5 and 0.75 this found most in a replay of 31 merged
# pull requests and 10 failed CI runs (docs/guides/ci.md).
COST_WEIGHT = 0.25
FILE_NAME = re.compile(r'[\w.-]+(?:/[\w.-]+)*\.(?:py|crk|c|h|mjs|js|json|toml|yml|sh|md|txt)\b')
PYTHON_IMPORT = re.compile(r'^[ \t]*(?:from[ \t]+([\w.]+)[ \t]+import[ \t]+(\([^)]*\)|.*)|import[ \t]+(.*))$', re.M)
CRANK_IMPORT = re.compile(r'''import\s+(?:\w+\s+from\s+)?\\?["']([\w:./-]+)\\?["']''')


def tracked_files(root):
    names = subprocess.check_output(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard'], cwd=root)
    return [name for name in names.decode().split('\0') if name and (root / name).is_file()]


def changed_files(root, base):
    """Files that differ from the merge base with base, committed or not."""
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=root, text=True).split('\n')
    start = git('merge-base', base, 'HEAD')[0]
    return sorted({name for name in git('diff', '--name-only', '--no-renames', start) +
                   git('ls-files', '--others', '--exclude-standard') if name})


class Files:
    """Which files of a checkout each file uses directly."""

    def __init__(self, root, names=None):
        self.root = Path(root)
        self.names = set(tracked_files(self.root) if names is None else names)
        self.by_base = defaultdict(list)
        for name in self.names:
            self.by_base[name.rsplit('/', 1)[-1]].append(name)
        self.uses = {}

    def module(self, dotted):
        """The file of an imported Python module; tests import each other without the package name."""
        path = dotted.replace('.', '/')
        for name in (f'{path}.py', f'{path}/__init__.py', f'tests/{path}.py'):
            if name in self.names:
                return name
        return None

    def named(self, text, folder):
        """Files named in text, by a path from the root or from the folder, or by a base name only one file has."""
        found = set()
        for match in FILE_NAME.findall(text):
            places = [match, f'{folder}/{match}', f'tests/{match}']
            name = next((place for place in places if place in self.names), None)
            if name is None:
                same = [place for place in self.by_base.get(match.rsplit('/', 1)[-1], ()) if place.endswith(match)]
                name = same[0] if len(same) == 1 else None
            if name:
                found.add(name)
        for target in CRANK_IMPORT.findall(text):
            library, _, rest = target.partition(':')
            name = f'{library}/{rest}.crk' if rest else f'{folder}/{target.removeprefix("./").removesuffix(".crk")}.crk'
            if name in self.names:
                found.add(name)
        return found

    def imports(self, text):
        """Imported files, also of the Python programs a test holds as text and runs."""
        found = set()
        for package, names, plain in PYTHON_IMPORT.findall(text):
            if package:
                submodules = {self.module(f'{package}.{name}') for name in re.findall(r'\w+', names)} - {None}
                found |= submodules or {self.module(package)}
            else:
                found |= {self.module(name) for name in re.findall(r'[\w.]+', plain)}
        return found

    def direct(self, name):
        if name in self.uses:
            return self.uses[name]
        folder = name.rsplit('/', 1)[0] if '/' in name else '.'
        found = set()
        if name.endswith(('.py', '.crk')):
            text = (self.root / name).read_text(encoding='utf-8', errors='replace')
            # The strings of a test name what it runs; those of a compiler module or a tool are mostly messages.
            if name.startswith('tests/') or name.endswith('.crk'):
                found = self.named(text, folder)
            if name.endswith('.py'):
                found |= self.imports(text)
        self.uses[name] = found - {None, name}
        return self.uses[name]

    def distances(self, test):
        """Each file the test reaches, with the number of files in between."""
        seen, layer = {}, {test}
        while layer:
            seen |= dict.fromkeys(layer, max(seen.values(), default=-2) + 1)
            layer = set().union(*map(self.direct, layer)) - seen.keys()
        return seen


def direct_classes(files, path, changed):
    """Match uses of imported names without importing a test or evaluating its decorators."""
    text = (files.root / path).read_text(encoding='utf-8', errors='replace')
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError:
        # A worktree or a newer Python grammar can leave a test unreadable here.
        return []
    bindings = defaultdict(set)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                source = files.module(alias.name)
                if source in changed:
                    bindings[alias.asname or alias.name.split('.')[0]].add(source)
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                source = files.module(f'{node.module}.{alias.name}') or files.module(node.module)
                if source in changed:
                    bindings[alias.asname or alias.name].add(source)
    result = []
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        if not any(isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith('test')
                   for m in cls.body):
            continue
        used = {n.id for n in ast.walk(cls) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        targets = {source for name in used & bindings.keys() for source in bindings[name]}
        if targets:
            result.append((cls.name, sorted(targets)))
    return result


def scanned_sources(test, changed):
    """Include compiler-wide scans that don't import the files they check.

    Only inspect the diff. Adding the entire tree to Files.direct would
    incorrectly follow imports from every file the scanner reads.
    """
    if test == 'tests/test_integer_types.py':
        return {p for p in changed if p.endswith('.py') and p.startswith(('crank_lang/', 'tools/checks/'))}
    if test == 'tests/test_module_imports.py':
        return {p for p in changed if p.startswith('crank_lang/') and p.endswith('.py')
                and not p.endswith('/__main__.py')}
    return set()


def suggestions(files, changed):
    """Suggest direct test classes, falling back to modules for fixtures and indirect uses."""
    changed = set(changed)
    for path in sorted(files.names):
        if not re.fullmatch(r'tests/test_\w+\.py', path):
            continue
        scans = scanned_sources(path, changed)
        targets = (files.direct(path) & changed) | scans
        module = f'tests.{Path(path).stem}'
        if not targets and path not in changed:
            continue
        classes = direct_classes(files, path, targets) if targets and not scans else []
        if not classes:
            yield module, sorted(targets or {path})
        for name, sources in classes:
            yield f'{module}.{name}', sources


def relation(files, tests, changed):
    """How strongly each test module relates to the changed files; tests that reach none are left out."""
    changed = set(changed)
    reach = {test: files.distances(test) for test in tests}
    for test, distances in reach.items():
        distances.update(dict.fromkeys(scanned_sources(test, changed), 0))
    scores = defaultdict(float)
    for name in sorted(changed):
        near = {test: DECAY ** reach[test][name] for test in tests if name in reach[test]}
        if near:
            rarity = math.log(1 + len(tests) / sum(near.values()))
            for test, share in near.items():
                scores[test] += rarity * share
    return dict(scores)


def plan(tests, changed, times, scores, budget, jobs):
    """Split the test modules into those to run and the slow ones left to CI, both in order of importance."""
    def cost(test):
        return times.get(Path(test).stem, ASSUMED_SECONDS)
    picked = [test for test in tests if test in changed]
    picked += [test for test in tests if test not in changed and cost(test) <= FAST_SECONDS]
    room = budget * jobs - sum(map(cost, picked))
    left = []
    slow = [test for test in tests if test not in changed and cost(test) > FAST_SECONDS]
    for test in sorted(slow, key=lambda test: (-scores.get(test, 0) / cost(test) ** COST_WEIGHT, test)):
        # No single module may take more than a quarter of the run.
        if scores.get(test) and cost(test) <= min(room, budget * jobs / 4):
            picked.append(test)
            room -= cost(test)
        else:
            left.append(test)
    return picked, left


def select(root, base, budget, jobs):
    root = Path(root)
    files = Files(root)
    tests = sorted(name for name in files.names if re.fullmatch(r'tests/test_\w+\.py', name))
    changed = changed_files(root, base)
    times = {name: seconds / X64_SLOWDOWN for name, seconds in load_times(root).items()}
    scores = relation(files, tests, changed)
    picked, left = plan(tests, set(changed), times, scores, budget, jobs)
    return {'tests': tests, 'changed': changed, 'times': times, 'scores': scores, 'picked': picked, 'left': left}


def batches(picked, times, jobs):
    """The processes to start, longest first, as (test modules, part, parts).

    The fast modules share processes, since each process imports the compiler anew. A slow module is split into parts
    of about PART_SECONDS, so that one long module does not decide the time of the run.
    """
    cost = {test: times.get(Path(test).stem, ASSUMED_SECONDS) for test in picked}
    work = []
    for test in picked:
        if cost[test] > FAST_SECONDS:
            parts = math.ceil(cost[test] / PART_SECONDS)
            work += [(cost[test] / parts, ([test], part, parts)) for part in range(parts)]
    fast = sorted((test for test in picked if cost[test] <= FAST_SECONDS), key=lambda test: (-cost[test], test))
    count = min(len(fast), 4 * jobs)
    for number in range(count):
        group = fast[number::count]
        work.append((sum(cost[test] for test in group), (group, 0, 1)))
    return [item for _, item in sorted(work, key=lambda pair: -pair[0])]


def run_part(names, part, parts):
    """Run every parts-th test of the modules, starting with test number part; True when all pass."""
    from crank_lang.tooling.child_process import no_core_dump
    no_core_dump()  # as conftest.py does for pytest: a program that traps on purpose is not to wait for a collector
    tests = list(flatten(unittest.defaultTestLoader.loadTestsFromNames(names)))[part::parts]
    return unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(tests)).wasSuccessful()


def refresh(root, folder):
    """Rewrite the times from the unit receipts under folder; the modules it does not mention keep theirs.

    A test counts with the median of its times: one run says little, since the runners differ by up to 1.8 times.
    """
    measured = defaultdict(list)
    for path in Path(folder).rglob('unit.receipt.json'):
        for outcome in json.loads(path.read_text(encoding='utf-8')).get('outcomes', []):
            if 'seconds' in outcome:
                measured[outcome['raw_id'].removeprefix('tests.')].append(outcome['seconds'])
    if not measured:
        raise SystemExit(f'no unit receipt with times under {folder}')
    seconds = defaultdict(float)
    for name, spent in measured.items():
        seconds[name] = statistics.median(spent)
        seconds[name.split('.')[0]] += seconds[name]
    return write_times(root, seconds)


def write_times(root, seconds):
    """Keep the slow modules and tests; an old entry stays only when its module was not measured again."""
    times = {name: spent for name, spent in load_times(root).items() if name.split('.')[0] not in seconds} | dict(seconds)
    def exists(module):
        # The tests of an application are discovered under its folder's name.
        return (Path(root) / 'tests' / f'{module}.py').is_file() or (Path(root) / module).is_dir()
    slow = {name: round(times[name]) for name in sorted(times)
            if round(times[name]) > (LONG_TEST_SECONDS if '.' in name else FAST_SECONDS) and exists(name.split('.')[0])}
    (Path(root) / TIMES).write_text(json.dumps(slow, indent=0) + '\n', encoding='utf-8')
    return slow


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--refresh', metavar='DIR', help='Take the times from the unit receipts in DIR')
    action.add_argument('--run', nargs='+', metavar='MODULE', help='Run these test modules (used by preflight.py)')
    parser.add_argument('--part', type=int, nargs=2, default=(0, 1), metavar=('PART', 'PARTS'),
                        help='With --run: only every PARTS-th test, starting with number PART')
    args = parser.parse_args(argv)
    if args.run:
        return 0 if run_part(args.run, *args.part) else 1
    print(f'{len(refresh(ROOT, args.refresh))} slow test modules and tests in {TIMES}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
