"""Profile cold module work in one separate ordinary editor process.

The same script runs with each compiler checkout as cwd. Nested methods
charge only their own time to the consuming module. High-frequency hooks
are removed after the first opening and never installed in latency trials.
"""
from contextlib import contextmanager, ExitStack
from inspect import getattr_static
import json
from pathlib import Path
import sys
from time import perf_counter_ns
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))

from crank_lang.frontend.frontend import Checker
from crank_lang.frontend.generic_data import GenericData
from crank_lang.frontend.modules import ModuleLoader, in_bundled_folder
from crank_lang.ir.ir import Lowerer
from crank_lang.semantics.arena_provenance import ArenaProvenance
from crank_lang.semantics.origins import Origins
from crank_lang.tooling import lsp_server
from tools.bench.profile_lsp_cold import BufferStore, _module_name


@contextmanager
def trace_modules(workload):
    modules = {}
    current = None
    children = []
    in_block = lowering = False
    check = BufferStore._check

    def checked(store, path):
        nonlocal current
        key = _module_name(Path(path), workload)
        previous, current = current, modules.setdefault(key, {})
        children.append(0)
        start = perf_counter_ns()
        try:
            return check(store, path)
        finally:
            elapsed = perf_counter_ns() - start
            current["other_ms"] = current.get("other_ms", 0) + (elapsed - children.pop()) / 1e6
            if children:
                children[-1] += elapsed
            current = previous

    def timed(owner, name, *, by_function=False):
        original = getattr(owner, name)
        label = f"{owner.__name__}.{name}"

        def measure(instance, *args, **kwargs):
            nonlocal in_block, lowering
            if current is None or in_block:
                return original(instance, *args, **kwargs)
            # Calls in a function body already belong to the body profile.
            # Keep declaration checks separate, including return annotations.
            previous_lowering = lowering
            lowering = lowering or name == "_lower"
            in_block = name == "block"
            children.append(0)
            start = perf_counter_ns()
            try:
                return original(instance, *args, **kwargs)
            finally:
                elapsed = perf_counter_ns() - start
                in_block = False
                lowering = previous_lowering
                own = (elapsed - children.pop()) / 1e6
                children[-1] += elapsed
                key = "lower/" + label if lowering and owner in (Checker, GenericData) else label
                row = current.setdefault(key, {"calls": 0, "ms": 0.0})
                row["calls"] += 1
                row["ms"] += own
                row["inclusive_ms"] = row.get("inclusive_ms", 0) + elapsed / 1e6
                if by_function:
                    fn = args[0] if args else kwargs.get("original", kwargs.get("function"))
                    if name == "specialize":
                        fn = instance.checker.functions[args[0] if args else kwargs["name"]]
                    token = fn.token
                    source = _module_name(Path(token.file), workload) if token.file else "<generated>"
                    location = f"{source}:{token.line}:{token.col}"
                    item = row.setdefault("functions", {}).setdefault(location, {"calls": 0, "ms": 0.0})
                    item["calls"] += 1
                    item["ms"] += own

        static = isinstance(getattr_static(owner, name), staticmethod)
        return patch.object(owner, name, staticmethod(measure) if static else measure)

    with ExitStack() as stack:
        stack.enter_context(patch.object(BufferStore, "_check", checked))
        for owner, names in (
                (Checker, ("check_program", "block", "_unit_variants", "valid_type", "capability_type", "buffer_element_kind")),
                (GenericData, ("run", "instantiate")),
                (ModuleLoader, ("visit", "resolve_import", "_stamp_declaration_identities")),
                (Lowerer, ("_lower",))):
            for name in names:
                if hasattr(owner, name):
                    stack.enter_context(timed(owner, name))
        for owner, name in ((Lowerer, "specialize"), (Lowerer, "_copy_function"),
                            (Origins, "read_function"), (ArenaProvenance, "function")):
            if hasattr(owner, name):
                stack.enter_context(timed(owner, name, by_function=True))
        yield modules


def bundled_inputs(server, workload, modules):
    """Describe potential overlap after checking. Never supply facts to a compiler."""
    held = server.stores.held.get(str(workload / "main.crk"))
    if not held: return
    store = held[0]
    if not store.modules_checked or not getattr(store, "opening_parts", None): return
    for path, (version, _) in store.opening_parts.items():
        name = _module_name(path, workload)
        if name not in modules or not in_bundled_folder(path): continue
        slot = store.numbers[path]
        module = store.modules[path]
        if (slot >= len(store.checked_names) or version is not module.graph_version
                or any(not in_bundled_folder(dep) for dep in module.used)):
            continue
        modules[name]["bundle"] = dict(
            slot=slot, name=store.checked_names[slot], source=module.source, keeps_calls=store.keeps_calls,
            targets={key: _module_name(file, workload) for key, file in module.targets.items()},
            dependencies=[_module_name(dep, workload) for dep in module.used])


def main():
    workload, output = map(Path, sys.argv[1:])
    handle = lsp_server.Server.handle
    modules = None

    def request(server, message):
        nonlocal modules
        if modules is None and message.get("method") == "textDocument/didOpen":
            with trace_modules(workload) as modules:
                result = handle(server, message)
            bundled_inputs(server, workload, modules)
            return result
        return handle(server, message)

    with patch.object(lsp_server.Server, "handle", request):
        status = lsp_server.serve()
    output.write_text(json.dumps(modules, allow_nan=False))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
