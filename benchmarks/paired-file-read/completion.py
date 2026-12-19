"""Experimental pool changes for copies of the paired-read benchmark C only."""


def publish_completion(source, fast_join=False):
    # The worker may never dereference the frame after publishing state 2.
    # ended serves trap ordering and precedes this last frame access. Keep the
    # broadcast under the mutex so a sleeping join cannot miss the notification.
    changes = [
        ('        uni_run_task(task);\n        UNI_POOL_LOCK();\n        task->state = 2;',
         '        uni_run_task(task);\n'
         '        __atomic_store_n(&task->state, 2, __ATOMIC_RELEASE);\n'
         '        UNI_POOL_LOCK();'),
        ('task->state = 1;', '__atomic_store_n(&task->state, 1, __ATOMIC_RELAXED);'),
        ('earlier->state = 1;', '__atomic_store_n(&earlier->state, 1, __ATOMIC_RELAXED);'),
        ('tasks[i]->state = 1;', '__atomic_store_n(&tasks[i]->state, 1, __ATOMIC_RELAXED);'),
        ('finished->state = 2;', '__atomic_store_n(&finished->state, 2, __ATOMIC_RELEASE);'),
        ('if (tasks[i]->state)', 'if (__atomic_load_n(&tasks[i]->state, __ATOMIC_RELAXED))'),
        ('while (tasks[i]->state != 2)',
         'while (__atomic_load_n(&tasks[i]->state, __ATOMIC_ACQUIRE) != 2)'),
    ]
    if fast_join:
        # Only one queued task can remain. Either the worker has published
        # completion, or the caller removed it under lock and ran it itself.
        changes.extend([
            ('if (!queued) return;',
             'if (!queued) return;\n'
             '    if (queued == 1 && __atomic_load_n(&tasks[1]->state, __ATOMIC_ACQUIRE) == 2) return;'),
            ('        finished = mine;',
             '        if (queued == 1) {\n'
             '            __atomic_store_n(&mine->state, 2, __ATOMIC_RELEASE);\n'
             '            return;\n'
             '        }\n'
             '        finished = mine;'),
        ])
    for old, new in changes:
        if source.count(old) != 1:
            raise AssertionError(f'Unexpected pool implementation at {old!r}')
        source = source.replace(old, new)
    return source


def single_handoff(source):
    """Replace the queue only in a standalone copy of the two-read program."""
    from pathlib import Path

    begin = 'static UNI_POOL_WORKER_RESULT uni_pool_worker('
    end = '/* A debug build reports the first trap in source order'
    if source.count(begin) != 1 or source.count(end) != 1:
        raise AssertionError('Unexpected pool implementation')
    replacement = Path(__file__).with_name('handoff.h').read_text(encoding='utf-8')
    return source[:source.index(begin)] + replacement + source[source.index(end):]
