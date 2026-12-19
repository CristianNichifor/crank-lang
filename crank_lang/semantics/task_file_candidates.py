"""Private queries for file reads and a narrow, still sequential task pair.

A future scheduler must still honor surrounding waits, executor availability
and memory limits, check identity on the held descriptors before dispatch,
and hold both loans until both calls finish. It must wait for both before the
first implicit join can propagate an error, then join in source order. On a
failed guard it must run the original calls at their spawns. The queries do
not change IR, permissions, scheduling or reports.
"""

from crank_lang.frontend.frontend import TASK_EXECUTOR, Ty, core_module_path
from crank_lang.frontend.traits import source_name


def mut_name_binding(node):
    if node.kind == "prefix" and node.value == "mut" and len(node.children) == 1 and node.children[0].kind == "name":
        return node.children[0].attrs.get("binding")
    return None


def read_parameters(function, arity, ir):
    """The precise FileAccess/read-buffer signature, independently of call placement."""
    params = function.attrs.get("params", ())
    if arity not in (2, 3) or len(params) != arity or function.attrs.get("using"): return None
    file, into = params[:2]
    file_type = file.attrs.get("type")
    record = ir.records.get(file_type.name) if file_type is not None else None
    if (record is None or core_module_path(record.token) != "host"
            or source_name(record.value) != "FileAccess" or not file.attrs.get("mutable")
            or into.attrs.get("type") != Ty("slice", Ty("u8")) or not into.attrs.get("mutable")):
        return None
    if arity == 3:
        position = params[2]
        if position.attrs.get("type") != Ty("u64") or position.attrs.get("mutable") or position.attrs.get("readonly"):
            return None
    return params


def bundled_read(function, arity):
    """The operation of a resolved bundled fs declaration, if it is in the read allowlist."""
    if core_module_path(function.token) != "fs": return None
    name = source_name(function.value)
    return name if (name, arity) in {("read", 2), ("read_at", 3)} else None


def file_read_pair(scope, ir):
    """(executor binding, first spawn, second spawn), or None, from checked IR.

    This is deliberately the entire scope, with only two adjacent direct
    reads and their implicit joins. task_forms lowers an explicit parallel
    executor to a compiler helper. A fail_fast scope with two fallible calls
    needs a probe/checked wrapper; cancellation, deadlines, other work and
    explicit joins likewise change this shape. Reject all of those. The loan
    sets were computed by Origins, and must be complete and disjoint. They
    establish separation of Crank storage, not distinct underlying files.
    """
    if (scope.kind != "if" or not scope.attrs.get("match_scope") or scope.attrs.get("else")
            or scope.attrs.get("task_wait") or len(scope.children) != 1
            or scope.children[0].kind != "literal" or scope.children[0].value is not True):
        return None
    body = scope.attrs.get("body", ())
    if file_pair_body_exclusion(body, ir) is not None: return None
    return tuple(body[:3])


def file_pair_body_exclusion(body, ir):
    """First unmet requirement inside a scope. Placement and ABI are checked separately."""
    if not body or not _parallel_executor(body[0], ir):
        return "the scope requires an explicit task.parallel(host) executor"
    if len(body) != 5:
        return "the scope requires exactly two adjacent read spawns and only their implicit joins"
    _, first, second, first_join, second_join = body
    if (not _implicit_join(first_join, first.attrs.get("binding"))
            or not _implicit_join(second_join, second.attrs.get("binding"))):
        return "both reads require implicit joins in spawn order"
    first_read = _read_spawn(first, ir)
    second_read = _read_spawn(second, ir)
    if first_read is None or second_read is None:
        return "both spawns require direct bundled reads with simple arguments and complete loans"
    first_number, first_holds, first_position = first_read
    second_number, second_holds, second_position = second_read
    locals_ = {node.attrs["binding"] for node in body[:3]}
    if (len(locals_) != 3 or locals_ & (first_holds | second_holds | first_position | second_position)
            or second_number != first_number + 1 or first_holds & second_holds
            or first_position & second_holds or second_position & first_holds):
        return "the compiler could not prove independent read inputs and disjoint loans"
    return None


def native_file_read_pairs(body, ir):
    """Index complete guarded scopes without crossing an enclosing task scope.

    Each branch emits its own frames inside the selected arm, after evaluating
    the condition. By-value collection loops and checked ranges create fresh
    frames and finish both joins before advancing to the next item.
    """
    pairs = {}
    def visit(statements):
        for node in statements:
            if node.attrs.get("latched") or node.attrs.get("task_wait"):
                continue
            if node.kind == "for" and not node.attrs.get("mutable") and not node.attrs.get("borrow_alias"):
                visit(node.attrs.get("body", ()))
            if node.kind != "if": continue
            if node.attrs.get("range_scope"):
                visit(_range_iteration(node))
            elif node.attrs.get("match_scope"):
                pair = _native_file_read_pair(node, ir)
                if pair is not None: pairs[id(node)] = pair
            else:
                visit(node.attrs.get("body", ()))
                visit(node.attrs.get("else", ()))
    visit(body)
    return pairs


def _range_iteration(scope):
    """Only descend through lower_range's index, while and matching step.

    A defer can put the iteration in its own synthetic range scope. Do not
    traverse an arbitrary while, a continue latch or a task wait to reach it.
    """
    outer = scope.attrs.get("body", ())
    if not scope.attrs.get("match_scope") or scope.attrs.get("else") or len(outer) < 2: return ()
    if any(n.attrs.get("task_wait") for n in outer): return ()
    loop = outer[-1]
    if loop.kind != "while" or len(loop.children) != 1 or any(n.kind != "bind" for n in outer[:-1]): return ()
    indices = [n.attrs.get("binding") for n in outer[:-1] if n.attrs.get("loop_index")]
    body = loop.attrs.get("body", ())
    if len(indices) != 1 or indices[0] is None or not body: return ()
    condition = loop.children[0]
    if (condition.kind != "binary" or condition.value != "<" or len(condition.children) != 2
            or condition.children[0].attrs.get("binding") != indices[0]):
        return ()
    step = body[-1]
    if (step.kind != "assign" or step.value != "+=" or step.attrs.get("range_step")
            or step.attrs.get("task_wait") or len(step.children) != 2
            or step.children[1].kind != "literal" or step.children[1].value != 1
            or not step.children[0].attrs.get("loop_step")
            or step.children[0].attrs.get("binding") != indices[0]):
        return ()
    # A nested range has its own token. Leave its wrapper for visit().
    if (len(body) == 2 and body[0].kind == "if" and body[0].attrs.get("range_scope")
            and body[0].token == scope.token):
        inner = body[0].attrs
        if inner.get("latched") or inner.get("task_wait") or inner.get("else"): return ()
        return inner.get("body", ())
    return body[:-1]


def _native_file_read_pair(scope, ir):
    pair = file_read_pair(scope, ir)
    if pair is None: return None
    # Validate the private FileAccess ABI before loading its held native
    # descriptor. The query already verifies the record's bundled identity.
    for spawn in pair[1:]:
        target, _ = ir.call_parts(spawn.children[0])
        record = ir.records[ir.functions[target].attrs["params"][0].attrs["type"].name]
        if (not record.attrs.get("capability") or record.kind != "type"
                or [(field.value, field.attrs.get("type"), field.attrs.get("private")) for field in record.children]
                != [("handle", Ty("i32"), True), ("rights", Ty("u32"), True)]):
            return None
    return pair


def _parallel_executor(node, ir):
    if (node.kind != "bind" or node.attrs.get("binding") is None
            or node.attrs.get("resolved") != TASK_EXECUTOR or node.attrs.get("task_wait")
            or node.attrs.get("binding") not in ir.binding_info or len(node.children) != 1): return False
    call = node.children[0]
    if call.kind != "call" or "indirect" in call.attrs: return False
    target, args = ir.call_parts(call)
    helper = ir.functions.get(target)
    return (target == "__task_parallel" and helper is not None and helper.attrs.get("compiler_helper")
            and helper.attrs.get("return") == TASK_EXECUTOR and len(args) == 1
            and args[0].kind == "prefix" and args[0].value == "ref"
            and len(args[0].children) == 1 and args[0].children[0].kind == "name"
            and args[0].children[0].attrs.get("binding") in ir.binding_info)


def _read_spawn(node, ir):
    if (node.kind != "bind" or len(node.children) != 1 or node.attrs.get("task_wait")
            or "task_parallel" in node.attrs):
        return None
    call = node.children[0]
    if call.kind != "call" or "indirect" in call.attrs: return None
    spawn = call.attrs.get("task_spawn", ())
    if len(spawn) != 2 or spawn[0] != node.value or type(spawn[1]) is not int: return None
    target, args = ir.call_parts(call)
    function = ir.functions.get(target)
    if function is None or not bundled_read(function, len(args)) or read_parameters(function, len(args), ir) is None:
        return None
    result = function.attrs.get("return")
    if (result is None or result.name != "error" or result.elem != Ty("usize")
            or not isinstance(result.size, Ty) or node.attrs.get("resolved") != result
            or call.attrs.get("resolved") != result):
        return None
    error = ir.records.get(result.size.name)
    if error is None or core_module_path(error.token) != "fs" or source_name(error.value) != "Error":
        return None
    file, into = map(mut_name_binding, args[:2])
    held = set(call.attrs.get("task_holds") or ())
    # Origins also records the complete loan set on the handle so its backing
    # storage stays live through the join. Require that independent copy to
    # agree, including any backing roots beyond the two direct arguments.
    handle = ir.binding_info.get(node.attrs.get("binding"), {})
    if (file is None or into is None or file == into or not {file, into} <= held
            or not held <= ir.binding_info.keys() or handle.get("origins") != held):
        return None
    position = set()
    if len(args) == 3:
        argument = args[2]
        if argument.attrs.get("resolved") != Ty("u64"): return None
        if argument.kind == "name":
            binding = argument.attrs.get("binding")
            info = ir.binding_info.get(binding)
            if info is None or info.get("type") != Ty("u64"): return None
            # A borrowed offset reads through its alias. Without the backing
            # roots we cannot move that read ahead of the first file effect.
            roots = set(info.get("origins") or ())
            if argument.attrs.get("borrowed_projection") and not roots: return None
            if not roots <= ir.binding_info.keys(): return None
            position = {binding} | roots
        elif argument.kind != "literal" or type(argument.value) is not int: return None
    return spawn[1], held, position


def _implicit_join(node, binding):
    if (binding is None or node.kind != "expr" or not node.attrs.get("task_follow_up")
            or node.attrs.get("task_wait") or len(node.children) != 1): return False
    attempt = node.children[0]
    if attempt.kind != "prefix" or attempt.value != "try" or len(attempt.children) != 1: return False
    move = attempt.children[0]
    return (move.kind == "prefix" and move.value == "move" and len(move.children) == 1
            and move.children[0].kind == "name" and move.children[0].attrs.get("binding") == binding)
