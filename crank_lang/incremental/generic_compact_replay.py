"""Artifact-only replay of checked scalar callers with explicit generic calls.

The immutable payload describes lowered runtime operands. A fresh source check
supplies the current substitutions; matching never grants source-check authority.
"""
from dataclasses import dataclass

from crank_lang.frontend.frontend import INT, Node, Ty
from crank_lang.incremental.liveness_sidecar import _ScalarBody, _project, _direct_call_head
from crank_lang.incremental.semantic_identity import canonical_substitution


@dataclass(frozen=True, slots=True)
class _GenericBody:
    shape: _ScalarBody


def _recipe_targets(recipes):
    return {recipe[5]: (recipe[0], recipe[3]) for recipe in recipes}


def _capture_generic_body(function, recipes):
    targets = _recipe_targets(recipes)
    projection = _project(function, _ordinary_target=targets.get)
    if projection is None or set(dict(projection.shape.ordinary_targets)) != targets.keys():
        return None
    return _GenericBody(projection.shape)


def _checked_generic_call(node, lowerer):
    if (_direct_call_head(node) is None
            or tuple(node.attrs) != ('callee', 'resolved')
            or node.attrs['callee'] != node.children[0].value
            or node.attrs['resolved'] != INT):
        return None
    name = node.children[0].value
    target = lowerer.checker.functions.get(name)
    signature = lowerer.function_signatures.get(name)
    if (target is None or signature is None or signature.foreign
            or target.attrs.get('using') is not None
            or len(node.children) - 1 != len(signature.params)):
        return None
    mapping, args = {}, []
    for param, declaration, argument in zip(
            signature.params, target.attrs['params'], node.children[1:]):
        if declaration.attrs.get('mutable') or declaration.attrs.get('readonly'):
            return None
        if not param.comptime:
            if argument.attrs.get('resolved') != INT:
                return None
            args.append(argument)
        elif (param.type == Ty('Type') and argument.kind == 'name'
                and not argument.children and set(argument.attrs) == {'comptime_type'}):
            mapping[param.value] = argument.attrs['comptime_type']
        elif (param.type == Ty('usize') and argument.kind == 'literal'
                and type(argument.value) is int and not argument.children
                and not argument.attrs):
            mapping[param.value] = argument.value
        else:
            return None
    if not mapping:
        return None
    return target, mapping, args


def _match_generic_body(function, body, recipes, lowerer):
    """Validate every call and registration encounter before changing any node."""
    targets = _recipe_targets(recipes)
    by_identity = {(recipe[0], recipe[3]): (index, recipe)
                   for index, recipe in enumerate(recipes)}
    encountered, calls = [], []

    def call_parts(node):
        parts = _checked_generic_call(node, lowerer)
        if parts is None:
            return None
        target, mapping, args = parts
        canonical = tuple((name, canonical_substitution(value, lowerer.data))
                          for name, value in mapping.items())
        identity = (target.attrs.get('source_declaration_id'), canonical)
        match = by_identity.get(identity)
        if match is None:
            return None
        index, recipe = match
        site, old_name = recipe[4:]
        if index not in encountered:
            # Lowerer registers the outer call before walking its operands.
            if index != len(encountered) or node.token != site:
                return None
            encountered.append(index)
        calls.append((node, old_name, args))
        return old_name, args

    projection = _project(function, _ordinary_target=targets.get, _call_parts=call_parts)
    if (projection is None or projection.shape != body.shape
            or len(encountered) != len(recipes)):
        return None
    return calls


def _lower_generic_calls(calls, remaps):
    # The source checker already supplied all runtime scalar annotations. Only
    # the ordinary lowering head/token relation and comptime erasure remain.
    for node, old_name, args in calls:
        name = remaps[old_name]
        node.children = [Node('name', node.token, name), *args]
        node.attrs['callee'] = name


def _lowered_recipe_calls(function):
    """Collect the lowered call sequence in Lowerer's registration order."""
    calls = []

    def visit(node):
        if node.kind == 'call':
            calls.append((node.attrs.get('callee'), node.token))
            children = node.children[1:]
        else:
            children = node.children
        for child in children:
            visit(child)
        for field in ('body', 'else', 'params', 'arms'):
            for child in node.attrs.get(field, ()):
                visit(child)
        for child in node.attrs.get('fields', {}).values():
            visit(child)

    visit(function)
    return tuple(calls)


def _current_recipe_calls(function, recipes, lowerer):
    """Validate fresh resolution and retain every callsite before image thaw."""
    from crank_lang.semantics import affine
    calls, encountered = [], set()
    names = {(recipe[0], recipe[3]): recipe[5] for recipe in recipes}

    def visit(node):
        if node.kind == 'call':
            name, args = lowerer.checker.call_parts(node)
            target = lowerer.checker.functions.get(name)
            signature = lowerer.function_signatures.get(name)
            if target is None or signature is None or signature.foreign:
                return False
            mapping, runtime = {}, []
            for param, argument in zip(signature.params, args):
                if not param.comptime:
                    runtime.append(argument)
                elif param.type == Ty('Type'):
                    mapping[param.value] = argument.attrs['comptime_type']
                else:
                    mapping[param.value] = affine.concrete(affine.expression(argument), argument.token)
            canonical = tuple((name, canonical_substitution(value, lowerer.data))
                              for name, value in mapping.items())
            identity = (target.attrs.get('source_declaration_id'), canonical)
            if identity not in names:
                return False
            calls.append((names[identity], node.token))
            if identity not in encountered:
                index = len(encountered)
                if (identity != (recipes[index][0], recipes[index][3])
                        or node.token != recipes[index][4]):
                    return False
                encountered.add(identity)
            return all(visit(child) for child in runtime)
        if not all(visit(child) for child in node.children):
            return False
        for field in ('body', 'else', 'params', 'arms'):
            if not all(visit(child) for child in node.attrs.get(field, ())):
                return False
        return all(visit(child) for child in node.attrs.get('fields', {}).values())

    try: matched = visit(function)
    finally: visit = None  # its own closure cell would keep the checker until a full collection
    if not matched or len(encountered) != len(recipes):
        return None
    return tuple(calls)
