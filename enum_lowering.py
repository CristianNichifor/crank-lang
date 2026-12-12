"""Lower checked exhaustive matches to ordinary scopes, branches, and payload moves.

Each match evaluates its scrutinee once. Consuming matches transfer a scrutinee
and take its active payload. Borrowed matches capture places for both values.
An arm with named fields reads them from the payload record: as aliases when
borrowed, as plain copies when nothing is owned, and otherwise through one
destructure operation, which transfers every owner at once.
"""
from frontend import Node, Ty, BOOL, NUMBERS, mentions_ref
from ownership import affine


def _field_reads(arm, access, borrowed, owning, drop_impls, returns_ref):
    """The statements that bind an arm's named fields from its payload access."""
    payload, token = arm.attrs["type"], arm.token
    bindings = arm.attrs["bindings"]
    if all(field.value == "_" for field in bindings): return []  # like Variant(_)
    # With a Drop impl in the program, a record can own without an owning field;
    # the ownership pass then corrects the operation's owning mark.
    if not borrowed and (owning or drop_impls):
        for field in bindings:
            # An ignored owner still leaves the enum; unused, it is destroyed at once.
            if field.value == "_": field.value = f"_@{field.attrs['field']}@{token.start}"
        return [Node("destructure", token, payload.name, [access],
                     {"type": payload, "resolved": payload, "pattern": {b.attrs["field"]: b for b in bindings},
                      "bindings": bindings, "owning": owning})]
    used = [field for field in bindings if field.value != "_"]
    name = f"@fields_{token.start}"
    whole = Node("bind", token, name, [access], {"type": payload, "resolved": payload, "mutable": False})
    reads = [whole]
    for field in used:
        ty = field.attrs["type"]
        member = Node("member", field.token, field.attrs["field"], [Node("name", token, name, attrs={"resolved": payload})],
                      {"resolved": ty})
        reads.append(Node("bind", field.token, field.value, [member], {"type": ty, "resolved": ty, "mutable": False}))
    if borrowed:
        for read in reads:
            # The matched value is frozen in the arm, so a scalar is read once
            # instead of through its address, unless a ref to it may be returned.
            scalar = read.attrs["type"].elem is None and (read.attrs["type"].name in NUMBERS or read.attrs["type"] == BOOL)
            if returns_ref or not scalar: read.attrs["borrow_alias"] = True
    return reads


def lower_matches(ir, drop_impls=False):
    counter = 0; returns_ref = False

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
                else:
                    # The ownership pass refuses to take a Drop enum apart, and names E712 for field patterns.
                    if any("bindings" in arm.attrs for arm in node.attrs["arms"]): binding.attrs["field_pattern"] = True
                    if any(arm.attrs["payload_name"] not in {None, "_"} or any(b.value != "_" for b in arm.attrs.get("bindings", ()))
                           for arm in node.attrs["arms"]): binding.attrs["payload_taken"] = True
                branches = []
                if node.attrs.get("wildcard"):
                    # The wildcard arm is the rest branch; every variant arm keeps its test.
                    branches = block(node.attrs["else"]) or [Node("if",node.token,children=[Node("literal",node.token,True,attrs={"resolved":BOOL})],attrs={"body":[],"else":[]})]
                for arm in reversed(node.attrs["arms"]):
                    arm_body = block(arm.children)
                    payload_name = arm.attrs["payload_name"]
                    access = None
                    if "bindings" in arm.attrs:
                        payload = arm.attrs["type"]
                        access = Node("enum_borrow" if borrowed else "enum_take", arm.token,
                                      children=[reference()], attrs={"tag": arm.attrs["tag"], "resolved": payload})
                        arm_body[:0] = _field_reads(arm, access, borrowed, affine(payload, ir.records), drop_impls, returns_ref)
                    elif payload_name not in {None,"_"}:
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

    for fn in ir.functions.values():
        returns_ref = mentions_ref(fn.attrs["return"])
        fn.children = block(fn.children)
