"""Which outside facilities a function can reach, by name, and through which calls.

The names are those of rule 2 in docs/design/enforced-effects-design.md. Naming a
function counts as using it, so a function value is charged where it is written.
Lowering turns calls through a parameter into direct ones and marks them, so the
report per library can leave them to the code that supplied the argument.
"""
from collections import deque
from pathlib import Path
import re

from crank_lang.frontend.frontend import Node, expression_children
from crank_lang.semantics.drop_calls import DropCalls
from crank_lang.semantics.function_effects import _KNOWN_INTRINSICS, _KNOWN_NODES as _EFFECT_NODES

NAMES = ("files", "anywhere", "process", "network", "listen", "random", "input", "output", "args", "env", "clock", "threads", "extern", "unsafe")
# A builtin or syntax this module has no entry for. No list can allow it.
UNKNOWN = "unknown"
# The library of a source file whose owner is not certain. No table can name it, so nothing is allowed to it.
UNOWNED = "(no library)"
_KNOWN_NODES = _EFFECT_NODES | {"static_table", "c_function", "c_null", "simd"}
# Only these lowered operations act entirely on local values. Their operands
# still contribute every use and edge. Review future SIMD operations separately.
_LOCAL_SIMD = frozenset({"splat", "from_array", "to_array", "extract", "replace",
                         "wrapping_add", "equal", "not_equal"})
# Every intrinsic that reaches the host has exactly one name here.
HOST_FUNCTIONS = {
    "host_process_pipeline": "process", "host_process_inherit": "process",
    "host_process_start": "process", "host_process_stop": "process", "host_process_wait_any": "process",
    "host_path_open": "anywhere", "host_process_run": "process", "host_process_read": "process", "host_process_close": "process",
    "host_file_read_cancel": "files",
    "host_file_read_at_cancel": "files",
    "host_file_write_cancel": "files",
    "host_stdin_read_cancel": "input",
    "host_stream_write_cancel": "output",
    "host_file_writeback": "files", "host_file_sync_data": "files",
    "host_file_read": "files", "host_file_read_at": "files", "host_file_write": "files", "host_file_sync": "files", "host_file_modified_ns": "files", "host_file_size": "files", "host_file_kind": "files", "host_file_truncate": "files", "host_file_close": "files",
    "host_dir_create": "files", "host_dir_change": "files", "host_dir_rename": "files", "host_dir_mode": "files", "host_dir_open": "files", "host_dir_open_file": "files", "host_dir_lock": "files", "host_dir_list": "files", "allocator_read_file": "files",
    "host_net_grant_wait": "network",
    "host_net_listen": "listen",
    "host_net_serve": "listen", "host_net_serve_read": "network", "host_net_serve_write": "network",
    "host_net_grant_claim": "network", "host_net_grant_read": "network", "host_net_grant_write": "network", "host_net_grant_close": "network",
    "host_net_read_cancel": "network", "host_net_write_cancel": "network",
    "host_net_take": "network", "host_net_read": "network", "host_net_write": "network", "host_net_close": "network",
    "host_random_fill": "random",
    "read_stdin": "input", "host_stdin_read": "input", "allocator_read_stdin": "input",
    "print": "output", "write_stdout": "output", "write_stderr": "output",
    "os.args": "args", "os.env": "env", "__time_monotonic_ns": "clock", "__time_wall_ns": "clock", "__time_sleep_ns": "clock",
    "native_allocator": "extern",
}
# What such a function reaches beside that name: this child reads and writes the standard streams of the program.
ALSO_REACHED = {"host_process_inherit": ("input", "output")}


# How a call was chosen. Unmarked edges were chosen by the function itself, so an
# edge that no pass marks is charged: a missing mark can only refuse too much.
_CLOSURE, _TYPE, _VALUE = "closure", "type", "value"
# The only nodes that name a function or a use themselves; every other node is read for its kind and its parts.
_NAMING_NODES = frozenset({"unsafe", "function_ref", "c_function", "call", "record", "variant"})  # a function, a use or a type


class _Edge:
    """One way a function names another one."""
    __slots__ = ("target", "node", "supplied", "forwards_closures", "forwards_types")

    def __init__(self, target, node, supplied=None, attrs=None):
        self.target, self.node, self.supplied = target, node, supplied
        self.forwards_closures = bool(attrs and attrs.get("forwards_closures"))
        self.forwards_types = bool(attrs and attrs.get("forwards_types"))


class HostUses:
    """The host functions each function of one lowered program uses directly, and the functions it names."""
    def __init__(self, ir):
        self.ir = ir
        self.drops = DropCalls(ir)
        self.known = {}
        self.made = {}  # function -> the records and enums that its literals make

    def direct(self, name):
        """({use: (host function, node)}, [edges]) of one function, in source order."""
        if name not in self.known: self.known[name] = self._scan(self.ir.functions[name])
        return self.known[name]

    def _scan(self, function):
        ir, uses, edges = self.ir, {}, []
        if function.value in ir.imported:
            # What its module found already holds the uses of everything it calls.
            return {use: (function.value, function) for use in ir.imported[function.value].host}, []
        # Each table is looked up once a function instead of once a node.
        functions, foreign, call_parts = ir.functions, ir.foreign_functions, ir.call_parts
        known_nodes, known_intrinsics, host_functions = _KNOWN_NODES, _KNOWN_INTRINSICS, HOST_FUNCTIONS
        pending = list(reversed(function.children))
        pop, extend = pending.pop, pending.extend
        while pending:
            node = pop()
            if node.__class__ is not Node and not isinstance(node, Node): continue
            kind, attrs = node.kind, node.attrs
            if kind not in known_nodes or (kind == "simd" and node.value not in _LOCAL_SIMD):
                uses.setdefault(UNKNOWN, (kind, node))
            if kind in _NAMING_NODES:
                target = None
                if (kind == "record" or kind == "variant") and "resolved" in attrs:  # else its destruction stays in place
                    self.made.setdefault(function.value, set()).add(attrs["resolved"].name)
                elif kind == "unsafe": uses.setdefault("unsafe", ("unsafe", node))
                elif kind == "function_ref": target = node.value
                elif kind == "c_function": target = attrs["callee"]
                elif kind == "call" and not attrs.get("indirect"): target = call_parts(node)[0]
                if target == "__task_parallel": uses.setdefault("threads", ("task.parallel", node))
                if target in functions:
                    edges.append(_Edge(target, node, attrs.get("supplied"), attrs))
                    if "names_function" in attrs:
                        if attrs["names_function"] in functions: edges.append(_Edge(attrs["names_function"], node))
                        else: uses.setdefault(UNKNOWN, (attrs["names_function"], node))
                elif target in foreign: uses.setdefault("extern", (target, node))
                elif target in host_functions:
                    uses.setdefault(host_functions[target], (target, node))
                    for use in ALSO_REACHED.get(target, ()): uses.setdefault(use, (target, node))
                elif target is not None and target not in known_intrinsics: uses.setdefault(UNKNOWN, (target, node))
                # Only a call leaves out operands (expression_children).
                operands = expression_children(node) if kind == "call" else node.children
            else:
                operands = node.children
            if "body" in attrs or "else" in attrs or "arms" in attrs or "fields" in attrs:
                nested = [*expression_children(node)]
                for key in ("body", "else", "arms"): nested.extend(attrs.get(key, ()))
                nested.reverse()
                extend(nested)
            # Most nodes are plain expressions: their operands go on as they are.
            elif operands: extend(operands[::-1])
        supplied = self.drops.supplied_to(function)
        edges += [_Edge(name, node, _TYPE if name in supplied else None)
                  for name, node in self.drops.of_function(function).items()]
        return uses, edges

    def reachable(self, roots):
        """Every function the roots can run, whoever chose it."""
        pending = [name for name in dict.fromkeys(roots) if name in self.ir.functions]
        seen = set(pending)
        while pending:
            for edge in self.direct(pending.pop())[1]:
                if edge.target not in seen: seen.add(edge.target); pending.append(edge.target)
        return seen

    def made_in(self, functions):
        """The records and enums that literals of these functions make, each of which reachable() has read."""
        return frozenset().union(*(made for name, made in self.made.items() if name in functions))

    def charged(self, starts):
        """use -> (chain, node in the first function): what the code of starts answers for.

        A call that the function's own caller chose (through a ref fn, own fn or type
        parameter) is not followed from a start, because the code that supplied the
        choice has an unmarked edge of its own. A state is therefore a function plus
        whether its closure and its type choices were made on the way here."""
        found, parents = {}, {}
        pending = deque()
        for name in starts:
            state = (name, False, False)
            if state not in parents: parents[state] = None; pending.append(state)
        while pending:
            state = pending.popleft()
            name, closures, types = state
            uses, edges = self.direct(name)
            for use, (host, node) in uses.items():
                if use in found: continue
                chain, first, at = [name], node, state
                while parents[at] is not None:
                    at, first = parents[at]
                    chain.append(at[0])
                found[use] = ([*reversed(chain), host], first)
            for edge in edges:
                if edge.supplied == _VALUE or edge.supplied == _CLOSURE and not closures or edge.supplied == _TYPE and not types:
                    continue
                following = (edge.target, closures or not edge.forwards_closures, types or not edge.forwards_types)
                if following not in parents:
                    parents[following] = (state, edge.node)
                    pending.append(following)
        return {use: found[use] for use in (*NAMES, UNKNOWN) if use in found}


def compute_host_uses(ir):
    """Function -> name -> a shortest call chain from that function to the host function."""
    graph = HostUses(ir)
    callers = {name: [] for name in ir.functions}
    direct = {name: graph.direct(name)[0] for name in sorted(ir.functions)}
    for name in direct:
        for target in dict.fromkeys(edge.target for edge in graph.direct(name)[1]): callers[target].append(name)
    result = {name: {} for name in direct}
    for use in NAMES:
        # Breadth first from the functions that use the host directly, so each chain is a shortest one.
        following = {name: None for name in direct if use in direct[name]}
        pending = deque(following)
        while pending:
            target = pending.popleft()
            for caller in callers[target]:
                if caller not in following: following[caller] = target; pending.append(caller)
        for name in following:
            chain = [name]
            while following[chain[-1]] is not None: chain.append(following[chain[-1]])
            result[name][use] = [*chain, direct[chain[-1]][use][0]]
    return result


def library_roots(ir):
    """(entry points that count for the project, the same plus the tests, which count for every library).

    C may call a callback by its symbol, so each one is an entry point."""
    entries = [name for name in ("main", *sorted(ir.exports.values())) if name in ir.functions]
    entries += sorted(name for name, fn in ir.foreign_functions.items() if fn.attrs.get("callback") and name in ir.functions)
    return entries, [*entries, *(name for name in ir.functions if name.startswith("__test_"))]


class Libraries:
    """Which library owns a source file (frontend/modules.module_owners)."""
    def __init__(self, owners, bundled):
        self.owners = owners
        self.bundled = frozenset(Path(folder) for folder in bundled)
        self._inside = self.bundled, {}  # (the folders it was asked of, file -> below one of them)

    def owner(self, file):
        """The library name; None for base: and core:, whose uses count for the code that calls them;
        UNOWNED, which no table can allow anything, for a file that no import explains."""
        # Source paths are resolved by the module loader. Compare their path
        # components, so a bundled folder also owns its files on Windows.
        owner = self.owners.get(file)
        if owner is not None: return owner
        if not file: return UNOWNED
        # Many functions share a file, and its folders are compared as paths. The answer
        # holds for one set of bundled folders, so it is kept with that set.
        bundled, inside = self._inside
        if bundled is not self.bundled: bundled, inside = self._inside = self.bundled, {}
        found = inside.get(file)
        if found is None: found = inside[file] = not bundled.isdisjoint(Path(file).parents)
        return None if found else UNOWNED


def readable(name):
    """A lowered function name as the source spells it: no module, instance or closure number."""
    name = re.sub(r"__(?:ct_\d+_*|closure\d+|for_mut_\d+_*)$", "", re.sub(r"(^|__)m\d+__", r"\1", name))
    if name.startswith(("closure_body_", "closure_entry_")) or re.match(r"closure\d+(?:_\d+)?__", name): return "closure"
    method = re.fullmatch(r"([\w.]+?)__([\w.]+)__(\w+)", name)
    return f"{method[1]}.{method[3]} of {method[2]}" if method and not name.startswith("__") else name


def display_chain(ir, libraries, chain):
    """The chain of a report, each function with the library that owns it; compiler helpers are left out."""
    shown = []
    for name in chain[:-1]:
        if name.startswith(("__task_", "__time_", "closure_call_", "closure_make_", "closure_entry_")): continue
        library = libraries.owner(getattr(ir.functions[name].token, "file", "") or "")
        text = readable(name)
        shown.append(text if library in {None, "project"} else f"{library}.{text}")
    return [*shown, chain[-1]]


def answering_file(graph, name, libraries):
    """The source file whose library answers for what a function does, or None."""
    function = graph.ir.functions[name]
    file = getattr(function.token, "file", "") or ""
    # A helper the compiler wrote answers only for what it does itself: its callers are charged for the rest.
    if function.attrs.get("compiler_helper") or not file and not graph.direct(name)[0]: return None
    return None if libraries.owner(file) is None else file


def compute_library_uses(ir, libraries):
    """library -> use -> (chain, node): what the reachable code of each library answers for."""
    graph = HostUses(ir)
    entries, tested = library_roots(ir)
    project, every = graph.reachable(entries), graph.reachable(tested)
    starts = {}
    for name in ir.functions:
        file = answering_file(graph, name, libraries)
        if file is None: continue
        library = libraries.owner(file)
        if name in (project if library == "project" else every):
            starts.setdefault(library, []).append(name)
    return {library: graph.charged(starts[library]) for library in sorted(starts)}


def module_calls(graph, bundled, *, exported=()):
    """Return library calls and the host uses exported to importing modules.

    Each function needs its direct edges, including calls to helpers whose
    file does not answer for a library. If no direct use exists anywhere
    (including in imported summaries), no walk from any root can find one.
    """
    libraries, calls, summaries = Libraries({}, bundled), {}, {}
    imported = graph.ir.imported
    active = any(facts.host for facts in imported.values()) or any(
        graph.direct(name)[0] for name in graph.ir.functions if name not in imported)
    for name in exported:
        summaries[name] = tuple(graph.charged([name])) if active else ()
    for name in graph.ir.functions:
        if name in imported: continue
        file = answering_file(graph, name, libraries)
        uses = ()
        if active and file is not None:
            uses = summaries[name] if name in summaries else tuple(graph.charged([name]))
        calls[name] = file, uses, tuple(dict.fromkeys(edge.target for edge in graph.direct(name)[1]))
    return calls, summaries


def join_library_uses(modules, entry, libraries):
    """library -> uses, as compute_library_uses finds them, from the module_calls of each module.

    A copy of a generic function has a name in the module that made it only, so a name is looked up there first."""
    home = {name: module for module, calls in modules.items() for name in calls}
    result = {}
    for tests in (False, True):
        pending = [(entry, name) for name in modules[entry] if name == "main" or tests and name.startswith("__test_")]
        seen = set(pending)
        while pending:
            module, name = pending.pop()
            file, uses, targets = modules[module][name]
            library = None if file is None else libraries.owner(file)
            if library is not None and (library != "project" or not tests): result.setdefault(library, set()).update(uses)
            for target in targets:
                following = (module if target in modules[module] else home[target]), target
                if following not in seen: seen.add(following); pending.append(following)
    return result
