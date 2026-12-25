"""One match arm for several variants that carry fields: E.A { x }, E.B { x, y: _ } { ... }.

Every pattern of such an arm binds the same names with the same types, so the arm has one
body with one set of bindings. The first pattern declares them; the others are compared
with it here, and each keeps what it reads for the lowering (ir/enum_lowering.py).
"""
from crank_lang.frontend.frontend import VOID


def bound_names(named):
    """name -> (type, node) that the checked pattern of one variant binds."""
    if "bindings" in named.attrs:
        return {b.value: (b.attrs["type"], b) for b in named.attrs["bindings"] if b.value != "_"}
    name = named.attrs.get("payload_name")
    return {} if name in {None, "_"} else {name: (named.attrs["type"], named)}


def check_pattern(checker, named, payload, variant, ty, body):
    """Type the pattern of one variant, as an arm of its own would."""
    pattern, name = named.attrs.get("pattern"), named.attrs.get("payload_name")
    named.attrs["type"] = payload
    if pattern is not None:
        if "named_fields" not in variant.attrs: checker.no_named_fields(named, ty)
        named.attrs["bindings"] = checker.pattern_bindings(named, checker.nominal_declaration(payload, named), pattern, {})
        return
    if payload != VOID and name is None and "named_fields" in variant.attrs: checker.unread_pattern(named, payload, body)
    if (payload == VOID) != (name is None):
        checker.fail("E190", "Payload variants require a binding (or _); unit variants have no binding", named)
    if name in checker.integer_params or name in checker.generics:
        checker.fail("E180", "Cannot shadow a compile-time parameter", named)


def check_names(checker, arm, named):
    """E190 where the pattern of named binds other names, or other types, than the first of the arm."""
    held, found = bound_names(arm), bound_names(named)
    missing, extra = [name for name in held if name not in found], [name for name in found if name not in held]
    rule = "Every pattern of an arm binds the same names with the same types"
    for name in extra:
        ty, node = found[name]
        hint = f"{rule}; {'field: _ drops a field' if 'field' in node.attrs else '(_) drops a payload'}."
        if "field" in node.attrs and len(missing) == 1 and held[missing[0]][0] == ty:
            hint = f"{rule}; write {node.attrs['field']}: {missing[0]}."
        checker.fail("E190", f"{named.value} binds {name}, but {arm.value} does not", node, hint)
    for name in missing:
        ignored = [b for b in named.attrs.get("bindings", ()) if b.value == "_"]
        alike = [b for b in ignored if b.attrs["type"] == held[name][0]] or ignored
        place = alike[0] if len(alike) == 1 else named
        dropped = f"; it drops {place.attrs['field']}" if place is not named else ""
        checker.fail("E190", f"{arm.value} binds {name}, but {named.value} does not{dropped}", place,
                     f"{rule}." if place is named else
                     f"{rule}; write {name if place.attrs['field'] == name else place.attrs['field'] + ': ' + name}.")
    for name, (ty, node) in found.items():
        if ty != held[name][0]:
            checker.fail("E190", f"{name} has type {checker.type_display(ty)} in {named.value}, but "
                         f"{checker.type_display(held[name][0])} in {arm.value}", node, f"{rule}. Write a separate arm for {named.value}.")
