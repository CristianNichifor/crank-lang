"""E712: a function that calls itself on every path, so no call of it returns.

Clang finds these under -Winfinite-recursion, for native code only and in terms
of the emitted C. This is the same rule on the specialised source tree, so every
backend rejects the program at the source position. It answers "every path" only
when it is sure: a path that may return, propagate an error, fail an assertion or
loop forever before the call keeps the function legal.

Mutual recursion is the same rule on a cycle: f calls g on every path, g calls f
on every path. A cycle in which some function has a path that does not make the
next call, such as is_even and is_odd with a base case, is legal.
"""
import re
from crank_lang.frontend.error_handlers import endless
from crank_lang.frontend.frontend import Fault

# What evaluating an expression does first: call the function again, or possibly
# leave it (an error propagated by try, a failed assertion).
CALLS, LEAVES = "calls", "leaves"
# How a statement list can end on a path that has not called the function.
NEXT, EXIT, BREAK, CONTINUE = "next", "exit", "break", "continue"

_STRICT = frozenset({"call", "binary", "prefix", "cast", "member", "index", "slice", "array", "record",
                     "variant", "deref", "bind", "assign", "destructure", "expr", "return"})


def _evaluate(node, name):
    operands = [*node.children, *node.attrs.get("fields", {}).values()]
    found = [_evaluate(operand, name) for operand in operands]
    if node.kind == "binary" and node.value in {"and", "or", "catch"}:
        # Only the left operand always runs.
        if found[0] is not None: return found[0]
        return LEAVES if LEAVES in found else None
    if LEAVES in found: return LEAVES
    if CALLS in found and node.kind in _STRICT: return CALLS
    if node.kind == "prefix" and node.value == "try": return LEAVES
    if node.kind == "call":
        if node.attrs.get("callee") == name: return CALLS
        if node.children[0].value in {"assert", "assert_equal"}: return LEAVES
    return None


def _loop(node, name):
    ends = _block(node.attrs["body"], name)
    if not endless(node): return {NEXT} | (ends & {EXIT})
    # An endless iteration that never calls the function is a path of its own.
    return ({NEXT} if BREAK in ends else set()) | ({EXIT} if ends - {BREAK} else set())


def _statement(node, name):
    kind, attrs = node.kind, node.attrs
    if kind == "defer": return {NEXT}
    if kind in {"break", "continue"}:
        # A labelled jump may leave any enclosing loop.
        return {EXIT} if node.value is not None else {BREAK if kind == "break" else CONTINUE}
    first = [_evaluate(child, name) for child in node.children]
    if LEAVES not in first and CALLS in first: return set()
    ends = {EXIT} if LEAVES in first else set()
    if kind == "return": return {EXIT}
    if kind in {"while", "for"}: return ends | _loop(node, name)
    if kind == "if":
        ends |= _block(attrs["body"], name)
        # A match always enters its body, and the scope of its wildcard arm in a match on text.
        return ends if attrs.get("literal_match") or attrs.get("text_search") and attrs.get("match_scope") else ends | _block(attrs["else"], name)
    if kind == "match":
        for arm in attrs["arms"]: ends |= _block(arm.children, name)
        return ends | _block(attrs["else"], name) if attrs.get("wildcard") else ends
    if kind in {"unsafe", "with"}: return ends | _block(attrs["body"], name)
    return ends | {NEXT}


def _block(body, name):
    ends = set()
    for node in body:
        reached = _statement(node, name)
        ends |= reached - {NEXT}
        if NEXT not in reached: return ends
    return ends | {NEXT}


def endless_recursion(functions):
    """The fault for the first of the functions, each known to call itself, that does so on every path, or None."""
    for fn in functions:
        if fn.children and not _block(fn.children, fn.value):
            return Fault("E712", "Every path through this function calls it again, so no call returns", fn.token,
                         "Return before the recursive call on some path.")
    return None


_NESTED = frozenset({"body", "else", "arms", "fields"})


def _callees(fn, known):
    found, stack = set(), list(fn.children)
    pop, push = stack.pop, stack.extend
    while stack:
        node = pop()
        attrs = node.attrs
        if node.kind == "call":
            callee = attrs.get("callee")
            if callee in known: found.add(callee)
        if node.children: push(node.children)
        # Most nodes carry none of these keys: one test replaces four lookups.
        if not _NESTED.isdisjoint(attrs):
            for key in ("body", "else", "arms"):
                if key in attrs: push(attrs[key])
            if "fields" in attrs: push(attrs["fields"].values())
    return found


def _components(graph):
    """The strongly connected components of graph (name -> set of names) with two or more members."""
    index, low, on_stack, stack, found, counter = {}, {}, set(), [], [], [0]
    for root in graph:
        if root in index: continue
        work = [(root, iter(sorted(graph[root])))]
        index[root] = low[root] = counter[0]; counter[0] += 1
        stack.append(root); on_stack.add(root)
        while work:
            name, successors = work[-1]
            for successor in successors:
                if successor not in index:
                    index[successor] = low[successor] = counter[0]; counter[0] += 1
                    stack.append(successor); on_stack.add(successor)
                    work.append((successor, iter(sorted(graph[successor]))))
                    break
                if successor in on_stack: low[name] = min(low[name], index[successor])
            else:
                work.pop()
                if work: low[work[-1][0]] = min(low[work[-1][0]], low[name])
                if low[name] == index[name]:
                    members = set()
                    while True:
                        member = stack.pop(); on_stack.discard(member); members.add(member)
                        if member == name: break
                    if len(members) > 1: found.append(members)
    return found


def _source_name(name):
    return re.sub(r"^m\d+__", "", name)


def _cycle(edges, start):
    """A path start -> ... -> start along edges (name -> set of names), or None."""
    path, choices, visited = [start], [iter(sorted(edges[start]))], set()
    while choices:
        for following in choices[-1]:
            if following == start: return [*path, start]
            if following not in visited and following in edges:
                visited.add(following)
                path.append(following); choices.append(iter(sorted(edges[following])))
                break
        else:
            path.pop(); choices.pop()
    return None


def mutual_recursion(functions, *, settled_calls=None):
    """The fault for a cycle of two or more functions that each call the next on every path, or None.

    functions maps a name to its function. The message names the cycle: a -> b -> a.
    settled_calls holds direct edges to other functions collected when
    lowering bodies that the concrete checker did not need to revisit."""
    graph = {}
    for name, fn in functions.items():
        calls = None if settled_calls is None else settled_calls.get(name)
        if calls is None:
            calls = _callees(fn, functions)
            calls.discard(name)
        graph[name] = calls
    for members in _components(graph):
        # The calls a function makes on every path; a cycle needs one in each member.
        always = {name: {callee for callee in graph[name] & members if not _block(functions[name].children, callee)}
                  for name in members}
        for start in sorted(members, key=lambda n: (functions[n].token.line, functions[n].token.col, n)):
            cycle = _cycle(always, start)
            if cycle:
                shown = " -> ".join(_source_name(name) for name in cycle)
                return Fault("E712", f"These functions call each other on every path, so no call returns: {shown}",
                             functions[start].token, "Return before the call on some path of one of them.")
    return None
