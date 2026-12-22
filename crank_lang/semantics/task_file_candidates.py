"""Select complete scopes of independent reads for guarded native dispatch.

Checked loans prove separation of Crank storage. The runtime still has to
establish the identity of every held file before starting any read.
"""

from crank_lang.frontend.frontend import TASK_EXECUTOR, Ty, core_module_path
from crank_lang.frontend.traits import source_name


# Bound frame and identity storage on the caller's stack. Larger scopes stay
# intact on the caller, even if a prefix would pass the guard on its own.
MAX_FILE_READS = 8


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
    """The two-read subset of the checked query."""
    group = file_read_group(scope, ir)
    return group if group and len(group) == 3 else None


def _file_scope(scope):
    return (scope.kind == "if" and scope.attrs.get("match_scope") and not scope.attrs.get("else")
            and not scope.attrs.get("task_wait") and len(scope.children) == 1
            and scope.children[0].kind == "literal" and scope.children[0].value is True)


def file_read_group(scope, ir):
    """(executor binding, *read spawns), or None, from checked IR.

    Only the entire scope qualifies. Explicit joins, cancellation, deadlines
    and fail_fast probes all change the required sequence of statements.
    """
    if not _file_scope(scope): return None
    body = scope.attrs.get("body", ())
    if file_group_body_exclusion(body, ir) is not None: return None
    return tuple(body[:1 + len(body) // 2])


def file_group_body_exclusion(body, ir):
    """First unmet requirement inside a scope. Placement and ABI are checked separately."""
    if not body or not _parallel_executor(body[0], ir):
        return "the scope requires an explicit task.parallel(host) executor"
    count, remainder = divmod(len(body) - 1, 2)
    if remainder or not 2 <= count <= MAX_FILE_READS:
        return f"the scope requires 2 to {MAX_FILE_READS} adjacent read spawns and only their implicit joins"
    spawns, joins = body[1:1 + count], body[1 + count:]
    if any(not _implicit_join(join, spawn.attrs.get("binding")) for spawn, join in zip(spawns, joins)):
        return "all reads require implicit joins in spawn order"

    # Capturing an offset early must not read any other task's mutable
    # storage. Multiple reads can share the same immutable offset.
    locals_ = {node.attrs.get("binding") for node in body[:1 + count]}
    held, positions = set(), set()
    previous = None
    for spawn in spawns:
        read = _read_spawn(spawn, ir)
        if read is None:
            return "all spawns require direct bundled reads with simple arguments and complete loans"
        number, loans, position = read
        if (len(locals_) != count + 1 or locals_ & (loans | position)
                or (previous is not None and number != previous + 1)
                or loans & (held | positions) or position & held):
            return "the compiler could not prove independent read inputs and disjoint loans"
        previous = number
        held.update(loans)
        positions.update(position)
    return None


def native_file_read_groups(body, ir, *, deadline_group=None):
    """Index complete guarded scopes without crossing an enclosing task scope.

    Each branch emits its own frames inside the selected arm, after evaluating
    the condition. By-value collection loops and checked ranges create fresh
    frames and finish all joins before advancing to the next item. The optional
    private deadline query shares these placement checks, never the public report.
    """
    def select(scope):
        group = _native_file_read_group(scope, ir)
        if group is None and deadline_group is not None and _file_scope(scope):
            group = deadline_group(scope.attrs.get("body", ()), ir)
        return group
    return placed_file_groups(body, select)


def placed_file_groups(body, select):
    """Apply one complete-scope query only in branches or iterations with fresh frames."""
    return _placed_groups(body, select, io=False)


def placed_io_groups(body, select):
    """Index scopes at their original execution sites, including repeated ones.

    Each selected scope dispatches and joins before control leaves that arm
    or iteration. A lowered match also uses an if-true wrapper, so distinguish
    its hidden scrutinee from an enclosing task scope, even on refusal.
    """
    return _placed_groups(body, select, io=True)


def _placed_groups(body, select, *, io):
    groups = {}
    def visit(statements):
        for node in statements:
            if node.attrs.get("latched") or node.attrs.get("task_wait"):
                continue
            if node.kind == "for" and not node.attrs.get("mutable") and not node.attrs.get("borrow_alias"):
                visit(node.attrs.get("body", ()))
            if io and node.kind == "while":
                visit(node.attrs.get("body", ()))
            if node.kind != "if": continue
            if node.attrs.get("range_scope"):
                visit(_range_iteration(node))
            elif node.attrs.get("match_scope"):
                nested = node.attrs.get("body", ())
                if (io and _file_scope(node) and nested and not nested[0].attrs.get("task_wait")
                        and (node.attrs.get("literal_match") or nested[0].attrs.get("match_scrutinee"))):
                    visit(nested)
                    continue
                group = select(node)
                if group is not None: groups[id(node)] = group
            else:
                visit(node.attrs.get("body", ()))
                visit(node.attrs.get("else", ()))
    visit(body)
    return groups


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


def _native_file_read_group(scope, ir):
    group = file_read_group(scope, ir)
    if group is None: return None
    # Validate the private FileAccess ABI before loading its held native
    # descriptor. The query already verifies the record's bundled identity.
    for spawn in group[1:]:
        target, _ = ir.call_parts(spawn.children[0])
        if not native_file_parameter(ir.functions[target].attrs["params"][0], ir): return None
    return group


def native_file_parameter(parameter, ir):
    record = ir.records.get(parameter.attrs["type"].name)
    return (record is not None and record.attrs.get("capability") and record.kind == "type"
            and [(field.value, field.attrs.get("type"), field.attrs.get("private")) for field in record.children]
            == [("handle", Ty("i32"), True), ("rights", Ty("u32"), True)])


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
    position = read_position(args, ir)
    if position is None: return None
    return spawn[1], held, position


def read_position(args, ir):
    """Roots read when capturing a simple offset, or None for an unsafe capture."""
    if len(args) not in (2, 3): return None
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
    return position


def _implicit_join(node, binding):
    if (binding is None or node.kind != "expr" or not node.attrs.get("task_follow_up")
            or node.attrs.get("task_wait") or len(node.children) != 1): return False
    attempt = node.children[0]
    if attempt.kind != "prefix" or attempt.value != "try" or len(attempt.children) != 1: return False
    move = attempt.children[0]
    return (move.kind == "prefix" and move.value == "move" and len(move.children) == 1
            and move.children[0].kind == "name" and move.children[0].attrs.get("binding") == binding)
