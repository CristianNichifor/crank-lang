"""Cooperative poll scheduler for a bounded set of nonblocking descriptor tasks."""
from contextlib import ExitStack
import math
import select
import time


def schedule(tasks):
    """Run up to eight generators, returning their values in submission order.

    Each yields ([(descriptor, mask), ...], absolute monotonic wake time).
    Resume once per round with the ready pairs, possibly empty on timer expiry.
    A task owns its descriptors exclusively and must bound work per turn.
    Exceptions cancel the group. Close all tasks on cancellation so their
    finally blocks can release resources, including on signal interruption.
    """
    if not 1 <= len(tasks) <= 8:
        raise ValueError('expected one to eight readiness tasks')
    results = [None] * len(tasks)
    with ExitStack() as cleanup:
        for task in tasks:
            cleanup.callback(task.close)
        waiting = {}

        def advance(index, events):
            try:
                waiting[index] = tasks[index].send(events)
            except StopIteration as done:
                results[index] = done.value
                waiting.pop(index, None)

        for index in range(len(tasks)):
            advance(index, None)
        while waiting:
            poll = select.poll()
            owners = {}
            wake = math.inf
            for index, (interests, deadline) in waiting.items():
                wake = min(wake, deadline)
                for fd, mask in interests:
                    if fd in owners:
                        raise ValueError('duplicate readiness descriptor')
                    owners[fd] = index
                    poll.register(fd, mask)
            delay = max(0, wake - time.monotonic())
            ready = {}
            for fd, flags in poll.poll(math.ceil(min(1, delay) * 1000)):
                if flags & select.POLLNVAL:
                    raise OSError('invalid readiness descriptor')
                ready.setdefault(owners[fd], []).append((fd, flags))
            now = time.monotonic()
            for index, (_, deadline) in list(waiting.items()):
                if index in ready or now >= deadline:
                    advance(index, ready.get(index, []))
    return results
