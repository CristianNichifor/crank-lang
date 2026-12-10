"""Diagnostic: wall and rusage of two programs, stdin as pipe or file."""
import os, resource, statistics, subprocess, sys, time
progs = sys.argv[1:3]; data = b'14\n'; reps = 21
open('/tmp/in14', 'wb').write(data)
for mode in ('pipe', 'file', 'pipe'):
    stats = {p: [] for p in progs}
    for i in range(reps):
        for p in (progs if i % 2 == 0 else progs[::-1]):
            r0 = resource.getrusage(resource.RUSAGE_CHILDREN)
            t = time.perf_counter_ns()
            if mode == 'pipe':
                subprocess.run([p], input=data, stdout=subprocess.DEVNULL)
            else:
                with open('/tmp/in14', 'rb') as f:
                    subprocess.run([p], stdin=f, stdout=subprocess.DEVNULL)
            w = (time.perf_counter_ns() - t) / 1e6
            r1 = resource.getrusage(resource.RUSAGE_CHILDREN)
            stats[p].append((w, (r1.ru_utime - r0.ru_utime) * 1e3, (r1.ru_stime - r0.ru_stime) * 1e3,
                             r1.ru_minflt - r0.ru_minflt, r1.ru_nvcsw - r0.ru_nvcsw, r1.ru_nivcsw - r0.ru_nivcsw))
    for p in progs:
        cols = list(zip(*stats[p]))
        print(mode, p.split('/')[-2], 'wall %.2f user %.2f sys %.2f minflt %d vcsw %d ivcsw %d' %
              tuple(statistics.median(c) for c in cols), flush=True)
