"""Lower checked exhaustive matches to ordinary scopes, branches, and payload moves.

Each match evaluates its scrutinee once. Owning scrutinees transfer into a hidden
local; an active payload is taken once into its arm's immutable local. The existing
ownership, origin, liveness, and exit-cleanup passes then handle the lowered tree.
"""
from frontend import Node, Ty, BOOL


def lower_matches(ir):
    counter = 0

    def block(body):
        nonlocal counter
        result = []
        for node in body:
            if node.kind == "match":
                counter += 1
                name = f"@match_{counter}"
                value = node.children[0]; ty = value.attrs["resolved"]
                def reference(): return Node("name",node.token,name,attrs={"resolved":ty})
                binding = Node("bind",node.token,name,[value],{"resolved":ty,"type":ty,"mutable":False})
                branches = []
                for arm in reversed(node.attrs["arms"]):
                    arm_body = block(arm.children)
                    payload_name = arm.attrs["payload_name"]
                    if payload_name not in {None,"_"}:
                        payload = arm.attrs["type"]
                        take = Node("enum_take",arm.token,children=[reference()],attrs={"tag":arm.attrs["tag"],"resolved":payload})
                        arm_body.insert(0,Node("bind",arm.token,payload_name,[take],{"type":payload,"resolved":payload,"mutable":False}))
                    if not branches:
                        branches = arm_body
                        # Keep an explicit branch even for an empty final arm.
                        if not branches: branches = [Node("if",arm.token,children=[Node("literal",arm.token,True,attrs={"resolved":BOOL})],attrs={"body":[],"else":[]})]
                    else:
                        condition = Node("enum_is",arm.token,children=[reference()],attrs={"tag":arm.attrs["tag"],"resolved":BOOL})
                        branches = [Node("if",arm.token,children=[condition],attrs={"body":arm_body,"else":branches})]
                # A scope represented by if(true) keeps hidden bindings inaccessible
                # to source and lets existing return/break/continue cleanup work.
                result.append(Node("if",node.token,children=[Node("literal",node.token,True,attrs={"resolved":BOOL})],attrs={"body":[binding,*branches],"else":[],"match_scope":True}))
            else:
                for key in ("body","else"):
                    if key in node.attrs: node.attrs[key] = block(node.attrs[key])
                result.append(node)
        return result

    for fn in ir.functions.values(): fn.children = block(fn.children)
