"""Canonical source-backed trees shared by parser checks and corpus inventory."""
from array import array
from copy import deepcopy

from crank_lang.frontend.frontend import (ASSIGNMENTS, BUFFER_INTRINSICS, BYTE_BUILDER_INTRINSICS, NUMERIC_INTRINSICS,
                                           Fault, Node, Parser, PORTABLE_TRAPS, integer_literal, lex)
from crank_lang.integer_types import fixed_width


KIND_NAMES = {
    210: 'distinct', 211: 'distinct_base', 212: 'distinct_operation',
    230: 'keypolicy', 231: 'policy_type', 232: 'policy_member',
    130: 'impl', 151: 'impl', 160: 'const', 180: 'type_alias',
    120: 'trait', 121: 'fn', 122: 'fn', 123: 'supertrait', 124: 'associated_type',
    170: 'result_mode', 220: 'type', 221: 'type',
    250: 'task_scope', 251: 'spawn',
    240: 'unsafe', 241: 'generic_derived_equal', 255: 'derived_ordered',
    110: 'closure', 111: 'capture',
    100: 'where', 105: 'bound',
    78: 'test', 79: 'traps', 85: 'derived_equal',
    1: 'program', 2: 'fn', 3: 'param', 4: 'bind', 5: 'return',
    6: 'literal', 7: 'literal', 8: 'name', 9: 'call', 10: 'prefix',
    11: 'binary', 12: 'module', 13: 'import', 14: 'type', 15: 'field',
    80: 'enum', 81: 'variant_decl', 242: 'named_variant', 243: 'variant_constructor',
    95: 'data_parameter', 96: 'record',
    17: 'if', 18: 'while', 19: 'enum', 20: 'include', 21: 'variant_decl', 244: 'named_error',
    25: 'member', 26: 'index', 27: 'slice',
    28: 'result_error', 29: 'using', 30: 'result_type', 31: 'fn', 68: 'fn', 150: 'fn',
    35: 'assign', 36: 'expr', 37: 'literal', 38: 'name', 39: 'cast',
    42: 'for', 43: 'for', 44: 'break', 45: 'continue',
    52: 'with', 53: 'record', 54: 'initializer', 57: 'fail',
    161: 'catch_fallback', 61: 'catch_handler', 140: 'catch_handler', 62: 'destructure', 63: 'destructure_field', 64: 'array',
    73: 'context', 74: 'defer',
    247: 'named_arm', 248: 'shared_arm', 249: 'alternative',
    89: 'match', 90: 'variant_arm', 91: 'variant_wildcard',
    46: 'literal_match', 47: 'arm', 48: 'pattern',
}
TYPE_CODES = {
    fixed_width(8, signed=True): 12, fixed_width(16, signed=True): 13, fixed_width(16, signed=False): 14,
    'void': 11,
    fixed_width(32, signed=True): 1, fixed_width(64, signed=True): 2, fixed_width(8, signed=False): 3,
    fixed_width(32, signed=False): 4, fixed_width(64, signed=False): 5,
    'usize': 6, 'f32': 7, 'f64': 8, 'bool': 9, 'str': 10,
}


class ByteSpans:
    """Map frontend character positions to driver byte ranges, keeping scalar columns."""

    def __init__(self, source):
        self.offsets = None
        if not source.isascii():
            # The inventory bounds the UTF-8 input to 1 MiB. Build one compact
            # prefix table per input instead of re-encoding a prefix per token.
            offsets = array('I', [0])
            total = 0
            for char in source:
                total += 1 if char.isascii() else len(char.encode('utf-8'))
                offsets.append(total)
            self.offsets = offsets

    def __call__(self, token):
        if self.offsets is None:
            return [token.start, token.end, token.line, token.col]
        return [self.offsets[token.start], self.offsets[token.end], token.line, token.col]

    def key(self, token):
        if self.offsets is None:
            return (token.kind, token.text, token.start, token.end, token.line, token.col)
        return (token.kind, token.text, *self(token))


def _type_code(text):
    if text.startswith(('fn(', 'own fn(')):
        return 18
    if text.startswith('[]'):
        return 16
    if text.startswith('['):
        return 17
    return TYPE_CODES.get(text, 15)


def _type_text(tokens, start, end):
    """Normalize an inclusive type span to the frontend's Ty spelling."""
    if not 0 <= start <= end < len(tokens) or tokens[end].kind != 'id' and tokens[end].text != ')':
        raise AssertionError('Invalid type token range')
    if any(t.text in {'+', '-', '*', '('} for t in tokens[start:end + 1]) and any(
            t.text == '[' for t in tokens[start:end + 1]):
        # A Ty stores normalized coefficients, including merged or cancelled terms.
        # Apply the same normalization only to the worker's bounded type span.
        parser = Parser(' '.join(t.text for t in tokens[start:end + 1]
                                 if t.kind not in {'nl', 'space', 'comment'}))
        annotation = parser.typ()
        if parser.t.kind != 'eof':
            raise AssertionError('Unconsumed array annotation')
        return str(annotation)
    words = [str(integer_literal(t)) if t.kind == 'number' else t.text
             for t in tokens[start:end + 1] if t.kind not in {'nl', 'space', 'comment'}]
    # Ty omits an explicit void result even in a nested function type.
    parts = []
    for index, word in enumerate(words):
        if word == 'ref' and (not index or words[index - 1] in {'(', ',', '->', '!', 'ref', ']'}):
            parts.append('ref ')
            continue
        if word == 'own' and index + 1 < len(words) and words[index + 1] == 'fn':
            parts.append('own ')
            continue
        if word == 'void' and index and words[index - 1] == '->' and (
                index + 1 == len(words) or words[index + 1] in {',', ')'}):
            parts.pop()
            continue
        parts.append(', ' if word == ',' else ' -> ' if word == '->' else word)
    return ''.join(parts)


def _annotation(tokens, token_index, aux_index, *, field=False):
    significant = (i for i in range(token_index + 1, aux_index + 1)
                   if tokens[i].kind not in {'nl', 'space', 'comment'})
    colon = next(significant, None)
    if colon is None or tokens[colon].text != ':':
        raise AssertionError('Missing type annotation')
    first = next(significant, None)
    if first is not None and (tokens[first].text == 'mut' or (not field and tokens[first].text == 'ref')):
        first = next(significant, None)
    if first is None:
        raise AssertionError('Empty type annotation')
    return _type_text(tokens, first, aux_index)


class SourceParser(Parser):
    """Keep declarations for comparison before trait expansion rewrites methods."""

    def program(self, **kwargs):
        # Substitution can rewrite uses even before the alias or constant.
        self._substitutions = any(
            t.text == 'const' or t.text == 'type' and i + 2 < len(self.tokens) and self.tokens[i + 2].text == '='
            for i, t in enumerate(self.tokens)
        )
        self._fallbacks = {}
        self._source_items = []
        self._inside_item = False
        root = super().program(**kwargs)
        if self._substitutions or any(item.kind in {'trait', 'impl'} for item in self._source_items):
            root.attrs['source_items'] = self._source_items
        return root

    def stmt(self):
        # place_handlers drops the binding token entirely when the fallback
        # never reads it. Retain the source token until the block is complete.
        start = len(self.caught)
        statement = super().stmt()
        for node in self.caught[start:]:
            if 'handler' not in node.attrs and node.attrs.get('caught_name') is not None:
                self._fallbacks[node.token.start] = (node, node.attrs['caught_name'])
        return statement

    def block(self):
        items = super().block()
        if not self._fallbacks:
            return items
        from crank_lang.frontend.error_handlers import nodes_of
        restored = []
        hidden = set()
        for item in items:
            if item.kind == 'bind' and item.attrs.get('caught') and item.value in hidden:
                continue
            if item.attrs.get('catch_held') and item.token.start in self._fallbacks:
                node, binding = self._fallbacks.pop(item.token.start)
                if node.children[0].value != item.value or 'held_catch' not in node.attrs:
                    raise AssertionError('Invalid held fallback')
                alias = node.attrs['held_catch']
                hidden.add(alias)
                for use in nodes_of(node.children[1]):
                    if use.kind == 'name' and use.value == alias:
                        use.value = binding.text
                node.children[0] = item.children[0]
                node.attrs['source_binding'] = binding
                continue
            restored.append(item)
        return restored

    def decl(self):
        if self._inside_item:
            return super().decl()
        self._inside_item = True
        try:
            item = super().decl()
            # expand() mutates impl methods in place and synthesizes dispatchers.
            self._source_items.append(deepcopy(item) if self._substitutions or item.kind == 'impl' else item)
            if self.variant_records:
                self._source_items.extend(deepcopy(self.variant_records) if self._substitutions else self.variant_records)
            return item
        finally:
            self._inside_item = False


def _python_tree(source):
    parser = SourceParser(source)
    root = parser.program()
    if parser.diagnostics:
        return None, parser.diagnostics[0]

    return canonical_tree(root, spans=ByteSpans(source)), None


def _source_statements(items):
    """Undo the frontend's synthetic hold, error test and success extraction."""
    result = []
    remaining = iter(items)
    for held in remaining:
        if not held.attrs.get('catch_held'):
            result.append(held)
            continue
        handler = next(remaining, None)
        statement = next(remaining, None)
        if (handler is None or statement is None or handler.kind != 'if'
                or handler.attrs.get('catch_handler') != held.value
                or handler.children[0].kind != 'enum_is' or handler.children[0].attrs['tag'] != 'error'
                or handler.children[0].children[0].value != held.value
                or statement.kind not in {'return', 'bind', 'expr', 'assign'}
                or len(statement.children) != (2 if statement.kind == 'assign' else 1)):
            raise AssertionError('Unsupported catch placement')
        success = statement.children[-1]
        if (success.kind != 'enum_take' or success.attrs['tag'] != 'value'
                or success.children[0].value != held.value):
            raise AssertionError('Missing catch success extraction')
        body = handler.attrs['body']
        binding = None
        if body and body[0].attrs.get('caught'):
            local, *body = body
            error = local.children[0]
            if (local.kind != 'bind' or error.kind != 'enum_take' or error.attrs['tag'] != 'error'
                    or error.children[0].value != held.value or local.value != local.attrs['caught']):
                raise AssertionError('Invalid catch binding')
            binding = (local.value, local.token)
        caught = Node('catch_handler', held.token, binding, held.children, {'body': body})
        children = [*statement.children[:-1], caught]
        result.append(Node(statement.kind, statement.token, statement.value, children, statement.attrs))
    return result


def _literal_match(node, convert, token_key):
    """Project Python's synthetic binding and if chain onto source arms."""
    def pattern(test):
        if test.value == 'and':
            bounds = [side.children[1] for side in test.children]
        else:
            bounds = [test.children[1]]
        spellings = []
        for bound in bounds:
            spellings.append(token_key(bound.token))
            if bound.kind == 'prefix':
                spellings.append(token_key(bound.children[0].token))
        return ('pattern', token_key(test.token), (len(bounds) - 1, tuple(spellings)), 0, ())

    binding, *chain = node.attrs['body']
    children = [convert(binding.children[0])]
    while len(chain) == 1 and chain[0].attrs.get('literal_arm'):
        arm = chain[0]
        condition = arm.children[0]
        patterns = []
        while condition.value == 'or':
            patterns.append(pattern(condition.children[1]))
            condition = condition.children[0]
        patterns.append(pattern(condition))
        patterns.reverse()
        body = [convert(item) for item in _source_statements(arm.attrs['body'])]
        children.append(('arm', token_key(arm.token), len(patterns), 0, (*patterns, *body)))
        chain = arm.attrs['else']
    if node.attrs['literal_match']['wildcard']:
        # The frontend records no wildcard column or token.
        children.append(('arm', None, 0, 0, tuple(convert(item) for item in _source_statements(chain))))
    return ('literal_match', token_key(node.token), None, 0, tuple(children))


def _bound_nodes(bounds):
    return [('bound', None, (name, tuple(traits)), 0, ()) for name, traits in bounds.items()]


def _group_bounds(children):
    # The frontend groups repeated names and retains the order of conditions
    # separately. Keep the order of traits and of each name's first occurrence.
    bounds, rest = {}, []
    for child in children:
        if child[0] == 'bound':
            name, traits = child[2]
            bounds.setdefault(name, []).extend(traits)
        else:
            rest.append(child)
    return _bound_nodes(bounds) + rest


def canonical_tree(root, *, spans=None):
    token_key = (spans if spans is not None else ByteSpans('')).key
    # Trait expansion substitutes a method for each source declaration.
    # Recover its position and target without reading generated names or code.
    derived = {}
    for trait, target, keyword, methods in root.attrs.get('pending_impls', ()):
        if trait == 'Equal' and len(methods) == 1 and methods[0].attrs.get('from_fields'):
            derived[id(methods[0])] = ('derived_equal', token_key(keyword), str(target), 0, ())
        elif len(methods) == 1 and methods[0].attrs.get('derived_trait') == 'Ordered':
            derived[id(methods[0])] = ('derived_ordered', token_key(keyword), (trait, str(target)), 0, ())

    # The frontend places synthesized records after their enum. Pair them
    # by declaration order so repeated names still preserve distinct spans.
    declarations = root.attrs.get('source_items', root.children)
    variants = (child for item in declarations if item.kind == 'enum'
                for child in item.children if 'named_fields' in child.attrs)
    records = (item for item in declarations if item.attrs.get('variant_record'))
    variant_fields = {id(v): record.children for v, record in zip(variants, records, strict=True)}

    def visibility_code(node):
        return 2 if node.attrs.get('export_core') else int(node.attrs.get('export', False))

    def data_children(node):
        parameters = [('data_parameter', token_key(p.token), (p.value, str(p.attrs['type'])), 0, ())
                      for p in node.attrs.get('type_params', ())]
        return parameters + _bound_nodes(node.attrs.get('bounds', {})) + [convert(child) for child in node.children]

    def convert(node):
        if id(node) in derived:
            return derived[id(node)]
        kind, value = node.kind, None
        token = token_key(node.token)
        type_code = 0
        children = []
        if kind == 'impl':
            if node.attrs.get('from_fields'):
                if node.value.rsplit('.', 1)[-1] == 'Ordered' and not node.attrs['generics']:
                    return ('derived_ordered', token, (node.value, str(node.attrs['self_type'])), 0, ())
                if node.value != 'Equal':
                    raise AssertionError('Unsupported implementation')
                if not node.attrs['generics']:
                    return ('derived_equal', token, str(node.attrs['self_type']), 0, ())
                kind = 'generic_derived_equal'
            value = (node.value, str(node.attrs['self_type']))
            children = [('data_parameter', token_key(p), (p.text, 'Type'), 0, ())
                        for p in node.attrs['generics']]
            children.extend(_bound_nodes(node.attrs['bounds']))
            children.extend(convert(child) for child in node.children)
        elif kind == 'test':
            params = node.attrs.get('params', ())
            value = (node.value, len(params))
            children = [convert(param) for param in params]
            if 'traps' in node.attrs:
                children.append(('traps', None, node.attrs['traps'], 0, ()))
            children.extend(convert(child) for child in _source_statements(node.children))
        elif kind == 'type' and node.attrs.get('distinct'):
            kind = 'distinct'
            base, = node.children
            value = (node.value, visibility_code(node), 'distinct_exports' in node.attrs)
            children = [('distinct_base', None, str(base.attrs['type']), 0, ())]
            children.extend(('distinct_operation', None, name, 0, ())
                            for name in node.attrs.get('distinct_exports', ()))
        elif kind in {'const', 'type_alias'}:
            value = (node.value, visibility_code(node), str(node.attrs['type']))
            children = [convert(child) for child in node.children]
        elif kind == 'trait':
            value = (node.value, visibility_code(node),
                     tuple(node.attrs['supers']), node.attrs['types'])
            children = [convert(method) for method in node.children]
        elif kind == 'capture':
            value = (node.value, node.attrs['mode'])
        elif kind in {'fn', 'closure'}:
            if kind == 'closure':
                value = len(node.attrs['params'])
                children = [convert(capture) for capture in node.attrs['captures']]
            else:
                visibility = int(node.attrs.get('export', False))
                if node.attrs.get('export_core'):
                    visibility = 4
                elif 'c_export' in node.attrs:
                    if not visibility or node.attrs['c_export'] != node.value:
                        raise AssertionError('Invalid C export')
                    visibility = 2
                if node.attrs.get('trait_default'):
                    visibility = 3
                value = (node.value, len(node.attrs['params']), visibility)
            children.extend(convert(param) for param in node.attrs['params'])
            # The frontend records these as attributes without source tokens.
            result = node.attrs['return']
            if node.attrs.get('mut_return'):
                children.append(('result_mode', None, 'mut', 0, ()))
            # The frontend records E!mut T as E!ref T plus a flag. Keep the
            # flag local to the outermost success position.
            mutable = node.attrs.get('mut_result', False)
            while result is not None and result.name in {'error', 'ref'}:
                if result.name == 'error':
                    children.append(('result_error', None, str(result.size), 0, ()))
                else:
                    children.append(('result_mode', None, 'mut' if mutable else 'ref', 0, ()))
                    mutable = False
                result = result.elem
            type_code = 0 if result is None else _type_code(str(result))
            if type_code in {15, 16, 17, 18}:
                children.append(('result_type', None, str(result), 0, ()))
            if node.attrs.get('using') is not None:
                children.append(('using', None, node.attrs['using'], 0, ()))
            if node.attrs.get('constraints') or node.attrs.get('bounds'):
                conditions = _bound_nodes(node.attrs.get('bounds', {}))
                conditions.extend(convert(item) for item in node.attrs['constraints'])
                children.append(('where', None, None, 0, tuple(conditions)))
            children.extend(convert(child) for child in _source_statements(node.children))
        elif kind == 'type' and 'key_policy_type' in node.attrs:
            kind = 'keypolicy'
            value = (node.value, visibility_code(node), str(node.attrs['key_policy_type']),
                     node.attrs['key_policy_hash'], node.attrs['key_policy_equal'])
        elif kind in {'type', 'context'}:
            if node.attrs.keys() - {'export', 'export_core', 'type_params', 'bounds', 'c_layout', 'c_opaque'}:
                raise AssertionError('Unsupported record attributes')
            value = (node.value, visibility_code(node))
            if node.attrs.get('c_layout'):
                value += ('c_opaque' if node.attrs.get('c_opaque') else 'c_layout',)
            children = data_children(node)
        elif kind == 'field':
            if node.attrs.keys() - {'type', 'private', 'mutable', 'align'}:
                raise AssertionError('Unsupported field attributes')
            value = (node.value, int(node.attrs['private']) + 2 * node.attrs['mutable'])
            if 'align' in node.attrs:
                value += (node.attrs['align'],)
            annotation = str(node.attrs['type'])
            type_code = TYPE_CODES.get(annotation, annotation)
        elif kind == 'enum':
            if node.attrs.keys() - {'error_enum', 'export', 'export_core', 'type_params', 'bounds'}:
                raise AssertionError('Unsupported enum declaration attributes')
            value = (node.value, visibility_code(node))
            children = data_children(node)
        elif kind == 'include':
            value = str(node.attrs['type'])
        elif kind == 'variant_decl':
            if 'named_fields' in node.attrs:
                if 'message' in node.attrs:
                    kind, value = 'named_error', (node.value, node.attrs['message'])
                else:
                    kind, value = 'named_variant', node.value
                children = [convert(field) for field in variant_fields[id(node)]]
            elif node.attrs.keys() == {'type'}:
                value = (node.value, str(node.attrs['type']))
            else:
                if str(node.attrs['type']) != 'void' or 'message' not in node.attrs:
                    raise AssertionError('Unsupported variant payload')
                value = (node.value, node.attrs['message'])
        elif kind == 'param':
            if node.attrs.get('dyn_trait'):
                raise AssertionError('Unsupported parameter mode')
            mode = 2 if node.attrs['mutable'] else int(node.attrs.get('readonly', False))
            value = (node.value, mode + 4 * node.attrs['comptime'])
            annotation = str(node.attrs['type'])
            type_code = 0 if node.attrs['type'] is None else TYPE_CODES.get(annotation, annotation)
        elif kind == 'bind':
            value = (node.value, int(node.attrs['mutable']))
            if node.attrs.get('type') is not None:
                annotation = str(node.attrs['type'])
                type_code = TYPE_CODES.get(annotation, annotation)
            children = [convert(child) for child in node.children]
        elif kind == 'destructure':
            value = str(node.attrs['type'])
            children = [convert(node.children[0])]
            for field, local in node.attrs['pattern'].items():
                children.append(('destructure_field', token_key(local.token), (field, local.value), 0, ()))
        elif kind == 'match':
            value = int(node.attrs.get('borrowed', False))
            children = [convert(node.children[0])]
            for arm in node.attrs['arms']:
                if arm.attrs.keys() - {'enum', 'payload_name', 'enum_type', 'pattern', 'alternatives'}:
                    raise AssertionError('Unsupported variant pattern')
                owner = str(arm.attrs.get('enum_type', arm.attrs['enum']))
                pattern = (owner, arm.value, arm.attrs['payload_name'])
                body = tuple(convert(child) for child in _source_statements(arm.children))
                if 'alternatives' in arm.attrs:
                    alternatives = arm.attrs['alternatives']
                    if ('pattern' in arm.attrs or arm.attrs['payload_name'] is not None
                            or any(item.attrs != {'payload_name': None} for item in alternatives)):
                        raise AssertionError('Unsupported shared payload pattern')
                    extra = tuple(('alternative', token_key(item.token), (owner, item.value, None), 0, ())
                                  for item in alternatives)
                    children.append(('shared_arm', token_key(arm.token), (owner, arm.value, len(extra)),
                                     0, extra + body))
                elif 'pattern' in arm.attrs:
                    fields = tuple(('destructure_field', token_key(local.token), (field, local.value), 0, ())
                                   for field, local in arm.attrs['pattern'].items())
                    children.append(('named_arm', token_key(arm.token), (owner, arm.value, len(fields)),
                                     0, fields + body))
                else:
                    children.append(('variant_arm', token_key(arm.token), pattern, 0, body))
            if node.attrs.get('wildcard'):
                body = tuple(convert(child) for child in _source_statements(node.attrs['else']))
                children.append(('variant_wildcard', None, node.attrs['wildcard_arm'][1], 0, body))
        elif kind == 'if' and node.attrs.get('match_scope'):
            return _literal_match(node, convert, token_key)
        elif kind in {'if', 'while'}:
            body = _source_statements(node.attrs['body'])
            value = len(body)
            children = [convert(node.children[0])]
            children.extend(convert(child) for child in body)
            children.extend(convert(child) for child in _source_statements(node.attrs.get('else', ())))
        elif kind == 'unsafe':
            children = [convert(child) for child in _source_statements(node.attrs['body'])]
        elif kind == 'spawn':
            value = node.value
            children = [convert(node.children[0])]
        elif kind in {'with', 'catch_handler', 'task_scope'}:
            value = node.value
            if kind == 'catch_handler' and value is not None:
                value = (value[0], token_key(value[1]))
            children = [convert(node.children[0])]
            children.extend(convert(child) for child in _source_statements(node.attrs['body']))
        elif kind == 'for':
            if 'label' in node.attrs:
                raise AssertionError('Unsupported labelled loop')
            value = (node.value, len(node.children), int(node.attrs['mutable']), int(node.attrs.get('inclusive', False)))
            children = [convert(child) for child in node.children]
            children.extend(convert(child) for child in _source_statements(node.attrs['body']))
        elif kind in {'break', 'continue'}:
            value = node.value
        elif kind == 'assign':
            value = node.value
            children = [convert(child) for child in node.children]
        elif kind in {'return', 'expr', 'defer'}:
            children = [convert(child) for child in node.children]
        elif kind == 'literal':
            value = node.token.text
            if node.token.kind == 'string':
                type_code = TYPE_CODES['str']
            elif node.token.kind == 'id' and value in {'true', 'false'}:
                type_code = TYPE_CODES['bool']
        elif kind in {'name', 'module', 'import'}:
            value = node.value
        elif kind == 'record':
            if node.attrs.keys() - {'fields', 'instance_type'}:
                raise AssertionError('Unsupported record literal form')
            value = (node.value, str(node.attrs['instance_type'])) if 'instance_type' in node.attrs else node.value
            children = [('initializer', None, field, 0, (convert(item),))
                        for field, item in node.attrs['fields'].items()]
        elif kind == 'array':
            if node.attrs.keys() - {'type', 'repeat', 'filled'}:
                raise AssertionError('Unsupported array initializer')
            type_code = 17
            value = str(node.attrs['type'])
            if 'repeat' in node.attrs:
                # The frontend may copy, defer, fill, or erase this operand.
                # Compare one source operand independently of the array size.
                children = [] if value.startswith('[0]') else [convert(node.children[0])]
                value = (value, 'repeat')
            else:
                children = [convert(child) for child in node.children]
        elif kind == 'cast':
            annotation = str(node.attrs['type'])
            type_code = TYPE_CODES.get(annotation, annotation)
            children = [convert(child) for child in node.children]
        elif kind == 'binary' and 'source_binding' in node.attrs:
            binding = node.attrs['source_binding']
            kind = 'catch_fallback'
            value = (binding.text, token_key(binding))
            children = [convert(child) for child in node.children]
        elif kind in {'prefix', 'binary', 'member'}:
            value = node.value
            children = [convert(child) for child in node.children]
        elif kind == 'call' and len(node.children) == 2 and node.children[1].attrs.get('variant_payload'):
            member, payload = node.children
            kind, value = 'variant_constructor', token_key(member.token)
            children = [convert(member.children[0])]
            children.extend(('initializer', None, field, 0, (convert(item),))
                            for field, item in payload.attrs['fields'].items())
        elif kind in {'call', 'index', 'slice'}:
            children = [convert(child) for child in node.children]
        elif kind == 'program':
            children = [convert(child) for child in declarations if not child.attrs.get('variant_record')]
        else:
            raise AssertionError('Unexpected Python parser node in supported slice: ' + kind)
        return (kind, token, value, type_code, tuple(children))

    return convert(root)


def _instance_type(tree):
    """Read the type arguments of an applied constructor from its call tree."""
    kind, _, value, _, children = tree
    if kind == 'name':
        return value
    if kind == 'member' and children[0][0] == 'name':
        return children[0][2] + '.' + value
    if kind == 'call' and len(children) > 1:
        return _instance_type(children[0]) + '(' + ', '.join(map(_instance_type, children[1:])) + ')'
    raise AssertionError('Invalid instance type operand')


def _flat_tree(source, stdout, *, tokens=None, spans=None):
    lines = stdout.decode('ascii').splitlines()
    header = lines[0].split()
    if header[0] == 'ERR':
        return None, tuple(header[1:])
    if header[0] != 'OK' or len(header) != 4:
        raise AssertionError('Unexpected parser worker output: ' + repr(stdout[:300]))
    root, node_count, edge_count = map(int, header[1:])
    nodes, edges = [], []
    for line in lines[1:]:
        parts = line.split()
        if parts[0] == 'N':
            if len(parts) != 8:
                raise AssertionError('Malformed N record: ' + line)
            _, kind, token_index, aux_index, value_code, type_code, first, count = parts
            nodes.append(tuple(map(int, (kind, token_index, aux_index, value_code,
                                         type_code, first, count))))
        elif parts[0] == 'E' and len(parts) == 2:
            edges.append(int(parts[1]))
        else:
            raise AssertionError('Malformed parser worker record: ' + line)
    if (len(nodes), len(edges)) != (node_count, edge_count):
        raise AssertionError('Parser worker node/edge counts disagree with header')
    if tokens is None:
        tokens, _ = lex(source)
    token_key = (spans if spans is not None else ByteSpans(source)).key
    if not 0 <= root < len(nodes):
        raise AssertionError('Parser worker root index is out of range')
    for kind, token_index, aux_index, value_code, type_code, first, count in nodes:
        if not (0 <= token_index < len(tokens) and 0 <= aux_index < len(tokens)):
            raise AssertionError('Parser worker token index is out of range')
        if not (0 <= first <= len(edges) and 0 <= count <= len(edges) - first):
            raise AssertionError('Parser worker child edge range is out of range')
    if any(not 0 <= child < len(nodes) for child in edges):
        raise AssertionError('Parser worker edge references an unknown node')

    seen = set()

    def convert(index, owner=None):
        if index in seen:
            raise AssertionError("Repeated parser node")
        seen.add(index)
        kind_code, token_index, aux_index, value_code, type_code, first, count = nodes[index]
        kind = KIND_NAMES[kind_code]
        token = token_key(tokens[token_index])
        value, children = None, []
        if kind == 'keypolicy':
            if (token[1] != 'keypolicy' or aux_index <= token_index or tokens[aux_index].kind != 'id'
                    or type_code or value_code not in (0, 1, 2) or count != 3):
                raise AssertionError('Invalid key policy declaration')
        elif kind == 'policy_type':
            if count or type_code or value_code:
                raise AssertionError('Invalid key policy type')
            value = _type_text(tokens, token_index, aux_index)
        elif kind == 'policy_member':
            path = [t for t in tokens[token_index + 1:aux_index + 1] if t.kind not in {'nl', 'space', 'comment'}]
            if (token[1] not in {'hash', 'equal'} or count or type_code or value_code
                    or len(path) not in (2, 4) or path[0].text != ':' or path[1].kind != 'id'
                    or len(path) == 4 and (path[2].text != '.' or path[3].kind != 'id')):
                raise AssertionError('Invalid key policy member')
            value = (token[1], ''.join(t.text for t in path[1:]))
        elif kind in {'impl', 'generic_derived_equal', 'derived_ordered'}:
            if token[1] != 'impl' or not token_index < value_code <= aux_index or type_code:
                raise AssertionError('Invalid implementation metadata')
            trivia = {'space', 'nl', 'comment'}
            trait = [t for t in tokens[token_index + 1:value_code] if t.kind not in trivia]
            target = [t for t in tokens[value_code:aux_index + 1] if t.kind not in trivia]
            if not trait or trait.pop().text != 'for':
                raise AssertionError('Missing implementation target')
            if kind_code in (151, 241):
                if not trait or trait[0].text != '(' or not count or nodes[edges[first]][0] != 95:
                    raise AssertionError('Missing generic implementation parameters')
                close = next((i for i, t in enumerate(trait) if t.text == ')'), None)
                if close is None or not target or target[-1].text != ')':
                    raise AssertionError('Invalid generic implementation span')
                trait = trait[close + 1:]
            for path in ((trait,) if kind_code in (151, 241) else (trait, target)):
                if (len(path) not in (1, 3) or any(t.kind != 'id' for t in path[::2])
                        or len(path) == 3 and path[1].text != '.'):
                    raise AssertionError('Invalid implementation path')
            value = (''.join(t.text for t in trait), _type_text(tokens, value_code, aux_index))
            if kind_code == 255 and (trait[-1].text != 'Ordered' or value_code != aux_index or count):
                raise AssertionError('Invalid derived ordering declaration')
            if kind_code == 241 and (value[0] != 'Equal' or any(
                    nodes[child][0] not in {95, 105} for child in edges[first:first + count])):
                raise AssertionError('Invalid generic derived equality declaration')
        elif kind == 'derived_equal':
            if (token[1] != 'impl' or aux_index <= token_index or tokens[aux_index].kind != 'id'
                    or type_code or value_code or count):
                raise AssertionError('Invalid derived equality declaration')
            value = tokens[aux_index].text
        elif kind == 'trait':
            if (token[1] != 'trait' or value_code not in (0, 1, 2) or type_code
                    or tokens[aux_index].kind != 'id'
                    or any(nodes[edge][0] not in {121, 122, 123, 124} for edge in edges[first:first + count])):
                raise AssertionError('Invalid trait declaration')
        elif kind in {'supertrait', 'associated_type'}:
            if type_code or value_code or count or token[0] != 'id' or tokens[aux_index].kind != 'id':
                raise AssertionError('Invalid trait member')
            if kind == 'associated_type':
                if token[1] != 'type' or aux_index <= token_index:
                    raise AssertionError('Invalid associated type')
                value = tokens[aux_index].text
            else:
                value = _type_text(tokens, token_index, aux_index)
        elif kind == 'closure':
            if token[1] != 'fn' or aux_index != token_index or not 0 <= value_code <= min(256, count):
                raise AssertionError('Invalid closure literal')
            value = value_code
        elif kind == 'capture':
            mode = tokens[aux_index].text
            if (token[0] != 'id' or aux_index >= token_index or type_code or value_code or count
                    or mode not in {'ref', 'copy', 'mut', 'move'}):
                raise AssertionError('Invalid capture')
            value = (token[1], mode)
        elif kind == 'fn':
            if token[1] != ('extern' if kind_code == 68 else 'fn'):
                raise AssertionError('Invalid function keyword')
            value = (tokens[aux_index].text, value_code, {31: 1, 68: 2, 122: 3, 150: 4}.get(kind_code, 0))
        elif kind in {'type', 'context'}:
            keyword = 'extern' if kind_code in (220, 221) else kind
            if token[1] != keyword or value_code not in (0, 1, 2) or type_code or tokens[aux_index].kind != 'id':
                raise AssertionError('Invalid record declaration')
            value = (tokens[aux_index].text, value_code)
            if keyword == 'extern':
                prefix = [t.text for t in tokens[token_index + 1:aux_index]
                          if t.kind not in {'space', 'nl', 'comment'}]
                if prefix != ['"C"', 'type'] or kind_code == 221 and count:
                    raise AssertionError('Invalid C record declaration')
                value += ('c_opaque' if kind_code == 221 else 'c_layout',)
        elif kind == 'distinct':
            if (token[1] != 'distinct' or tokens[aux_index].kind != 'id' or aux_index <= token_index
                    or type_code or value_code not in (0, 1, 2, 5, 6) or not 1 <= count <= 4
                    or count > 1 and not value_code & 4 or nodes[edges[first]][0] != 211
                    or any(nodes[edge][0] != 212 for edge in edges[first + 1:first + count])):
                raise AssertionError('Invalid distinct declaration')
            value = (tokens[aux_index].text, value_code & 3, bool(value_code & 4))
        elif kind == 'distinct_base':
            if type_code or value_code or count:
                raise AssertionError('Invalid distinct base')
            token, value = None, _type_text(tokens, token_index, aux_index)
        elif kind == 'distinct_operation':
            if (token[1] not in {'wrap', 'unwrap', 'base'} or token_index != aux_index
                    or type_code or value_code or count):
                raise AssertionError('Invalid distinct operation')
            token, value = None, token[1]
        elif kind == 'type_alias':
            if token[1] != 'type' or value_code not in (0, 1, 2) or type_code or count:
                raise AssertionError('Invalid type alias metadata')
            span = (i for i in range(token_index + 1, aux_index + 1)
                    if tokens[i].kind not in {'nl', 'space', 'comment'})
            name, equals, target = next(span, None), next(span, None), next(span, None)
            if target is None or tokens[name].kind != 'id' or tokens[equals].text != '=':
                raise AssertionError('Invalid type alias range')
            value = (tokens[name].text, value_code, _type_text(tokens, target, aux_index))
        elif kind == 'const':
            if token[0] != 'id' or value_code not in (0, 1, 2) or type_code or count != 1:
                raise AssertionError('Invalid constant declaration')
            value = (token[1], value_code, _annotation(tokens, token_index, aux_index))
        elif kind in {'field', 'param'}:
            value = (tokens[token_index].text, value_code)
            if kind == 'field' and value_code >= 4:
                alignment, flags = divmod(value_code, 4)
                if alignment > 4096 or alignment & (alignment - 1):
                    raise AssertionError('Invalid field alignment')
                value = (tokens[token_index].text, flags, alignment)
            if type_code in {15, 16, 17, 18}:
                annotation = _annotation(tokens, token_index, aux_index, field=kind == 'field')
                if _type_code(annotation) != type_code:
                    raise AssertionError('Mismatched annotation code')
                type_code = annotation
            elif aux_index != token_index:
                raise AssertionError('Invalid scalar annotation token range')
        elif kind == 'enum':
            keyword = 'error' if kind_code == 19 else 'enum'
            if (token[1] != keyword or value_code not in (0, 1, 2) or type_code
                    or (kind_code == 19 and not count) or tokens[aux_index].kind != 'id'):
                raise AssertionError('Invalid enum declaration')
            value = (tokens[aux_index].text, value_code)
        elif kind == 'include':
            if token[1] != 'include' or aux_index <= token_index or tokens[aux_index].kind != 'id':
                raise AssertionError('Invalid include token range')
            value = ''.join(t.text for t in tokens[token_index + 1:aux_index + 1]
                            if t.kind not in {'space', 'nl', 'comment'})
        elif kind == 'named_variant':
            if (owner is None or token[0] != 'id' or aux_index != token_index or type_code or value_code
                    or not count or any(nodes[edge][0] != 15 for edge in edges[first:first + count])):
                raise AssertionError('Invalid named enum payload')
            value = token[1]
        elif kind_code == 81:
            if owner is None or token[0] != 'id' or aux_index < token_index or count or type_code or value_code:
                raise AssertionError('Invalid enum variant')
            payload = 'void'
            if aux_index != token_index:
                span = (i for i in range(token_index + 1, aux_index + 1)
                        if tokens[i].kind not in {'nl', 'space', 'comment'})
                opening = next(span, None)
                start = next(span, None)
                if opening is None or start is None or tokens[opening].text != '(':
                    raise AssertionError('Missing positional payload')
                payload = _type_text(tokens, start, aux_index)
            value = (token[1], payload)
        elif kind in {'variant_decl', 'named_error'}:
            if (owner is None or token[0] != 'id' or aux_index < token_index or type_code or value_code
                    or bool(count) != (kind == 'named_error')
                    or any(nodes[edge][0] != 15 for edge in edges[first:first + count])):
                raise AssertionError('Invalid error variant')
            if aux_index == token_index:
                message = f'{owner}.{token[1]}'
            else:
                if tokens[aux_index].kind != 'string':
                    raise AssertionError('Expected a string token for the error message')
                message = Parser.string(tokens[aux_index]).value
            value = (token[1], message)
        elif kind == 'bound':
            if token[0] != 'id' or aux_index <= token_index or type_code or count or not 1 <= value_code <= 32:
                raise AssertionError('Invalid trait bound')
            span = [t.text for t in tokens[token_index + 1:aux_index + 1]
                    if t.kind not in {'nl', 'space', 'comment'}]
            if not span or span[0] != ':' or span.count('+') + 1 != value_code:
                raise AssertionError('Invalid trait list')
            value = (token[1], tuple(''.join(span[1:]).split('+')))
            token = None
        elif kind == 'where':
            if token[1] != 'where' or aux_index != token_index or type_code or value_code or not 1 <= count <= 32:
                raise AssertionError('Invalid where clause')
            token = None
        elif kind == 'result_mode':
            if token[1] not in {'ref', 'mut'} or aux_index != token_index or value_code or type_code or count:
                raise AssertionError('Invalid result mode')
            value = token[1]
            token = None
        elif kind in {'result_error', 'using', 'result_type'}:
            slice_result = kind == 'result_type' and token[1] == '['
            if value_code or type_code or count or (token[0] != 'id' and not slice_result):
                raise AssertionError('Invalid signature metadata')
            if kind == 'using':
                if token[1] != 'using' or aux_index <= token_index or tokens[aux_index].kind != 'id':
                    raise AssertionError('Invalid context token range')
                value = tokens[aux_index].text
            else:
                value = _type_text(tokens, token_index, aux_index)
            token = None
        elif kind in {'module', 'import'}:
            trivia = {'space', 'nl', 'comment'}
            if (aux_index < token_index or tokens[aux_index].kind in trivia | {'eof'}
                    or tokens[aux_index].line != tokens[token_index].line):
                raise AssertionError(f'Invalid {kind} token range')
            value = ''.join(t.text for t in tokens[token_index + 1:aux_index + 1]
                            if t.kind not in trivia)
        elif kind == 'test':
            if (token[1] != 'test' or aux_index <= token_index or tokens[aux_index].kind != 'string'
                    or type_code or not 0 <= value_code <= min(256, count)
                    or any(nodes[edge][0] != 3 for edge in edges[first:first + value_code])):
                raise AssertionError('Invalid test declaration')
            value = (tokens[aux_index].text[1:-1], value_code)
        elif kind == 'traps':
            if (token[1] != 'traps' or aux_index <= token_index or type_code or value_code or count
                    or tokens[aux_index].text not in PORTABLE_TRAPS):
                raise AssertionError('Invalid trap expectation')
            token, value = None, PORTABLE_TRAPS[tokens[aux_index].text]
        elif kind == 'data_parameter':
            if token[0] != 'id' or count or type_code or value_code:
                raise AssertionError('Invalid generic data parameter')
            value = (token[1], _annotation(tokens, token_index, aux_index))
        elif kind == 'variant_constructor':
            if (token[0] != 'id' or not token[1][:1].isupper() or type_code or value_code
                    or aux_index >= token_index or tokens[aux_index].text != '.' or not count
                    or nodes[edges[first]][0] not in (8, 9, 25)
                    or any(nodes[edge][0] != 54 for edge in edges[first + 1:first + count])):
                raise AssertionError('Invalid named variant constructor')
            value, token = token, token_key(tokens[aux_index])
        elif kind_code == 96:
            if (token[0] != 'id' or aux_index != token_index or type_code or value_code
                    or not count or nodes[edges[first]][0] != 9
                    or any(nodes[edge][0] != 54 for edge in edges[first + 1:first + count])):
                raise AssertionError('Invalid applied constructor')
        elif kind == 'record':
            if (token[0] != 'id' or not token[1][:1].isupper() or type_code or value_code
                    or aux_index > token_index or tokens[aux_index].kind != 'id'
                    or any(nodes[edge][0] != 54 for edge in edges[first:first + count])):
                raise AssertionError('Invalid record constructor')
            value = token[1] if token_index == aux_index else tokens[aux_index].text + '.' + token[1]
        elif kind == 'initializer':
            if token[0] != 'id' or count != 1 or aux_index != token_index or type_code or value_code:
                raise AssertionError('Invalid record initializer')
            # The frontend retains the field spelling but only the value has a token.
            value, token = token[1], None
        elif kind == 'destructure':
            if value_code or type_code or count < 1:
                raise AssertionError('Invalid destructuring node')
            value = _type_text(tokens, token_index, aux_index)
        elif kind == 'destructure_field':
            if count or value_code or type_code or aux_index > token_index or token[0] != 'id' or tokens[aux_index].kind != 'id':
                raise AssertionError('Invalid destructuring field')
            value = (tokens[aux_index].text, token[1])
        elif kind in {'catch_handler', 'catch_fallback'}:
            if kind_code == 161 and count != 2:
                raise AssertionError('Expected source and fallback expressions')
            if token[1] != 'catch' or value_code or type_code or count < 1:
                raise AssertionError('Invalid catch handler')
            if kind_code in (140, 161):
                if aux_index <= token_index or tokens[aux_index].kind != 'id':
                    raise AssertionError('Invalid catch binding')
                value = (tokens[aux_index].text, token_key(tokens[aux_index]))
            elif aux_index != token_index:
                raise AssertionError('Unexpected catch binding')
        elif kind_code == 38:
            value = tokens[aux_index].text + '.' + token[1]
            if (value_code or type_code or count or aux_index >= token_index
                    or value not in NUMERIC_INTRINSICS | BUFFER_INTRINSICS | BYTE_BUILDER_INTRINSICS):
                raise AssertionError('Invalid intrinsic name')
        elif kind == 'call':
            if (token[1] != '(' or aux_index != token_index or type_code or value_code
                    or not 1 <= count <= 257):
                raise AssertionError('Invalid call node')
        elif kind == 'array':
            value = _type_text(tokens, token_index, aux_index)
            if value_code not in (0, 1) or (value_code and count != 1) or type_code != 17 or _type_code(value) != 17:
                raise AssertionError('Invalid array literal')
        elif kind == 'bind':
            if value_code not in (0, 1) or count != 1:
                raise AssertionError('Invalid binding')
            if type_code in {15, 16, 17, 18}:
                annotation = _annotation(tokens, token_index, aux_index, field=True)
                if _type_code(annotation) != type_code:
                    raise AssertionError('Invalid binding annotation')
                type_code = annotation
            elif aux_index != token_index:
                raise AssertionError('Invalid binding token range')
            value = (tokens[token_index].text, value_code)
        elif kind == 'name':
            value = tokens[token_index].text
        elif kind == 'unsafe':
            if token[1] != 'unsafe' or aux_index != token_index or type_code or value_code:
                raise AssertionError('Invalid unsafe block')
        elif kind == 'defer':
            if token[1] != 'defer' or aux_index != token_index or count != 1 or type_code or value_code:
                raise AssertionError('Invalid defer statement')
        elif kind in {'assign', 'expr'}:
            if type_code or value_code or aux_index != token_index:
                raise AssertionError('Invalid statement metadata')
            if kind == 'assign':
                value = tokens[token_index].text
                if count != 2 or value not in ASSIGNMENTS:
                    raise AssertionError('Invalid assignment')
            else:
                if count != 1:
                    raise AssertionError('Invalid expression statement')
                child_kind, child_token = nodes[edges[first]][:2]
                if child_kind not in {9, 61, 140, 161} and (child_kind, tokens[child_token].text) not in {(10, 'try'), (11, 'catch')}:
                    raise AssertionError('Expected a call, try or catch statement')
        elif kind in {'with', 'task_scope', 'spawn'}:
            if (token[1] != kind or aux_index <= token_index or tokens[aux_index].kind != 'id'
                    or type_code or count != value_code + 1 or kind == 'spawn' and value_code):
                raise AssertionError(f'Invalid {kind} header or body')
            value = tokens[aux_index].text
        elif kind == 'literal':
            value = tokens[token_index].text
            if kind_code == 37:
                if token[0] != 'string' or type_code != TYPE_CODES['str'] or aux_index != token_index or count:
                    raise AssertionError('Invalid string literal')
                try:
                    decoded = Parser.string(tokens[token_index]).value
                except Fault as fault:
                    raise AssertionError('Worker accepted invalid string literal') from fault
                if value_code != len(decoded.encode('utf-8')):
                    raise AssertionError('Incorrect decoded string byte length')
            if kind_code == 7:
                expected = 1 if value == 'true' else 0
                if value_code != expected:
                    raise AssertionError('Boolean literal value code disagrees with source spelling')
        elif kind == 'cast':
            if token[1] != 'as' or count != 1 or value_code or aux_index <= token_index:
                raise AssertionError('Invalid cast node')
            target = _type_text(tokens, token_index + 1, aux_index)
            if type_code != _type_code(target):
                raise AssertionError('Cast type code disagrees with source spelling')
            type_code = TYPE_CODES.get(target, target)
        elif kind in {'prefix', 'binary'}:
            value = tokens[token_index].text
            if kind == 'prefix' and (value not in {'-', '!', '~', 'try', 'mut', 'move', 'ref'}
                                     or aux_index != token_index or type_code or value_code or count != 1):
                raise AssertionError('Invalid prefix node')
        elif kind == 'match':
            if token[1] != 'match' or count < 1 or aux_index != token_index or value_code not in (0, 1) or type_code:
                raise AssertionError('Invalid variant match')
            value = value_code
        elif kind in {'variant_arm', 'named_arm', 'shared_arm', 'alternative'}:
            if token[0] != 'id' or aux_index >= token_index or type_code:
                raise AssertionError('Invalid variant arm')
            path = [i for i in range(aux_index, token_index) if tokens[i].kind not in {'nl', 'space', 'comment'}]
            if len(path) < 2 or tokens[path[-1]].text != '.' or tokens[path[0]].kind != 'id':
                raise AssertionError('Invalid enum path')
            if tokens[path[-2]].text != ')' and not (
                    len(path) == 2 or len(path) == 4 and tokens[path[1]].text == '.' and tokens[path[2]].kind == 'id'):
                raise AssertionError('Invalid enum qualifier')
            if kind == 'alternative':
                if count or value_code:
                    raise AssertionError('Invalid variant alternative')
                payload = None
            elif kind == 'shared_arm':
                if not 1 <= value_code <= count or any(
                        (nodes[edge][0] == 249) != (i < value_code)
                        for i, edge in enumerate(edges[first:first + count])):
                    raise AssertionError('Invalid shared arm')
                payload = value_code
            elif kind == 'named_arm':
                if not 0 <= value_code <= count or any(
                        (nodes[edge][0] == 63) != (i < value_code)
                        for i, edge in enumerate(edges[first:first + count])):
                    raise AssertionError('Invalid named field pattern')
                payload = value_code
            else:
                if value_code and not (token_index < value_code < len(tokens) and tokens[value_code].kind == 'id'):
                    raise AssertionError('Invalid variant binding')
                payload = tokens[value_code].text if value_code else None
            value = (_type_text(tokens, aux_index, path[-2]), token[1], payload)
        elif kind == 'variant_wildcard':
            if token[1] != '_' or aux_index != token_index or value_code or type_code:
                raise AssertionError('Invalid variant wildcard')
            token, value = None, tokens[token_index].line
        elif kind == 'literal_match':
            if token[1] != 'match' or count < 2 or aux_index != token_index or value_code or type_code:
                raise AssertionError('Invalid literal match')
        elif kind == 'arm':
            if aux_index != token_index or type_code or not 0 <= value_code <= count or (token[1] == '_') != (value_code == 0):
                raise AssertionError('Invalid match arm')
            if not value_code:
                token = None
            value = value_code
        elif kind == 'pattern':
            if aux_index < token_index or type_code or count or value_code not in (0, 1):
                raise AssertionError('Invalid pattern')
            value = (value_code, tuple(token_key(t) for t in tokens[token_index:aux_index + 1]
                                       if t.kind not in {'nl', 'space', 'comment'} and t.text not in {'..', '='}))
        elif kind in {'member', 'index', 'slice'}:
            if (aux_index != token_index or type_code != 0
                    or (kind == 'member' and (tokens[token_index].kind != 'id' or count != 1))
                    or (kind != 'member' and tokens[token_index].text != '[')
                    or (kind != 'slice' and value_code != 0)
                    or (kind == 'index' and count != 2)
                    or (kind == 'slice' and (value_code not in (0, 1) or count != 3 - value_code))):
                raise AssertionError('Invalid postfix node')
            if kind == 'member':
                value = tokens[token_index].text
        elif kind == 'for':
            name = tokens[aux_index]
            if name.kind != 'id' or type_code or value_code not in (0, 1):
                raise AssertionError('Invalid for loop')
            if kind_code == 42:
                if token[1] != 'for' or aux_index <= token_index or count < 1:
                    raise AssertionError('Invalid collection loop')
                value = (name.text, 1, value_code, 0)
            else:
                if aux_index != token_index or count < 2:
                    raise AssertionError('Invalid range loop')
                value = (name.text, 2, 0, value_code)
        elif kind in {'break', 'continue'}:
            if token[1] != kind or aux_index != token_index or type_code or value_code or count:
                raise AssertionError('Invalid loop transfer')
        elif kind in {'if', 'while'}:
            if (tokens[token_index].text != kind or aux_index != token_index or type_code != 0
                    or not 0 <= value_code < count or kind == 'while' and count != value_code + 1):
                raise AssertionError('Invalid control-flow child range or keyword')
            value = value_code
        for child in edges[first:first + count]:
            children.append(convert(child, value[0] if kind == 'enum' else None))
        if kind == 'keypolicy':
            if [c[0] for c in children] != ['policy_type', 'policy_member', 'policy_member']:
                raise AssertionError('Invalid key policy children')
            members = dict(c[2] for c in children[1:])
            if len(members) != 2:
                raise AssertionError('Duplicate key policy member')
            value = (tokens[aux_index].text, value_code, children[0][2], members['hash'], members['equal'])
            children = []
        if kind_code == 96:
            application = children.pop(0)
            if application[4][0][1] != token:
                raise AssertionError('Applied constructor token differs from callee')
            value = (_instance_type(application[4][0]), _instance_type(application))
        if kind == 'trait':
            # Parser.parse_trait retains associated names and supertraits as
            # attributes, preserving method order independently of both.
            supers = tuple(item[2] for item in children if item[0] == 'supertrait')
            associated = tuple(item[2] for item in children if item[0] == 'associated_type')
            value = (tokens[aux_index].text, value_code, supers, associated)
            children = [item for item in children if item[0] == 'fn']
        if kind == 'where':
            children = _group_bounds(children)
        if kind_code in (14, 80, 151, 241):
            before = 0
            while before < len(children) and children[before][0] == 'data_parameter':
                before += 1
            children[before:] = _group_bounds(children[before:])
        if kind == 'fail':
            if token[1] != 'fail' or aux_index != token_index or type_code or value_code or count != 1:
                raise AssertionError('Invalid fail statement')
            # Parser.leave lowers fail X into return fail(X) at the keyword.
            name = ('name', token, 'fail', 0, ())
            call = ('call', token, None, 0, (name, children[0]))
            return ('return', token, None, 0, (call,))
        if kind == 'array' and value_code:
            if value.startswith('[0]'):
                children.clear()
            value = (value, 'repeat')
        if kind == 'slice' and value_code:
            # Python synthesizes base.len at the opening bracket. Reuse the
            # canonical tuple, leaving the worker's edges a strict tree.
            children.append(('member', token, 'len', 0, (children[0],)))
        return (kind, token, value, type_code, tuple(children))

    tree = convert(root)
    if len(seen) != len(nodes) or len(edges) != len(nodes) - 1:
        raise AssertionError("Unreachable parser nodes or edges")
    return tree, None
