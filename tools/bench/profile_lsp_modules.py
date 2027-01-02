"""Profile cold module work in one separate ordinary editor process.

The same script runs with each compiler checkout as cwd. Nested methods
charge only their own time to the consuming module. High-frequency hooks
are removed after the first opening and never installed in latency trials.
"""
from contextlib import contextmanager, ExitStack, nullcontext
from importlib import import_module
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
from crank_lang.support import compiler_profile
from crank_lang.tooling import lsp_server
from tools.bench.profile_lsp_cold import BufferStore, _module_name


@contextmanager
def trace_modules(workload):
    modules = {}
    current = None
    children = []
    body = None
    lowering = specializing = False
    check = BufferStore._check

    def checked(store, path):
        nonlocal current, body, lowering, specializing
        # A dependency may open while checking a body or lowering its caller.
        previous_body, previous_lowering, previous_specializing = body, lowering, specializing
        body, lowering, specializing = None, False, False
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
            current, body, lowering, specializing = previous, previous_body, previous_lowering, previous_specializing

    @contextmanager
    def lower_part(name, mark=nullcontext()):
        nonlocal specializing
        previous = specializing
        specializing = previous or name == "specialization"
        # Share the method stack so nested checks, dependency opens and
        # specialized function copies are never charged to a pass twice.
        children.append(0)
        start = perf_counter_ns()
        try:
            with mark:
                yield
        finally:
            elapsed = perf_counter_ns() - start
            specializing = previous
            own = elapsed - children.pop()
            children[-1] += elapsed
            row = current.setdefault("lower/pass/" + name, {"calls": 0, "ms": 0.0, "inclusive_ms": 0.0})
            row["calls"] += 1
            row["ms"] += own / 1e6
            row["inclusive_ms"] += elapsed / 1e6

    phase = compiler_profile.phase

    def marked(name):
        inner = phase(name)
        return lower_part(name, inner) if lowering else inner

    def unmarked(function, label):
        def measured(*args, **kwargs):
            if not lowering:
                return function(*args, **kwargs)
            with lower_part(label):
                return function(*args, **kwargs)
        return measured

    def location(fn):
        token = getattr(fn, "token", None)
        if token is None:
            return "<unknown>"
        source = _module_name(Path(token.file), workload) if token.file else "<generated>"
        return f"{source}:{token.line}:{token.col}"

    def timed(owner, name, *, by_function=False, body_only=False, specialization_only=False):
        original = getattr(owner, name)
        label = f"{owner.__name__}.{name}"

        def measure(instance, *args, **kwargs):
            nonlocal body, lowering
            if current is None or (body_only and body is None) or (specialization_only and not specializing):
                return original(instance, *args, **kwargs)
            previous_body, previous_lowering = body, lowering
            if name == "block":
                fn = getattr(instance, "current", None)
                if body is not None and fn is body[0]:
                    # Control-flow blocks belong to the same function.
                    return original(instance, *args, **kwargs)
                body = fn, location(fn)
            lowering = lowering or name == "_lower"
            children.append(0)
            start = perf_counter_ns()
            try:
                return original(instance, *args, **kwargs)
            finally:
                elapsed = perf_counter_ns() - start
                active = body
                body, lowering = previous_body, previous_lowering
                own = (elapsed - children.pop()) / 1e6
                children[-1] += elapsed
                key = "body/" + label if active and owner is Checker and name != "block" else label
                if lowering and owner in (Checker, GenericData):
                    key = "lower/" + key
                row = current.setdefault(key, {"calls": 0, "ms": 0.0})
                row["calls"] += 1
                row["ms"] += own
                row["inclusive_ms"] = row.get("inclusive_ms", 0) + elapsed / 1e6
                source = None
                if active and owner is Checker:
                    source = active[1]
                elif by_function:
                    fn = args[0] if args else kwargs.get("original", kwargs.get("function"))
                    if name == "specialize":
                        fn = instance.checker.functions[args[0] if args else kwargs["name"]]
                    source = location(fn)
                if source is not None:
                    item = row.setdefault("functions", {}).setdefault(source, {"calls": 0, "ms": 0.0})
                    item["calls"] += 1
                    item["ms"] += own

        static = isinstance(getattr_static(owner, name), staticmethod)
        return patch.object(owner, name, staticmethod(measure) if static else measure)

    with ExitStack() as stack:
        stack.enter_context(patch.object(BufferStore, "_check", checked))
        stack.enter_context(patch.object(compiler_profile, "phase", marked))
        # _lower imports these passes locally outside compiler phase marks.
        for module, name, label in (
                ("ir.allocator_lowering", "lower_allocators", "allocators"),
                ("ir.enum_lowering", "lower_matches", "matches"),
                ("ir.captured_bases", "capture_bases", "captured bases"),
                ("frontend.key_policies", "validate_effects", "key effects")):
            try:
                owner = import_module("crank_lang." + module)
            except ModuleNotFoundError as error:
                if error.name != "crank_lang." + module:
                    raise
                continue
            if hasattr(owner, name):
                stack.enter_context(patch.object(owner, name, unmarked(getattr(owner, name), label)))
        for owner, names in (
                (Checker, ("check_program", "block", "_unit_variants", "valid_type", "capability_type", "buffer_element_kind")),
                (GenericData, ("run", "instantiate")),
                (ModuleLoader, ("visit", "resolve_import", "_stamp_declaration_identities")),
                (Lowerer, ("_lower",))):
            for name in names:
                if hasattr(owner, name):
                    stack.enter_context(timed(owner, name))
        # subst also runs outside the pending-function walk (e.g. raw pointer
        # erasure). Keep those calls out of specialization attribution.
        for name in ("node", "subst", "_attach_function_instance_id", "_can_transfer_owned_function"):
            if hasattr(Lowerer, name):
                stack.enter_context(timed(Lowerer, name, specialization_only=True))
        for name in ("expr", "call", "check_as"):
            if hasattr(Checker, name):
                stack.enter_context(timed(Checker, name, body_only=True))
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
