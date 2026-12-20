"""Shared Wasm worker eligibility for caller-owned range batches."""

from crank_lang.frontend.frontend import core_module_path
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
