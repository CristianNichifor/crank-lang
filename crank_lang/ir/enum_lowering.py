"""Lower checked exhaustive matches to ordinary scopes, branches, and payload moves.

Each match evaluates its scrutinee once. Consuming matches transfer a scrutinee
and take its active payload. Borrowed matches capture places for both values.
An arm with named fields reads them from the payload record: as aliases when
borrowed, as plain copies when nothing is owned, and otherwise through one
destructure operation, which transfers every owner at once.

An arm of several variants that bind names has one body. What it reads says where each
variant keeps it, and the backends choose by the tag:
- "tags" on enum_take or enum_borrow: whole payloads of one type, which start at one place.
- "layouts" on enum_borrow, ((tag, field or None), ...): the place is that field of the
  variant that is there, or its whole payload (None). resolved is the type of the field.
- "layouts" on the enum_take of a destructure, ((tag, payload type, (field or None, ...),
  ((ignored field, its type, its token), ...)), ...): one field for each binding, and the ignored owners,
  which are destroyed at once. The operation empties the enum, whichever variant is there.
"""
from crank_lang.frontend.frontend import Node, BOOL, NUMBERS, VOID, mentions_ref
from crank_lang.semantics.ownership import affine


def _field_reads(arm, access, borrowed, owning, returns_ref):
    """The statements that bind an arm's named fields from its payload access."""
    payload, token = arm.attrs["type"], arm.token
    bindings = arm.attrs["bindings"]
    if all(field.value == "_" for field in bindings): return []  # like Variant(_)
    if not borrowed and owning:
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


def _shared_reads(arm, access, borrowed, records, enum_type, returns_ref):
    """The statements that bind the names of an arm of several variants, not all of them whole payloads.

    access(kind, tag, type) makes a payload access to the scrutinee."""
    parts = [arm, *arm.attrs["alternatives"]]
    named = [b for b in arm.attrs["bindings"] if b.value != "_"] if "bindings" in arm.attrs else [arm]
    names = [arm.attrs["payload_name"] if b is arm else b.value for b in named]
    # name -> the field that holds it, or None for the whole payload.
    places = [{b.value: b.attrs["field"] for b in part.attrs["bindings"] if b.value != "_"} if "bindings" in part.attrs
              else {part.attrs["payload_name"]: None} for part in parts]
    # Even plain fields in a consuming arm must take their payload when
    # the enum itself has Cleanup. Ownership rejects that take with E332.
    owning = not borrowed and any(affine(part.attrs["type"], records) for part in parts)
    if not borrowed and (owning or records[enum_type.name].attrs.get("drop")):
        # The owners of all variants leave the enum at once. A record that owns stands for the others.
        first = next((part for part in parts if "bindings" in part.attrs and affine(part.attrs["type"], records)),
                     next(part for part in parts if "bindings" in part.attrs))
        payload, bound = first.attrs["type"], {b.value: b for b in first.attrs["bindings"]}
        take = access("enum_take", first.attrs["tag"], payload)
        take.attrs["layouts"] = tuple(
            (part.attrs["tag"], part.attrs["type"], tuple(place[name] for name in names),
             # The last field ends first, as when each had a name.
             tuple((b.attrs["field"], b.attrs["type"], b.token) for b in reversed(part.attrs.get("bindings", ()))
                   if b.value == "_" and affine(b.attrs["type"], records)))
            for part, place in zip(parts, places))
        bindings = [bound[name] for name in names]
        return [Node("destructure", arm.token, payload.name, [take],
                     {"type": payload, "resolved": payload, "pattern": {b.attrs["field"]: b for b in bindings},
                      "bindings": bindings, "owning": owning})]
    reads = []
    for name, declared in zip(names, named):
        ty = declared.attrs["type"]
        place = access("enum_borrow", arm.attrs["tag"], ty)
        place.attrs["layouts"] = tuple((part.attrs["tag"], fields[name]) for part, fields in zip(parts, places))
        if reads: place.attrs["tag_known"] = "tested"  # by the read before it
        read = Node("bind", declared.token, name, [place], {"type": ty, "resolved": ty, "mutable": False})
        # As for one variant, a scalar is read once.
        scalar = ty.elem is None and (ty.name in NUMBERS or ty == BOOL)
        if borrowed and (returns_ref or not scalar): read.attrs["borrow_alias"] = True
        reads.append(read)
    return reads


def _keep_left_payloads(variants, taken, left, records):
    """Mark the takes of a match in which another arm leaves an owner in the scrutinee.

    A take empties the scrutinee, and an owner with a Cleanup impl inside is then no longer
    tracked. Where a take meets an arm that left its payload, the scrutinee stays tracked
    instead: its tag tells at run time whether anything is left to destroy.
    """
    from crank_lang.frontend.error_handlers import diverges
    from crank_lang.semantics.ownership import owns
    if any(owns(variants[tag - 1].attrs["type"], records) for tags, body in left if not diverges(body) for tag in tags):
        for access, body in taken:
            if not diverges(body): access.attrs["payload_left"] = True


def lower_matches(ir, checker=None):
    counter = 0  # within one function, so that no match renames those of another function
    returns_ref = False
    drop_impls = "cleanup" in getattr(checker, "trait_methods", {})
    drops_marked = checker is None

    def mark_drops():
        nonlocal drops_marked
        if not drops_marked:
            # A record that owns only through its Cleanup impl is moved too.
            from crank_lang.semantics.ownership import drop_predicate
            drop_predicate(checker, ir.records)
            drops_marked = True

    def block(body):
        nonlocal counter
        if any("catch_follow" in node.attrs for node in body):
            from crank_lang.frontend.error_handlers import lower_catches
            mark_drops()
            body = lower_catches(body, ir.records)
        result = []
        for node in body:
            if node.kind == "match":
                counter += 1
                name = f"@match_{counter}"
                value = node.children[0]; ty = value.attrs["resolved"]
                borrowed = node.attrs.get("borrowed", False)
                if node.attrs.get("pattern_path") and not borrowed:
                    mark_drops()
                    if affine(ty, ir.records):
                        value = Node("prefix", node.token, "move", [value], {"resolved": ty})
                def reference(): return Node("name",node.token,name,attrs={"resolved":ty})
                binding = Node("bind",node.token,name,[value],
                               {"resolved":ty,"type":ty,"mutable":False,"match_scrutinee":True})
                if borrowed: binding.attrs["borrow_alias"] = True
                else:
                    # Payloads no arm binds end with the scrutinee; ownership refuses one that must be consumed.
                    # A field pattern takes the payload apart, and each field answers for itself.
                    bound = {part.value for arm in node.attrs["arms"] for part in (arm, *arm.attrs.get("alternatives", ()))
                             if part.attrs["payload_name"] not in {None,"_"}
                             or any(field.value != "_" for field in part.attrs.get("bindings",()))}
                    unbound = tuple(v.attrs["type"] for v in ir.records[ty.name].children
                                    if v.value not in bound and v.attrs.get("type") is not None and affine(v.attrs["type"],ir.records))
                    if unbound: binding.attrs["unbound_payloads"] = unbound
                    # The ownership pass reports a borrowed owner here as a pattern error.
                    if any("bindings" in arm.attrs for arm in node.attrs["arms"]): binding.attrs["field_pattern"] = True
                branches = []
                taken, left = [], []  # (access, arm body) and (tags with a payload, arm body)
                carrying = {tag for tag, variant in enumerate(ir.records[ty.name].children, 1)
                            if variant.attrs["type"] != VOID} if drop_impls and not borrowed else set()
                # The file and line of the arm without a test of its own (the last one, or the wildcard), for
                # crank test --coverage: the test before it carries them as rest_arm.
                rest_arm = node.attrs.get("wildcard_arm")
                if node.attrs.get("wildcard"):
                    # The wildcard arm is the rest branch; every variant arm keeps its test.
                    branches = block(node.attrs["else"]) or [Node("if",node.token,children=[Node("literal",node.token,True,attrs={"resolved":BOOL})],attrs={"body":[],"else":[]})]
                    left.append((carrying.difference(*(arm.attrs.get("tags") or (arm.attrs["tag"],) for arm in node.attrs["arms"])), branches))
                for arm in reversed(node.attrs["arms"]):
                    arm_body = block(arm.children)
                    payload_name = arm.attrs["payload_name"]
                    access = None
                    parts = (arm, *arm.attrs.get("alternatives", ()))
                    reads = payload_name not in {None,"_"} or any(field.value != "_" for field in arm.attrs.get("bindings",()))
                    if len(parts) > 1 and (not reads or any("bindings" in part.attrs for part in parts)):
                        if reads:
                            if drop_impls: mark_drops()
                            known = "tested" if branches else "rest"
                            def shared(kind, tag, held):
                                return Node(kind, arm.token, children=[reference()], attrs={"tag": tag, "resolved": held, "tag_known": known})
                            first = _shared_reads(arm, shared, borrowed, ir.records, ty, returns_ref)
                            if first[0].kind == "destructure": access = first[0].children[0]
                            arm_body[:0] = first
                    elif "bindings" in arm.attrs:
                        payload = arm.attrs["type"]
                        access = Node("enum_borrow" if borrowed else "enum_take", arm.token,
                                      children=[reference()], attrs={"tag": arm.attrs["tag"], "resolved": payload})
                        # Only Cleanup on the payload or one of its fields affects
                        # this choice. An unrelated importer may add other impls.
                        if drop_impls and not borrowed: mark_drops()
                        arm_body[:0] = _field_reads(arm, access, borrowed, affine(payload, ir.records), returns_ref)
                    elif payload_name not in {None,"_"}:
                        payload = arm.attrs["type"]
                        access = Node("enum_borrow" if borrowed else "enum_take", arm.token,
                                      children=[reference()], attrs={"tag": arm.attrs["tag"], "resolved": payload})
                        if len(parts) > 1: access.attrs["tags"] = tuple(arm.attrs["tags"])
                        payload_binding = Node("bind", arm.token, payload_name, [access],
                                               {"type": payload, "resolved": payload, "mutable": False})
                        if borrowed: payload_binding.attrs["borrow_alias"] = True
                        arm_body.insert(0, payload_binding)
                    if access is not None:
                        # The arm's own test proves the tag; the last arm has
                        # only the failed tests of the arms before it.
                        access.attrs["tag_known"] = "tested" if branches else "rest"
                    # Variant { field: _ } reads nothing, so its payload stays where it is.
                    if access is not None and any(child is access for first in arm_body[:1] for child in first.children): taken.append((access, arm_body))
                    else: left.append((carrying.intersection(arm.attrs.get("tags") or (arm.attrs["tag"],)), arm_body))
                    if not branches:
                        rest_arm = (arm.token.file, arm.token.line)
                        branches = arm_body
                        # Keep an explicit branch even for an empty final arm.
                        if not branches: branches = [Node("if",arm.token,children=[Node("literal",arm.token,True,attrs={"resolved":BOOL})],attrs={"body":[],"else":[]})]
                    else:
                        condition = None
                        # An arm naming several variants tests each tag; Clang still
                        # turns the chain into one jump table.
                        for tag in arm.attrs.get("tags") or (arm.attrs["tag"],):
                            test = Node("enum_is",arm.token,children=[reference()],attrs={"tag":tag,"resolved":BOOL})
                            condition = test if condition is None else Node("binary",arm.token,"or",[condition,test],{"resolved":BOOL})
                        branches = [Node("if",arm.token,children=[condition],attrs={"body":arm_body,"else":branches})]
                        if rest_arm is not None: branches[0].attrs["rest_arm"] = rest_arm; rest_arm = None
                if taken and any(tags for tags, _ in left):
                    mark_drops()
                    _keep_left_payloads(ir.records[ty.name].children, taken, left, ir.records)
                # A scope represented by if(true) keeps hidden bindings inaccessible
                # to source and lets existing return/break/continue cleanup work.
                lowered = Node("if",node.token,children=[Node("literal",node.token,True,attrs={"resolved":BOOL})],attrs={"body":[binding,*branches],"else":[],"match_scope":True})
                if "task_wait" in node.attrs: lowered.attrs["task_wait"] = node.attrs["task_wait"]
                result.append(lowered)
            else:
                for key in ("body","else"):
                    if key in node.attrs: node.attrs[key] = block(node.attrs[key])
                result.append(node)
        return result

    for fn in ir.functions.values():
        counter, returns_ref = 0, mentions_ref(fn.attrs["return"])
        fn.children = block(fn.children)
