"""One function for a long destruction, instead of its text at every exit that ends such a value.

A record or an enum that owns much, such as an own fn with one environment for each closure of its signature,
took a test and a release for each of its parts at each exit of each function: the output grew with the parts
times the exits, and so did the stack of a debug build. Its destruction is a function of the program now, so
every backend declares and calls it like any other. The body is empty here: a backend writes it from the
DestructionPlan of the type, which names the function (DestructionPlan.function).

An exit that propagates an error calls the function. Any other end of a value keeps its destruction in place,
where the optimizer sees which owners are gone already, unless the destruction is very long: in a loop that
makes and ends an enum of five variants the call cost 43% more instructions.

After the call the value owns nothing, in every backend: the data pointer and the length of each buffer, each
arena and the tag of each enum are zero, in the elements of a fixed array too. A second call, or the same
destruction written in place, finds nothing to free; other words, and what freed storage held, are left as they
were. The callers need that, because the end of a scope destroys a value again that was dropped after its last
use. Only a Cleanup body would run twice, so an owner with one is forgotten where it ends.
"""
from crank_lang.frontend.frontend import Node, Ty, VOID
from crank_lang.semantics.ownership import owns

PREFIX = "__destroy_"
LONG = 24        # steps from which a destruction is a function; measured over the applications, examples and tests/pass
VERY_LONG = 100  # steps from which every end of a value calls it, not only a failing exit


def add_destruction_functions(ir):
    """Give each record and enum with a long destruction its function."""
    owners = [name for name in ir.records if owns(Ty(name), ir.records)]
    if not owners: return  # a small program never loads the plans; the check limits how deep owners nest
    from crank_lang.backends.shared.backend_cleanup import DestructionPlans, nested_plan
    plans, steps = DestructionPlans(ir.records), {}

    def length(plan):
        if plan.ty not in steps:
            steps[plan.ty] = sum(2 if nested is None else 2 + length(nested) for nested in map(nested_plan, plan.actions))
        return steps[plan.ty]

    for name in owners:
        plan = plans.plan(Ty(name))
        if not plan.owns or length(plan) < LONG: continue
        function, record = PREFIX + name, ir.records[name]
        value = Node("param", record.token, "value", attrs={"type": Ty(name), "mutable": True, "comptime": False})
        ir.functions[function] = Node("fn", record.token, function, attrs={
            "params": [value], "return": VOID, "using": None, "constraints": [], "destroys": True})
        record.attrs["destroyed_by"] = function, length(plan) >= VERY_LONG
    length = None  # its own closure cell would keep the plans until a full collection
