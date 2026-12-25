"""Random programs in batches: what the generators of stale_views.py and temporary_views.py share.

One seed gives a list of cases. A case is a function `go` that either reads storage after it was written,
by the model of its generator, or prints what the model says. Each case is checked alone: an unsafe one must be
refused with a code of ownership. The accepted ones are then built as one program and run on every backend.
"""
import argparse
import collections
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks.number_programs import first_difference  # noqa: E402

BORROWED = {'E110', 'E112', 'E171', 'E172', 'E245', 'E713', 'E715'}  # storage is written while it is lent


@dataclass
class Case:
    text: str  # with NAME where the name of its function belongs
    output: str | None  # what it prints, or None for an unsafe one
    program: object = None  # the form that the generator can shrink


def whole(prelude, cases):
    calls = ''.join(f'    go{i}() catch print("err")\n' for i in range(len(cases)))
    return prelude + ''.join(case.text.replace('NAME', f'go{i}') for i, case in enumerate(cases)) + f'fn main() {{\n{calls}}}\n'


def fault(prelude, case, work, backends, allowed=frozenset()):
    """(how the case ended, what is wrong or None)."""
    from tools.checks.ownership_programs import attempt, check
    code, message, typed = check(whole(prelude, [case]), work)
    kind = 'unsafe' if case.output is None else 'safe'
    if code != 'ok':
        wrong = code not in BORROWED | allowed
        return f'{kind}, refused {code}', f'unexpected {code}: {message}' if wrong else None
    if case.output is None: return 'unsafe, accepted', 'storage is read after it was written: accepted'
    for backend in backends:
        if (printed := attempt(backend, typed, work)) != case.output:
            return 'safe, accepted', f'{backend}: {printed.splitlines()[0] if "exit " in printed[:5] else ""} {first_difference(printed, case.output)}'
    return 'safe, accepted', None


def examine(prelude, cases, backends, allowed=frozenset()):
    """({how a case ended: count}, [(case, what is wrong)]) of the cases of one seed."""
    from tools.checks.ownership_programs import attempt, check
    counts, found, accepted = collections.Counter(), [], []
    with tempfile.TemporaryDirectory(prefix='batch-') as work:
        code, message, _ = check(whole(prelude, []), work)
        if code != 'ok': return counts, [(Case('', ''), f'the text that every case has is refused: {code} {message}')]
        for case in cases:
            ended, wrong = fault(prelude, case, work, (), allowed)
            counts[ended] += 1
            if wrong: found.append((case, wrong))
            elif ended == 'safe, accepted': accepted.append(case)
        if not accepted or not backends: return counts, found
        code, message, typed = check(whole(prelude, accepted), work)
        if code != 'ok': return counts, [*found, (accepted[0], f'accepted alone, but not beside the others: {code} {message}')]
        wanted = ''.join(case.output for case in accepted)
        differs = [backend for backend in backends if attempt(backend, typed, work) != wanted]
        if differs:
            alone = [(case, wrong) for case in accepted if (wrong := fault(prelude, case, work, differs, allowed)[1])]
            found += alone or [(accepted[0], f'{", ".join(differs)}: another output, but only with all cases of the seed in one program')]
    return counts, found


def main(cases_of, prelude, description, shrink=None, allowed=frozenset(), argv=None):
    """The command line. cases_of(seed) gives the cases; shrink(case, keep) a smaller one for which keep(case) holds."""
    from tools.checks.ownership_programs import BACKENDS
    parser = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--seeds', default='0:20', help='START:STOP')
    parser.add_argument('--seed', type=int)
    parser.add_argument('--show', action='store_true', help='print the accepted cases of the seed as one program and stop')
    parser.add_argument('--jobs', type=int, default=1)
    parser.add_argument('--backends', default=','.join(BACKENDS))
    given = parser.parse_args(argv)
    backends = tuple(filter(None, given.backends.split(',')))
    if given.show:
        print(whole(prelude, [case for case in cases_of(given.seed) if case.output is not None]), end='')
        return 0
    seeds = range(given.seed, given.seed + 1) if given.seed is not None else range(*map(int, given.seeds.split(':')))
    counts, findings = collections.Counter(), 0
    with ProcessPoolExecutor(given.jobs) as pool:
        for seed, (ended, found) in zip(seeds, pool.map(work_of, [(cases_of, prelude, seed, backends, allowed) for seed in seeds])):
            counts += ended
            for case, wrong in found:
                findings += 1
                print(f'seed {seed}: {wrong[:600]}', flush=True)
                if findings <= 3: print(smallest(prelude, case, wrong, shrink, backends, allowed), flush=True)
    print(dict(sorted(counts.items())), f'{findings} problems')
    return 1 if findings else 0


def reduced(found, smaller, judge, case, keep):
    """The case after every step of smaller(program) that keeps the verdict of the model and the finding."""
    program, verdict, going = found.program, judge(found.program)[0], True
    while going:
        going = False
        for candidate in smaller(program):
            if judge(candidate)[0] == verdict and keep(case(candidate)):
                program, going = candidate, True
                break
    return case(program)


def work_of(job):
    cases_of, prelude, seed, backends, allowed = job
    return examine(prelude, cases_of(seed), backends, allowed)


def smallest(prelude, case, wrong, shrink, backends, allowed):
    """The function of the case, shrunk while the same thing is wrong with it."""
    first = wrong.split(':')[0]
    backends = tuple(name for name in backends if name in first)
    with tempfile.TemporaryDirectory(prefix='batch-') as work:
        def keep(smaller): return (fault(prelude, smaller, work, backends, allowed)[1] or '').split(':')[0] == first
        if shrink and keep(case): case = shrink(case, keep)
    return case.text.replace('NAME', 'go0')
