"""Private DWARF 4 line-table and subprogram probe for a finished Direct Wasm debug module.

Run from the root after a build with --target wasm --wasm-backend direct --line-table:
    python -m tools.checks.direct_wasm_dwarf OUT/module.wasm OUT/lines.wasm
    llvm-dwarfdump-22 --debug-line --debug-info --debug-loc OUT/lines.wasm

Named bodies with statement rows get subprogram entries. Named parameters
expose raw Wasm values until the first possible overwrite. An indirect argument
therefore shows its address. No source types, lexical locals or inline stacks
are inferred from the Wasm name section.

Pass --wasm-locals to inspect referenced scalar machine slots. These artificial
variables show current storage, including zero initialization and slot reuse.
Integer slots display unsigned bits because Wasm integer types lack signedness.

Pass --source PATH.crk to recompile a matching debug module and show
numeric and boolean parameter types for matching by-value slots. Shared
numeric and boolean borrows use the caller's memory address to show the
current value. Shared and mutable record parameters and direct snapshots
can expose nested members, fixed arrays and view descriptors at wasm32 offsets.
Mutable numeric and boolean borrows use memory or a verified cache location.
Source locals cover numeric and boolean bindings in straight-line code and nested
if/else arms, while bodies, integer ranges and match arms. A range index
requires a verified guard and step. A mutable local becomes visible after
initialization and tracks assignments in its dedicated slot only if
every store matches its expected control path.
The explicitly provided source supplies the local names and signedness,
plus inline call sites and verified locations within expanded bodies.
The rebuild must match byte for byte. Source-only changes such as renaming
a binding can leave the binary unchanged, so use the same revision.
Address-taken scalars and plain records in dedicated frame slots become
visible after a verified initializer. Stable aliases use the captured address
after its assignment. Both leave view at the scope boundary or first stack
restore. Incomplete layouts and unverified captures can be omitted.
"""
import argparse
from pathlib import Path

from crank_lang.backends.direct_wasm.wasm_dwarf import append_dwarf, source_bindings


def append_debug_line(binary, *, wasm_locals=False, source=None):
    """Optionally verify a separate source build before using its local names."""
    bindings, location_events, inline_sources = {}, {}, None
    if source is not None:
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        from tools.checks.conformance import checked

        backend = DirectWasmBackend(checked(Path(source)))
        backend.trap_reports = backend.line_table = True
        backend.dwarf_slots = {}
        if backend.generate()[0] != binary:
            raise ValueError('source does not reproduce the Direct Wasm debug module')
        bindings = source_bindings(backend)
        location_events = backend.location_events
        inline_sources = backend.inline_sources()
    return append_dwarf(binary, bindings, wasm_locals=wasm_locals, location_events=location_events,
                        inline_sources=inline_sources)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('module', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--wasm-locals', action='store_true', help='include artificial Wasm slot variables')
    parser.add_argument('--source', type=Path, help='verify a Crank entry file and map source parameters and locals')
    args = parser.parse_args()
    if args.output.resolve() in (args.module.resolve(), args.source and args.source.resolve()):
        parser.error('choose a separate output path')
    try:
        extended = append_debug_line(args.module.read_bytes(), wasm_locals=args.wasm_locals, source=args.source)
    except ValueError as error:
        parser.error(str(error))
    args.output.write_bytes(extended)
