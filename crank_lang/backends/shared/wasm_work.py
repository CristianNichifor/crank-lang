"""Shared Wasm worker eligibility for caller-owned range batches."""

from crank_lang.frontend.frontend import Fault, TASK_EXECUTOR, core_module_path, reject_foreign_features
from crank_lang.frontend.traits import source_name


def work_batch(record, records):
    """Only the bundled Batch may carry its atomic cursor and two scalar limits."""
    if (record.kind != 'type' or source_name(record.value) != 'Batch'
            or core_module_path(record.token) != 'work' or len(record.children) != 3):
        return False
    cursor, count, grain = record.children
    cell = records.get(cursor.attrs['type'].name)
    return (cell is not None and cell.attrs.get('base_atomic') and len(cell.children) == 1
            and cell.children[0].attrs['type'].name == 'u64'
            and count.attrs['type'].name == grain.attrs['type'].name == 'u32')


def work_owner(record, records):
    """Recognize the two bundled ownership records kept by the coordinator."""
    if record.kind != 'type' or core_module_path(record.token) != 'work':
        return False
    fields = {field.value: field.attrs['type'] for field in record.children}
    name = source_name(record.value)
    if name == 'Team':
        return fields == {'executor': TASK_EXECUTOR}
    if name != 'Pending' or fields.keys() != {'owner', 'jobs'}:
        return False
    team = records.get(fields['owner'].name)
    jobs = records.get(fields['jobs'].name)
    return (team is not None and source_name(team.value) == 'Team' and work_owner(team, records)
            and jobs is not None and work_batch(jobs, records))


def require_worker_program(ir):
    """A worker run calls main alone: E212 for C code, E209 for a C export, which nothing could call."""
    reject_foreign_features(ir, "a Wasm worker run")
    if ir.exports:
        name = min(ir.exports)
        raise Fault("E209", f"The C export {name} is not available in a Wasm worker run, which calls main alone",
                    ir.functions[name].token, "Move the export to a module of its own that this program does not import.")


def check_io_workers(graph, functions):
    """Bound each user worker to its own host family, including transitive calls."""
    from crank_lang.semantics.function_effects import check_worker_host_effects, compute_function_effects
    from crank_lang.semantics.host_uses import NAMES, UNKNOWN

    if not functions:
        return set()
    forbidden = set(NAMES) | {UNKNOWN}
    for family, roots in functions.items():
        check_worker_host_effects(graph, roots, forbidden - {family, "clock"},
                                  f"{family} worker reaches unrelated host operation")
    roots = set().union(*functions.values())
    summaries = compute_function_effects(graph.ir, roots=roots)
    for name in sorted(roots):
        for flag in ("may_unknown", "may_foreign", "may_allocate", "may_allocator_mutation", "may_release"):
            if summaries[name][flag]:
                origin = summaries[name]["origins"][flag]
                raise ValueError(f"I/O worker {name} forbids {flag.removeprefix('may_')}: {origin['operation']}")
    return graph.reachable(roots)
