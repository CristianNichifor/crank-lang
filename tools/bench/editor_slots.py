"""Offline cross-project editor trial. Ordinary crank lsp never imports this.

The opening store already borrows declarations with identical module IDs.
Try to give a fresh receiving store the donor's IDs for exactly the bundled
closure that fits. Do not rewrite an ID, a checked tree or the donor.
"""
from contextlib import contextmanager
from unittest.mock import patch

from crank_lang.frontend.modules import in_bundled_folder
from crank_lang.ir.stable_names import module_names
from crank_lang.tooling.lsp_index import OpeningStore


def _align(store, donor):
    # Discovery has read all explicit sources, selected targets, checked
    # pins and built the file table. No unit may have consumed an ID yet.
    if (store.turn != 1 or store.modules or store.keep_lowered or store.index is not None
            or store.keeps_calls != donor.keeps_calls or not donor.modules_checked
            or len(store.files) != len(store.checked_names)):
        return 0
    files, numbers = store.files.copy(), store.numbers.copy()
    selected = set()
    changed = 0
    donor_names = donor.names()
    for path in donor.modules[donor.entry].reach:
        before = store.numbers.get(path)
        slot = donor.numbers[path]
        if (not before or not slot or slot >= len(files) or not in_bundled_folder(path)
                or store.checked_names[before] != donor_names[slot]):
            continue
        module = donor.modules[path]
        if (module.source != store.texts[path] or donor.sources[path] != store.sources[path]
                or module.targets != store.targets[path][1]
                or any(dep not in selected or donor.modules.get(dep) is not used
                       for dep, used in module.used.items())):
            continue
        opening = donor.opening_parts.get(path) if donor.opening_parts else None
        part = donor.index.sound.get(str(path)) if donor.index is not None else None
        if not ((opening and opening[0] is module.graph_version) or (part and part.module is module)):
            continue
        selected.add(path)
        if before != slot: changed += 1
        # A permutation keeps slot zero and every path of the new project.
        # A dependency that was already placed has a distinct donor slot.
        current, displaced = numbers[path], files[slot]
        files[slot], files[current] = path, displaced
        numbers[path], numbers[displaced] = slot, current

    if not changed: return 0
    names = module_names(tuple(files), store.entry, store.imports)
    # Name suffixes for ambiguous spellings depend on file order.
    if any(names[numbers[path]] != store.checked_names[old] for path, old in store.numbers.items()):
        return 0
    store.files, store.numbers = files, numbers
    store._names = store.checked_names = names
    store._named_from = store._named_from[0], names
    return changed


@contextmanager
def installed(*, align=True):
    """Enable only within a single isolated trial process, returning borrow events."""
    events = []
    borrow = OpeningStore._borrow_bundled

    def aligned(store, donor):
        count = _align(store, donor) if align else 0
        # Production still checks the exact source, slot, resolution, closure
        # and capture or index identity before accepting each declaration.
        borrow(store, donor)
        events.append(dict(entry=str(store.entry), aligned=count,
                           reused=[str(path) for path in store.modules
                                   if path in donor.modules and
                                   store.modules[path].graph_version is donor.modules[path].graph_version]))

    with patch.object(OpeningStore, "_borrow_bundled", aligned):
        yield events
