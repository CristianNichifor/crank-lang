"""One function for a long destruction, instead of its text at every exit that ends such a value.

A record or an enum that owns much, such as an own fn with one environment for each closure of its signature,
took a test and a release for each of its parts at each exit of each function: the output grew with the parts
times the exits, and so did the stack of a debug build. A backend adds a function for it to its program, once it
has left out what nothing reaches, and declares and calls it like any other. The body is empty: the backend
writes it from the DestructionPlan of the type, which names the function (DestructionPlan.function). A check
and the interpreter have no such functions.

An exit that propagates an error calls the function. Any other end of a value keeps its destruction in place,
where the optimizer sees which owners are gone already, unless the destruction is very long: in a loop that
makes and ends an enum of five variants the call cost 43% more instructions.

After the call the value owns nothing, in every backend: the data pointer and the length of each buffer, each
arena and the tag of each enum are zero, in the elements of a fixed array too. A second call, or the same
destruction written in place, finds nothing to free; other words, and what freed storage held, are left as they
were. The callers need that, because the end of a scope destroys a value again that was dropped after its last
use. Only a Cleanup body would run twice, so an owner with one is forgotten where it ends.
"""
from dataclasses import replace

from crank_lang.backends.shared.backend_cleanup import DestructionPlans
from crank_lang.frontend.frontend import Node, Ty, VOID


def with_destruction_functions(ir):
    """(the program with a function for each long destruction of a value that it may hold, its DestructionPlans)."""
    if not ir.functions: return ir, DestructionPlans(ir.records)  # nothing ends a value
    named = _records_named(ir)
    plans = DestructionPlans(ir.records, named)
    for name in named: plans.plan(Ty(name))
    if not plans.functions: return ir, plans
    added, binding = {}, max(ir.binding_info, default=0)
    for function, ty in plans.functions.items():
        # A Cleanup body that was left out: no function of the program destroys such a value, it only refers to one.
        if any(name not in ir.functions for name in plans.drop_functions(ty)): continue
        token = ir.records[ty.name].token
        binding += 1
        value = Node("param", token, "value", attrs={"binding": binding, "type": ty, "mutable": True, "comptime": False})
        added[function] = Node("fn", token, function, attrs={
            "params": [value], "return": VOID, "using": None, "constraints": [], "destroys": True})
    plans.functions = {name: ty for name, ty in plans.functions.items() if name in added}
    return replace(ir, functions={**ir.functions, **added}) if added else ir, plans


def _records_named(ir):
    """The records and enums that the functions take, return or make in a literal, with those that their fields hold.

    A value of another type can only be a part of one that a container of these holds, which names its type as well.
    Where every function of the check is kept, each record counts."""
    if ir.made_records is None: return dict.fromkeys(ir.records)
    found, seen = {}, set()
    pending = [Ty(name) for name in ir.made_records]
    for function in ir.functions.values():
        pending.append(function.attrs["return"])
        pending.extend(param.attrs["type"] for param in function.attrs["params"])
    while pending:
        ty = pending.pop()
        if ty in seen: continue
        seen.add(ty)
        pending.extend(part for part in (ty.elem, ty.size, *ty.args) if type(part) is Ty)
        if ty.name in ir.records:
            found[ty.name] = None
            pending.extend(field.attrs["type"] for field in ir.records[ty.name].children)
    return dict.fromkeys(name for name in ir.records if name in found)
