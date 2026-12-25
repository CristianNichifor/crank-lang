"""Read-only replay of function-value signatures and erased receiver loans."""
from crank_lang.frontend.frontend import ENV_POINTER, NUMBERS, Node, Ty, VOID, dyn_slice_argument, expression_children, is_function_type
from crank_lang.frontend._borrowed_dispatch import _borrowed_result
from crank_lang.ir.ir_verify import addressable
from crank_lang.ir.pass_verify import failure, nodes, result_payload
from crank_lang.semantics.ownership import affine


def _signature(ir, stage, name, node, signature):
    if not isinstance(signature, Ty) or not is_function_type(signature) or not isinstance(signature.elem, Ty):
        failure(stage, name, node, "indirect callee has no concrete function type")
    if signature.elem == Ty(ENV_POINTER) and signature.args == (Ty(ENV_POINTER),):
        # The private supertrait table getter preserves the receiver. Its
        # only output is the address of a compiler-generated static table.
        if (node.kind == "function_ref" and isinstance(node.value, str) and node.value.startswith("dyn$") and "$static$" in node.value
                or node.kind == "call" and name.startswith("dyn$") and "$up$dyn$" in name
                and node.children and node.children[0].value == "$get"):
            return signature
    erased = signature.args[:1] == (Ty(ENV_POINTER),)
    result = result_payload(ir, stage, name, node, signature.elem) if erased else signature.elem
    for index, part in enumerate((*signature.args, result)):
        output = index == len(signature.args)
        if not isinstance(part, Ty):
            failure(stage, name, node, "indirect signature lacks a concrete type")
        if output and (part == VOID or (erased and _borrowed_result(part))):
            continue
        if affine(part, ir.records):
            failure(stage, name, node, "indirect call would copy an owner")
        if erased and not output and dyn_slice_argument(part) and not _borrowed_result(result):
            continue
        if _borrowed_result(part):
            failure(stage, name, node, "indirect signature would transfer a loan")
        if erased and index == 0:
            continue
        # Plain function values copy records. Generated dispatch slots may
        # also pass nested scalar-field records, never descriptors or tokens.
        pending, seen = [part], set()
        while pending:
            ty = pending.pop()
            if ty in seen:
                continue
            seen.add(ty)
            if (ty.name in NUMBERS or ty.name == "bool") and ty == Ty(ty.name):
                continue
            record = ir.records.get(ty.name)
            if (ty != Ty(ty.name) or not record or record.kind != "type" or not record.children
                    or any(record.attrs.get(k) for k in ("distinct", "variant_record", "c_layout",
                                                          "capability", "intrinsic", "base_atomic"))
                    or (ty != part and not erased) or any(f.attrs.get("private") for f in record.children)):
                failure(stage, name, node, "invalid indirect copy type")
            pending.extend(field.attrs["type"] for field in record.children)
    record_result = result.name in ir.records
    if (len(signature.args) + record_result > 1000
            and (record_result or any(part.name in ir.records for part in signature.args))):
        failure(stage, name, node, "indirect record signature exceeds 1000 ABI parameters")
    return signature


def reference(ir, stage, name, node):
    signature = _signature(ir, stage, name, node, node.attrs.get("resolved"))
    target = ir.functions.get(node.value)
    if target is None:
        failure(stage, name, node, f"unresolved function value {node.value}")
    if target.value != node.value:
        failure(stage, name, node, "function value names a different declaration")
    params = target.attrs["params"]
    if (target.attrs.get("using") or target.attrs.get("foreign") or
            any(p.attrs.get("mutable") or p.attrs.get("readonly") or p.attrs.get("comptime") for p in params)):
        failure(stage, name, node, "function value requires a by-value target")
    if tuple(p.attrs["type"] for p in params) != signature.args or target.attrs["return"] != signature.elem:
        failure(stage, name, node, "function value disagrees with target signature")


def declarations(fn):
    """Match call heads without binding IDs to declarations visible at the use."""
    result = {}
    scope = {p.value: p for p in fn.attrs["params"]}

    def bound(node):
        """The names a loop, an arm or a destructuring gives, each with the node that holds its type."""
        names = {field.value: field for field in node.attrs.get("bindings", ())}
        if node.kind == "arm" and node.attrs.get("payload_name"): names[node.attrs["payload_name"]] = node
        if node.kind == "for":
            sequence = node.children[0].attrs.get("resolved", VOID)
            if sequence.name == "ref": sequence = sequence.elem
            names[node.value] = Node("bind", node.token, node.value, attrs={"type": sequence.elem, "binding": node.attrs.get("binding")})
        return names

    def block(body, given={}):
        saved = {name: scope.get(name) for name in given}
        scope.update(given)
        for node in body:
            pending = [node]
            while pending:
                current = pending.pop()
                if current.kind == "call":
                    if not current.children:
                        continue
                    if current.attrs.get("indirect"):
                        result[id(current)] = scope.get(current.children[0].value)
                if current.kind == "arm":
                    block(current.children, bound(current))
                    continue
                pending.extend(expression_children(current))
                for key in ("arms", "else", "body"):
                    if current.attrs.get(key):
                        block(current.attrs[key], bound(current) if current.kind == "for" and key == "body" else {})
            if node.kind == "bind":
                saved.setdefault(node.value, scope.get(node.value))
                scope[node.value] = node
            elif node.kind == "destructure":
                for name, field in bound(node).items():
                    saved.setdefault(name, scope.get(name))
                    scope[name] = field
        scope.update(saved)

    block(fn.children)
    return result


def indirect(ir, stage, fn, node, declared):
    name = fn.value
    if node.attrs.get("indirect") is not True or not node.children or node.children[0].kind != "name":
        failure(stage, name, node, "invalid indirect call target")
    callee, *args = node.children
    signature = _signature(ir, stage, name, node, callee.attrs.get("resolved"))
    local = declared.get(id(node))
    if (local is None or signature != (local.attrs.get("type") or local.attrs.get("resolved"))
            or "binding" in callee.attrs and callee.attrs["binding"] != local.attrs.get("binding")):
        failure(stage, name, node, "indirect signature disagrees with local declaration")
    if node.attrs.get("callee") != f"fn value {callee.value}":
        failure(stage, name, node, "indirect call names a different callee")
    if len(args) != len(signature.args):
        failure(stage, name, node, "indirect call has the wrong arity")
    if node.attrs.get("resolved") != signature.elem:
        failure(stage, name, node, "indirect call disagrees with its result type")
    for arg, expected in zip(args, signature.args):
        if arg.kind == "prefix" and arg.value in {"ref", "mut"}:
            failure(stage, name, arg, "indirect call requires copied arguments")
        if arg.attrs.get("resolved") != expected:
            failure(stage, name, arg, "indirect argument disagrees with signature")
    if _borrowed_result(signature.elem):
        if fn.attrs.get("dyn_loan") == "caller":
            # dyn_dispatch_verify checks the paired slot and table. Also
            # require this exact indirect call to use the first view's env.
            params = fn.attrs["params"]
            if (not name.startswith(("dyn$", "mutdyn$")) or not params or not args
                    or params[0].attrs["type"].name + "$call" != name.rstrip("0123456789")
                    or len(fn.children) != 2 or fn.children[1].children[0] is not node
                    or args[0].kind != "member" or args[0].value != "env"
                    or len(args[0].children) != 1
                    or args[0].children[0].attrs.get("binding") != params[0].attrs.get("binding")):
                failure(stage, name, node, "indirect result lost its dynamic receiver")
            return
        # Only the generated borrowed-dispatch route returns a loan through
        # an erased call. Its first two parameters carry code and receiver.
        params = fn.attrs["params"]
        if (len(params) < 2 or not args or
                any(value.kind != "name" or value.attrs.get("binding") is None
                    or value.attrs["binding"] != param.attrs.get("binding")
                    for value, param in zip((callee, args[0]), params))):
            failure(stage, name, node, "indirect result lost its receiver origin")


def _receiver_roots(ir, place, bindings, states):
    """Follow each reachable descriptor expression at its point of evaluation."""
    pending = [(place, ())]
    roots, visited = set(), set()
    while pending:
        place, fields = pending.pop()
        key = id(place), fields
        if key in visited:
            continue
        visited.add(key)
        if place.kind in {"member", "index", "enum_borrow", "slice", "deref"}:
            if place.kind == "member" and (fields or place.attrs.get("resolved", VOID).name in {"ref", "slice"}):
                # Plain fields live in the enclosing record. Descriptor fields
                # instead forward the storage of the selected initializer.
                fields += (place.value,)
            pending.append((place.children[0], fields))
        elif place.kind == "record" and fields:
            init = place.attrs["fields"].get(fields[-1])
            if init is not None:
                pending.append((init, fields[:-1]))
        elif place.kind == "prefix" and place.value in {"ref", "mut", "move"}:
            pending.append((place.children[0], fields))
        elif place.kind == "call":
            for source, remaining in states.receiver_sources(place, tuple(reversed(fields))):
                pending.append((source, tuple(reversed(remaining))))
        elif place.kind == "name":
            root = place.attrs.get("binding")
            if root in states.iterators:
                container = states.iterators[root]
                if container is None:
                    roots.add(root)
                else:
                    pending.append((container, fields))
                continue
            decl = bindings.get(root)
            if decl is not None and not fields and decl.attrs["resolved"].name not in {"ref", "slice"}:
                if not decl.attrs.get("borrow_alias") and not decl.attrs.get("alias_mutable"):
                    roots.add(root)
                    continue
            if fields:
                for source, remaining in states.receiver_sources(place, tuple(reversed(fields))):
                    if remaining:
                        roots.add(source.attrs["binding"])
                    else:
                        pending.append((source, ()))
                continue
            sources = states.reaching(place)
            if sources:
                for source in sources:
                    if source is None:
                        roots.add(root)
                    else:
                        pending.append((source, fields))
            elif decl is None:
                info = ir.binding_info.get(root, {})
                if info.get("kind") == "parameter" and not info.get("mutable"):
                    roots.add(root)
                if info.get("kind") == "local" and not info.get("origins"):
                    roots.add(root)
            elif not decl.attrs.get("mutable"):
                pending.append((decl.children[0], fields))
    return roots


def receiver(ir, stage, name, call, args, binding, bindings, states):
    """Match the concrete receiver behind an erased code/environment pair."""
    if len(args) < 2 or args[0].kind != "function_ref" or not _borrowed_result(call.attrs.get("resolved", VOID)):
        return
    ref, env = args[:2]
    signature = ref.attrs.get("resolved")
    if not isinstance(signature, Ty) or signature.args[:1] != (Ty(ENV_POINTER),):
        return
    target = ir.functions.get(ref.value)
    if target is None or not target.attrs.get("indirect_target") or not target.attrs.get("params"):
        failure(stage, name, call, "borrowed dispatch lacks a receiver adapter")
    if (env.kind != "call" or env.attrs.get("callee") != "closure_env_read" or len(env.children) != 2 or
            env.children[1].kind != "prefix" or env.children[1].value != "ref" or
            len(env.children[1].children) != 1 or env.attrs.get("mut_place") or
            not addressable(env.children[1].children[0])):
        failure(stage, name, call, "borrowed dispatch needs a shared receiver place")
    loan = env.children[1]
    receiver_type = loan.children[0].attrs.get("resolved")
    if not isinstance(receiver_type, Ty) or loan.attrs.get("resolved") != Ty("ref", receiver_type) or loan.attrs.get("mut_place"):
        failure(stage, name, call, "borrowed dispatch changed the receiver loan")
    reads = [n for n in nodes(target.children) if n.kind == "call" and n.attrs.get("callee") == "closure_env_read"]
    if (len(reads) != 1 or reads[0].attrs.get("resolved") != Ty("ref", receiver_type)
            or reads[0].attrs.get("mut_place") or len(reads[0].children) != 2
            or reads[0].children[1].attrs.get("binding") != target.attrs["params"][0].attrs.get("binding")):
        failure(stage, name, call, "borrowed dispatch receiver does not match the adapter")

    result = signature.elem
    while result.name == "error":
        result = result.elem
    if binding is not None and result.name == "ref":
        roots = _receiver_roots(ir, loan.children[0], bindings, states)
        if roots.difference(ir.binding_info.get(binding, {}).get("origins", ())):
            failure(stage, name, call, "borrowed dispatch result omits the receiver origin")
