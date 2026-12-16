"""Field alignment: `align(N) name: T` in a record (SPEC.md "Field alignment").

N is a power of two from 1 to MAX_FIELD_ALIGNMENT. The field starts at a
multiple of N, so the record's alignment is at least N and its size a multiple
of it. The attribute never lowers a type's own alignment: a misaligned field is
the hazard that rules out packed records (docs/design/atomics-design.md A2).
"""
from crank_lang.frontend.frontend import Fault

# Every allocator of the runtime (malloc, the Wasm heaps, arenas, providers)
# returns 16-byte-aligned blocks. Storage for a type aligned above that asks
# its allocator for heap_alignment(ty) bytes more and starts at the next
# multiple of it; the word before that start holds the distance back to the
# block, so a release or a domain lookup finds the block again.
HEAP_ALIGNMENT = 16

# One 4 KiB page: the largest unit any allocator of the runtime hands out
# aligned; cache lines and prefetch pairs (64, 128) sit far below it.
MAX_FIELD_ALIGNMENT = 4096


def parse_field_alignment(parser, owner):
    """N of a leading `align(N)`, or None; a field named `align` is followed by ':'.

    owner is the declaring keyword token: only a record (`type` or
    `extern "C" type`) lays out its fields in memory.
    """
    if parser.t.text != "align" or parser.t.kind != "id" or parser.tokens[parser.pos + 1].text != "(":
        return None
    keyword = parser.take()
    if owner != "type":
        raise Fault("E350", f"align(N) applies to record fields, not to {owner} fields", keyword)
    parser.expect("(")
    value = parser.take()
    try:
        alignment = int(value.text.replace("_", ""), 0) if value.kind == "number" else None
    except ValueError:
        alignment = None
    if alignment is None:
        raise Fault("E350", f"align(N) takes an integer literal, found {value.text!r}", value)
    if alignment < 1 or alignment & (alignment - 1):
        raise Fault("E350", f"Field alignment {value.text} is not a power of two", value)
    if alignment > MAX_FIELD_ALIGNMENT:
        raise Fault("E350", f"Field alignment {value.text} exceeds {MAX_FIELD_ALIGNMENT}", value,
                    f"The largest field alignment is one {MAX_FIELD_ALIGNMENT}-byte page.")
    parser.expect(")")
    return alignment


def declared_alignment(ty, records, seen=None):
    """The largest align(N) that a value of ty holds in place: fields, array elements, enum payloads."""
    seen = set() if seen is None else seen
    while ty is not None and ty.name == "array": ty = ty.elem
    if ty is None or ty.name in seen: return 1
    record = records.get(ty.name)
    if record is None: return 1
    seen.add(ty.name)
    result = 1
    for child in record.children:
        if child.kind == "field": result = max(result, child.attrs.get("align", 1))
        child_type = child.attrs.get("type")
        if child_type is not None and hasattr(child_type, "name"):
            result = max(result, declared_alignment(child_type, records, seen))
    return result


def records_align_fields(records):
    """Whether any record of the program has an align(N) field."""
    return any(record.kind == "type" and any("align" in f.attrs for f in record.children)
               for record in records.values())


def heap_alignment(element, records):
    """The alignment a heap block of element values needs beyond HEAP_ALIGNMENT, or 0."""
    alignment = declared_alignment(element, records) if element is not None else 1
    return alignment if alignment > HEAP_ALIGNMENT else 0

def reject_heap_alignment(checker, element, node, subject):
    """E350: a heap block is 16-byte aligned, so it cannot hold a value that needs more."""
    alignment = declared_alignment(element, checker.records)
    if alignment > HEAP_ALIGNMENT:
        checker.fail("E350", f"{subject} {element}, which is aligned to {alignment} bytes; heap blocks are aligned to {HEAP_ALIGNMENT}", node,
                     "Keep such a value in a local, a record field or a fixed array.")
