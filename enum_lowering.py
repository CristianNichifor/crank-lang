"""Lower checked exhaustive matches to ordinary scopes, branches, and payload moves.

Each match evaluates its scrutinee once. Consuming matches transfer a scrutinee
and take its active payload. Borrowed matches capture places for both values.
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
                borrowed = node.attrs.get("borrowed", False)
                def reference(): return Node("name",node.token,name,attrs={"resolved":ty})
                binding = Node("bind",node.token,name,[value],{"resolved":ty,"type":ty,"mutable":False})
                if borrowed: binding.attrs["borrow_alias"] = True
                elif any(arm.attrs["payload_name"] not in {None, "_"} for arm in node.attrs["arms"]):
                    # The ownership pass refuses to take a Drop enum apart.
                    binding.attrs["payload_taken"] = True
                branches = []
                if node.attrs.get("wildcard"):
                    # The wildcard arm is the rest branch; every variant arm keeps its test.
                    branches = block(node.attrs["else"]) or [Node("if",node.token,children=[Node("literal",node.token,True,attrs={"resolved":BOOL})],attrs={"body":[],"else":[]})]
                for arm in reversed(node.attrs["arms"]):
                    arm_body = block(arm.children)
                    payload_name = arm.attrs["payload_name"]
                    access = None
                    if payload_name not in {None,"_"}:
                        payload = arm.attrs["type"]
                        access = Node("enum_borrow" if borrowed else "enum_take", arm.token,
                                      children=[reference()], attrs={"tag": arm.attrs["tag"], "resolved": payload})
                        payload_binding = Node("bind", arm.token, payload_name, [access],
                                               {"type": payload, "resolved": payload, "mutable": False})
                        if borrowed: payload_binding.attrs["borrow_alias"] = True
                        arm_body.insert(0, payload_binding)
                    if access is not None:
                        # The arm's own test proves the tag; the last arm has
                        # only the failed tests of the arms before it.
                        access.attrs["tag_known"] = "tested" if branches else "rest"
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
