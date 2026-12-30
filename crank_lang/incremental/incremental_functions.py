"""Opt-in, producer-owned reuse of lowered scalar functions.

This slice skips lowering plus concrete body checking and ownership for eligible
cache hits. A separately certified closed scalar leaf also skips source body
checking. Whole-program analyses remain fresh. Immutable final snapshots are
shared only after the remaining analyses succeed. No disk cache or installation
of caller-supplied snapshots is supported.
"""
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from hashlib import sha256
from threading import Lock
import copy
import io
import pickle
import re

from crank_lang.support.compiler_profile import phase
from crank_lang.frontend import closures
from crank_lang.frontend.frontend import (INT, Node, Ty, NUMBERS, native_only_feature_token, may_spell_native_only, INT_BINARY_INTRINSICS,
                      INT_UNARY_INTRINSICS, INT_CHECKED_INTRINSICS)
from crank_lang.frontend.modules import ParseCache, _NotRestored
from crank_lang.ir.immutable_ir import (FunctionSnapshot, _CheckedGeneration, _ImageBuilder,
                          _freeze_functions_verified, _thaw_lowered_body)
from crank_lang.incremental.liveness_sidecar import _ScalarBody, _project, _raw_ordinary_call, _restore_i32_body
from crank_lang.incremental.generic_compact_replay import (_GenericBody, _capture_generic_body,
                                    _match_generic_body, _lower_generic_calls,
                                    _checked_generic_call, _current_recipe_calls,
                                    _lowered_recipe_calls)


_SCALARS = frozenset(NUMBERS | {'bool', 'void'})
_LEAF_KINDS = frozenset({'fn', 'param', 'parameter', 'bind', 'name', 'literal', 'call',
                         'binary', 'prefix', 'cast', 'return', 'if', 'while',
                         'assign', 'break', 'continue', 'expr'})
_SOURCE_KINDS = frozenset({'fn', 'param', 'bind', 'name', 'literal', 'binary',
                           'prefix', 'cast', 'return', 'if', 'while', 'assign',
                           'break', 'continue', 'expr', 'call'})
# Qualified base:int calls with scalar operands and a scalar result. They call no
# function, so a body using them stays closed; checked_* return E!T and stay out.
_SCALAR_INT_CALLS = (INT_BINARY_INTRINSICS | INT_UNARY_INTRINSICS) - INT_CHECKED_INTRINSICS


def _scalar(ty):
    return (type(ty) is Ty and ty.name in _SCALARS and ty.elem is None
            and ty.size is None and not ty.args)


def _closed_scalar_node(node):
    """Shared grammar for loader certification and in-decoder shape validation."""
    kind, attrs = node.kind, node.attrs
    if kind not in _SOURCE_KINDS:
        return False
    if attrs:  # few parsed expressions have any
        if attrs.get('fields') or attrs.get('borrow_alias') or attrs.get('alias_mutable'):
            return False
        for field in ('type', 'return', 'resolved'):
            ty = attrs.get(field)
            if ty is not None and not _scalar(ty):
                return False
    if kind == 'call':
        callee = node.children[0] if node.children else None
        return callee is not None and callee.kind == 'name' and callee.value in _SCALAR_INT_CALLS
    if kind == 'name':
        # No module rewrite, intrinsic context operand, or type value.
        return (node.value == node.token.text and node.value != 'context') or node.value in _SCALAR_INT_CALLS
    if kind == 'literal':
        return type(node.value) in (bool, int, float)
    if kind == 'prefix':
        return node.value in ('-', '!')
    if kind == 'binary':
        return node.value != 'catch'
    return True


def _replayable_substitution(value):
    from crank_lang.semantics.affine import Affine
    if type(value) is int:
        return True
    if type(value) is Affine:
        return not value.terms
    return _scalar(value)


def _declared(function, source_id):
    """Whether function is the declaration source_id names, not a copy made from it.

    Checking a call with a closure, or a for mut over a generic collection,
    emits a copy under a new name that keeps the identity and revisions of its
    template. Its types and calls come from the caller, so an edit of the
    caller's body changes the copy but no part of its key.
    """
    return (type(source_id) is tuple and len(source_id) == 4 and function.value in (
        source_id[3], f"m{function.attrs.get('module_id')}__{source_id[3]}"))


def _key(function, *, _source=False):
    if type(function) is not Node or function.kind != 'fn':
        return None
    attrs = function.attrs
    if _source:
        source_id = attrs.get('source_declaration_id')
        identity = (source_id, ()) if source_id is not None else None
    else:
        identity = attrs.get('function_instance_id')
    revisions = tuple(attrs.get(name) for name in (
        'source_signature_sha256', 'source_body_sha256', 'source_location_sha256'))
    if (type(identity) is not tuple or len(identity) != 2 or identity[1]
            or any(type(value) is not str or len(value) != 64 for value in revisions)
            or attrs.get('using') is not None or attrs.get('constraints')
            or attrs.get('foreign') or not _scalar(attrs.get('return'))
            or not _declared(function, identity[0])):
        return None
    for parameter in attrs.get('params', ()):
        if (parameter.attrs.get('comptime') or parameter.attrs.get('mutable')
                or parameter.attrs.get('readonly')
                or not _scalar(parameter.attrs.get('type'))):
            return None
    # Mangled spelling/privacy module identity still depend on loader order.
    # Their changes conservatively miss even when the structural ID is stable.
    return (identity, function.value, attrs.get('module_id'), *revisions)


def _recheck_key(function):
    """Key a concrete function whose post-lowering checks can be carried over.

    Generic specializations are excluded: their concrete check is their only
    type check and writes annotations that later passes read. Copies made for a
    caller are excluded too: the key does not name what the caller chose.
    """
    if type(function) is not Node or function.kind != 'fn':
        return None
    attrs = function.attrs
    identity = attrs.get('function_instance_id')
    revisions = tuple(attrs.get(name) for name in (
        'source_signature_sha256', 'source_body_sha256', 'source_location_sha256'))
    if (type(identity) is not tuple or len(identity) != 2 or identity[1]
            or any(type(value) is not str or len(value) != 64 for value in revisions)
            or attrs.get('foreign') or attrs.get('constraints') or 'test_name' in attrs
            or not _declared(function, identity[0])
            or any(parameter.attrs.get('comptime') for parameter in attrs.get('params', ()))):
        return None
    return (identity, function.value, attrs.get('module_id'), *revisions)


def _interface_revision(loader, program, held=None, kept=None):
    """Digest every module's source except the bodies of concrete functions.

    Two requests with equal revisions load the same modules in the same order
    with identical imports, types, enums, contexts, generic declarations and
    function signatures. Only bodies of non-generic functions may differ, and
    no declaration check reads another function's body. Trivia outside those
    functions is hashed too, which only causes conservative misses.

    held maps a module name to the (source, spans, digest) of an earlier
    request. A digest is a function of the exact source and spans, so a record
    is used only when both are equal; the module's identity and spans are
    checked either way. kept receives the records of this request.
    """
    concrete = set()
    for node in program.children:
        if (node.kind == 'fn' and not node.attrs.get('foreign')
                and not node.attrs.get('type_params')
                and not any(parameter.attrs.get('comptime')
                            for parameter in node.attrs.get('params', ()))):
            source_id = node.attrs.get('source_declaration_id')
            if source_id is not None:
                concrete.add(source_id)
    modules = []
    for path in loader.modules:
        name = str(path)
        source = loader.sources.get(name)
        identity = loader.module_identities.get(name)
        if type(source) is not str or identity is None or identity.module_path != name:
            return None
        spans = []
        cursor = 0
        for declaration in identity.declarations:
            source_id = declaration.declaration_id
            if (declaration.ambiguous or source_id.kind != 'fn' or (
                    source_id.module_path, source_id.namespace, source_id.kind,
                    source_id.name) not in concrete):
                continue
            if not cursor <= declaration.start <= declaration.end <= len(source):
                return None
            spans.append((declaration.start, declaration.end, declaration.signature_sha256))
            cursor = declaration.end
        spans = tuple(spans)
        record = held.get(name) if held else None
        if record is None or record[0] != source or record[1] != spans:
            digest = sha256()
            cursor = 0
            for start, end, signature in spans:
                digest.update(source[cursor:start].encode('utf-8'))
                digest.update(b'\0' + signature.encode('ascii') + b'\0')
                cursor = end
            digest.update(source[cursor:].encode('utf-8'))
            record = (source, spans, digest.hexdigest())
        if kept is not None:
            kept[name] = record
        modules.append((name, record[2]))
    return tuple(modules)


def _declaration_environments(loader, program, held=None, kept=None):
    """What the functions of each module can depend on, or None when that is not known."""
    from crank_lang.frontend.modules import in_bundled_folder
    from crank_lang.incremental.query_graph import DeclarationEnvironments
    revision = _interface_revision(loader, program, held, kept)
    if revision is None:
        return None
    modules = {str(path): path for path in loader.modules}
    imports = [(str(importer), str(target)) for importer, _, target, _ in loader.imports]
    entry = str(loader._entry)
    if entry not in modules or any(name not in modules for edge in imports for name in edge):
        return None
    return DeclarationEnvironments(
        revision, imports, loader.sources, entry,
        bundled={name for name, path in modules.items() if in_bundled_folder(path)})


class _Entries(dict):
    """Retained function entries plus the request facts published with them."""
    __slots__ = ('rechecked', 'work', 'call_checked', 'call_work', 'graph', 'interfaces',
                 'compact_rejected', 'compact_work')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # (DeclarationEnvironments, keys that passed concrete checking and ownership)
        self.rechecked = None
        # (body checks, body skips, ownership checks, ownership skips)
        self.work = None
        # (DeclarationEnvironments, keys whose retained image and recipes matched
        # the call sequence of their freshly checked source)
        self.call_checked = None
        # (call-sequence comparisons made, comparisons carried)
        self.call_work = None
        # The dependency queries of the request that published these entries.
        self.graph = None
        # module name -> (source, spans, digest), see _interface_revision
        self.interfaces = None
        # (DeclarationEnvironments, keys whose retained image and recipes had no
        # compact payload matching their freshly checked source)
        self.compact_rejected = None
        # (compact conversions attempted, rejections carried)
        self.compact_work = None

    def clear(self):
        super().clear()
        self.rechecked = self.work = self.call_checked = self.call_work = self.graph = None
        self.interfaces = self.compact_rejected = self.compact_work = None


def _capture_is_pure(function, call_names):
    """Check call coverage and leaf purity during one graph traversal."""
    pending = [function]
    seen = set()
    leaf_kinds = _LEAF_KINDS
    sequences = (list, tuple)
    while pending:
        value = pending.pop()
        kind = type(value)
        if kind is Node:
            identity = id(value)
            if identity in seen:
                continue
            seen.add(identity)
            attrs = value.attrs
            node_kind = value.kind
            if (node_kind not in leaf_kinds or attrs.get('borrow_alias')
                    or attrs.get('alias_mutable')):
                return False
            if (node_kind == 'call' and attrs.get('callee') not in call_names
                    and attrs.get('callee') not in _SCALAR_INT_CALLS):
                return False
            for field in ('resolved', 'type'):
                ty = attrs.get(field)
                if ty is not None and not _scalar(ty):
                    return False
            if attrs.get('fields'):
                return False
            # Child and executable-body collections must contain nodes. The
            # checked IR guarantees this; keep a corrupted value fail-closed.
            children = value.children
            for items in (children, attrs.get('body', ()), attrs.get('else', ()),
                          attrs.get('params', ())):
                if type(items) not in sequences:
                    return False
                for item in items:
                    if type(item) is not Node:
                        return False
            pending.extend(children)
            pending.extend(attrs.values())
        elif kind is dict:
            identity = id(value)
            if identity in seen:
                continue
            seen.add(identity)
            for key, item in value.items():
                pending.append(key)
                pending.append(item)
        elif kind is list or kind is tuple:
            identity = id(value)
            if identity in seen:
                continue
            seen.add(identity)
            pending.extend(value)
    return True


def _capture_lowered_body(function):
    # This is explicitly BEFORE concrete checking and lifetime analyses. It is
    # private cache data, never presented as a checked FunctionSnapshot result.
    return _ImageBuilder.capture(function)


@dataclass(frozen=True, slots=True, eq=False)
class _EmissionIdentity:
    # C fragments use object identity, independent of any snapshot payload.
    name: str


@dataclass(frozen=True, slots=True)
class _Entry:
    key: tuple
    body: bytes | _ScalarBody | _GenericBody
    final: FunctionSnapshot | _CheckedGeneration | None
    dependencies: object
    emission_identity: _EmissionIdentity | None
    recipes: tuple = ()


class _Transaction:
    def __init__(self, previous, disabled=False, *, _allow_parser_replay=False,
                 _rechecked=frozenset(), _call_checked=frozenset(),
                 _compact_rejected=frozenset()):
        self.previous = previous
        self.disabled = disabled
        self._allow_parser_replay = _allow_parser_replay
        # Concrete functions that passed their post-lowering checks in the
        # previous request, each supplied only under an equal declaration
        # environment (query_graph.DeclarationEnvironments).
        self._rechecked = _rechecked
        # The concrete checker also fills in operand types after lowering.
        self.needs_operand_types = set()
        # Image entries of the previous request whose lowered call sequence
        # equalled the one its checked source resolved to, supplied only under
        # an equal declaration environment. The key fixes the body, the environment
        # fixes every declaration that body can name, so the comparison would
        # repeat its last result. Recipe targets and substitutions, the image
        # key and specialization remain validated on every hit.
        self._call_checked = _call_checked
        self.call_checked = set()
        self.call_checks = 0
        self.call_skips = 0
        # Image entries of the previous parser-replay request for which no
        # compact payload matched the checked source, supplied only under an
        # equal declaration environment. The attempt reads the image, its
        # recipes, this checked body and the declarations it names: the entry
        # and its key fix the first three and the environment the last, so it
        # would be rejected again. Maps each key to the image that was tried.
        self._compact_rejected = _compact_rejected
        self.compact_rejected = {}
        self.compact_attempts = 0
        self.compact_skips = 0
        self._scalar_source_keys = set()
        self._scalar_call_keys = set()
        self._generic_source_invalid = set()
        self.bodies = {}
        self.reused = set()
        self.fresh_shape_matches = set()
        self.recipes = {}
        self.eligible_functions = 0
        self.body_hits = 0
        self.source_body_skips = 0
        self._source_program = None
        self._source_candidates = ()
        self._source_call_candidates = ()
        self._source_functions = {}
        self._source_handoffs = {}
        self._source_decode_misses = set()
        self.body_checks = 0
        self.body_skips = 0
        self.ownership_checks = 0
        self.ownership_skips = 0
        self._authorized_roots = {}
        self._target_index_owner = None
        self._target_index = None
        self.remapped = set()

    def admit_source_program(self, program, candidates, call_candidates, sources):
        if not (candidates or call_candidates) or self.disabled:
            return False
        # These spellings cover raw native-only declarations, scopes and type
        # operands, including the only intrinsic that produces NativeAllocator.
        # Overreject even comments/strings to avoid a second AST or token walk.
        if may_spell_native_only(sources):
            return False
        self._source_program = program
        self._source_candidates = candidates
        self._source_call_candidates = call_candidates
        return True

    def _ordinary_target_key(self, name):
        target = self._source_functions.get(name)
        if (target is None or id(target) not in self._source_candidates
                or target.attrs.get('return') != INT
                or any(param.attrs['type'] != INT for param in target.attrs['params'])):
            return None
        return _key(target, _source=True)

    def skip_source_body_check(self, function, checker):
        # GenericData replaces the root when it rewrites declarations. Do not
        # apply certificates from pre-rewrite trees to those checker inputs.
        # Lexical name lookup checks even unselected nominal declarations first;
        # no source writes the name of an enum that another module declares.
        with_calls = id(function) in self._source_call_candidates
        if (self.disabled or checker.program is not self._source_program
                or (not with_calls and id(function) not in self._source_candidates)
                or checker.functions.get(function.value) is not function
                or 'IO' not in checker.records
                or any(name != 'IO' and not (enum.attrs.get('error_enum') and re.match(r'm\d+__', name))
                       for name, enum in checker.records.items())
                or not checker.records['IO'].attrs.get('intrinsic')):
            return False
        key = _key(function, _source=True)
        # Walk for closure specialisations only after rejecting ineligible
        # source bodies, but before recording a key or replaying anything.
        if key is None or closures.must_check(checker, function):
            return False
        if with_calls:
            if not self._allow_parser_replay:
                return False
            self._source_functions = checker.functions
            self._scalar_call_keys.add(key)
        elif self._allow_parser_replay:
            self._scalar_source_keys.add(key)
        previous = self.previous.get(key[0])
        if previous is None or previous.key != key or previous.recipes:
            return False
        if type(previous.body) is _ScalarBody:
            if (not self._allow_parser_replay or bool(previous.body.ordinary_targets) != with_calls
                    or not _restore_i32_body(
                        function, previous.body,
                        _ordinary_target=self._ordinary_target_key if with_calls else None)):
                return False
            replayed = function
        else:
            if with_calls:
                return False
            replayed = _thaw_lowered_body(previous.body, _validate_node=_closed_scalar_node)
        if replayed is not function and _key(replayed) != key:
            # Checking this declaration normally must not cause another thaw
            # of the same rejected entry in Lowerer.
            self._source_decode_misses.add(key)
            return False
        self._source_handoffs[id(function)] = (function, replayed, previous)
        self.source_body_skips += 1
        return True

    def take_source_body(self, function):
        reserved = self._source_handoffs.pop(id(function), None)
        if reserved is None:
            return None
        original, replayed, previous = reserved
        if original is not function or self.disabled:
            raise RuntimeError('Source body replay has lost its checked declaration')
        body = previous.body
        # A session switching from an inspecting compile or build may start
        # with an image. One ordinary hit can prepare the next parser replay.
        if replayed is not original:
            body = self._parser_payload(previous.key, replayed) or body
        return self._record_replay(replayed, previous.key, body, ())

    def _parser_payload(self, key, function):
        if key in self._scalar_source_keys:
            projected = _project(function)
            if projected is not None:
                return projected.shape
        return None

    def prepare_generic_call(self, function, call, lowerer):
        # Called during ordinary lowering, before erasing compile-time operands.
        # The lowered projection checks the rest of the grammar at capture.
        key = _key(function) if self._allow_parser_replay and not self.disabled else None
        if key is not None and _checked_generic_call(call, lowerer) is None:
            self._generic_source_invalid.add(key)

    def capture(self, function, recipes=(), *, recipes_valid=True):
        key = None if self.disabled else _key(function)
        if key is None:
            return
        if key in self._scalar_call_keys:
            # Ordinary specializations are not generic recipes. They can only
            # produce a compact payload after this independent call proof.
            if not recipes:
                projected = _project(function, _ordinary_target=self._ordinary_target_key)
                if projected is not None and projected.shape.ordinary_targets:
                    self.eligible_functions += 1
                    self.bodies[key[0]] = (key, projected.shape)
                    self.recipes[key[0]] = ()
                    return
        if not recipes_valid:
            return
        body = None
        if not recipes:
            body = self._parser_payload(key, function)
        elif self._allow_parser_replay and key not in self._generic_source_invalid:
            body = _capture_generic_body(function, recipes)
        previous = self.previous.get(key[0]) if not recipes else None
        if (previous is not None and not previous.recipes
                and previous.key == key and type(previous.body) is _ScalarBody):
            # Inspecting and build requests may have no image to replay. Match
            # their fresh lowered shape for final reuse without authorizing any
            # body-check skips or claiming a lowered-body hit.
            current_shape = body
            if current_shape is None:
                projected = _project(function)
                current_shape = projected.shape if projected is not None else None
            if current_shape == previous.body:
                self.fresh_shape_matches.add(key[0])
        if body is None:
            call_names = {recipe[5] for recipe in recipes}
            if not _capture_is_pure(function, call_names):
                return
            body = _capture_lowered_body(function)
        self.eligible_functions += 1
        self.bodies[key[0]] = (key, body)
        self.recipes[key[0]] = tuple(recipes)

    def _preflight_recipes(self, recipes, lowerer):
        """Resolve every recipe without thawing the body or specializing targets."""
        if not recipes:
            return ()
        if self._target_index_owner != id(lowerer):
            targets = {}
            for candidate in lowerer.checker.functions.values():
                source_id = candidate.attrs.get('source_declaration_id')
                if source_id is not None:
                    if source_id in targets:
                        targets[source_id] = None
                    else:
                        targets[source_id] = candidate
            self._target_index_owner = id(lowerer)
            self._target_index = targets
        requests = []
        for source_id, revisions, mapping, canonical, site, old_name in recipes:
            target = self._target_index.get(source_id)
            if target is None:
                return None
            if tuple(target.attrs.get(field) for field in (
                    'source_signature_sha256', 'source_body_sha256',
                    'source_location_sha256')) != revisions:
                return None
            from crank_lang.incremental.semantic_identity import canonical_substitution
            if tuple((name, canonical_substitution(value, lowerer.data))
                     for name, value in mapping) != canonical:
                return None
            if any(not _replayable_substitution(value) for _, value in mapping):
                return None
            requests.append((target.value, mapping, site, old_name))
        return requests

    def replay(self, function, lowerer):
        key = None if self.disabled else _key(function)
        if key is None or key in self._source_decode_misses:
            return None
        previous = self.previous.get(key[0])
        if (previous is None or previous.key != key
                or type(previous.body) not in (bytes, _GenericBody)):
            return None
        body, recipes = previous.body, previous.recipes
        requests = self._preflight_recipes(recipes, lowerer)
        if requests is None:
            return None
        compact = type(body) is _GenericBody
        if compact:
            if not self._allow_parser_replay or not recipes:
                return None
            calls = _match_generic_body(function, body, recipes, lowerer)
            if calls is None:
                return None
            replayed = function
        else:
            carried = bool(recipes) and key in self._call_checked
            current_calls = (_current_recipe_calls(function, recipes, lowerer)
                             if recipes and not carried else ())
            if current_calls is None:
                return None
            replayed = _thaw_lowered_body(body)
            if (_key(replayed) != key or (recipes and not carried
                                          and _lowered_recipe_calls(replayed) != current_calls)):
                return None
            if carried:
                self.call_skips += 1
            elif recipes:
                self.call_checks += 1
        # Complete validation, decoding and ownership copies before mutating
        # specialization order/name state.
        owned_requests = [(target, copy.deepcopy(dict(mapping)), copy.deepcopy(site), old_name)
                          for target, mapping, site, old_name in requests]
        remaps = {}
        for target_name, mapping, site, old_name in owned_requests:
            new_name = lowerer.specialize(target_name, mapping, site)
            remaps[old_name] = new_name
        if compact:
            _lower_generic_calls(calls, remaps)
        if any(old_name != new_name for old_name, new_name in remaps.items()):
            if not compact:
                self._remap_calls(replayed, remaps)
            self.remapped.add(key[0])
            recipes = tuple(
                (*recipe[:5], remaps.get(recipe[5], recipe[5])) for recipe in recipes)
            body = (_capture_generic_body(replayed, recipes)
                    if compact else _capture_lowered_body(replayed))
        if not compact and recipes and self._allow_parser_replay:
            # Image hits can prepare compact replay after matching the fresh
            # checked source; unsupported operands retain the image fallback.
            # A remap publishes other recipes and another image, so only the
            # very entry that was tried last time skips the attempt.
            unchanged = body is previous.body
            if unchanged and key in self._compact_rejected:
                self.compact_skips += 1
                self.compact_rejected[key] = body
            else:
                self.compact_attempts += 1
                candidate = _capture_generic_body(replayed, recipes)
                if (candidate is not None and _match_generic_body(
                        function, candidate, recipes, lowerer) is not None):
                    body = candidate
                elif unchanged:
                    self.compact_rejected[key] = body
        if recipes and not compact and body is previous.body:
            # Only the very image and recipes that were compared stay carried:
            # a remap or a compact payload publishes a body that was not.
            self.call_checked.add(key)
        return self._record_replay(replayed, key, body, recipes)

    def _record_replay(self, replayed, key, body, recipes):
        self.bodies[key[0]] = (key, body)
        self.recipes[key[0]] = recipes
        self.reused.add(key[0])
        if type(body) is not _ScalarBody or not body.ordinary_targets:
            self._authorized_roots[id(replayed)] = key
        self.body_hits += 1
        return replayed

    @staticmethod
    def _remap_calls(function, remaps):
        pending = [function]
        seen = set()
        while pending:
            node = pending.pop()
            if type(node) is not Node or id(node) in seen:
                continue
            seen.add(id(node))
            if node.kind == 'call' and node.attrs.get('callee') in remaps:
                new_name = remaps[node.attrs['callee']]
                node.attrs['callee'] = new_name
                if node.children and node.children[0].kind == 'name':
                    node.children[0].value = new_name
            pending.extend(node.children)
            for value in node.attrs.values():
                if type(value) is Node:
                    pending.append(value)
                elif type(value) in (list, tuple):
                    pending.extend(item for item in value if type(item) is Node)
                elif type(value) is dict:
                    pending.extend(item for item in value.values() if type(item) is Node)

    def skip_body_check(self, function, checker):
        result = self._authorized(function) or self._carried(function)
        if result:
            self.body_skips += 1
        return result

    def skip_ownership(self, function, ir):
        result = self._authorized(function) or self._carried(function)
        if result:
            self.ownership_skips += 1
        return result

    def _carried(self, function):
        # The source check, lowering and every cross-function analysis still
        # run. Only the two per-function verdicts are carried over: both read
        # this lowered body, declarations and callee signatures, and all three
        # are fixed by the key and the function's declaration environment.
        if self.disabled or not self._rechecked or function.value in self.needs_operand_types:
            return False
        key = _recheck_key(function)
        return key is not None and key in self._rechecked

    def skip_literal_validation(self, function):
        # A published replay already passed this check. Concrete checking is
        # skipped on the replay and call remapping changes no literal or type.
        return self._authorized(function)

    def skip_origins(self, function, ir):
        if not self._authorized(function):
            return False
        identity = self._authorized_roots[id(function)][0]
        recipes = self.recipes.get(identity)
        if recipes is None:
            return False
        # Purity excludes local views, owners and aliases, but a scalar
        # generic call can still hold loans between argument evaluations.
        # Only by-value scalar targets are origin-free at the call site.
        for recipe in recipes:
            target = ir.functions.get(recipe[5])
            if target is None:
                return False
            attrs = target.attrs
            if (attrs.get('using') is not None or not _scalar(attrs.get('return'))
                    or any(p.attrs.get('mutable') or p.attrs.get('readonly')
                           or p.attrs.get('comptime') or not _scalar(p.attrs.get('type'))
                           for p in attrs['params'])):
                return False
        return True

    def _authorized(self, function):
        # Up to four passes ask this of every function, and most of a program
        # is never replayed. Without a recorded root no key can authorize it.
        recorded = self._authorized_roots.get(id(function))
        if recorded is None:
            return False
        key = _key(function)
        return key is not None and key[0] in self.reused and recorded == key


# Results can outlive their single-threaded session and share a generation.
# Publish one immutable object per generation even across concurrent readers.
_SNAPSHOT_LOCK = Lock()


@dataclass(frozen=True, slots=True)
class _DeferredSnapshots:
    generations: tuple


@dataclass(frozen=True, slots=True)
class FunctionCompilation:
    # The compatibility IR belongs to this caller; cached snapshots never retain
    # it. Backends may use it normally without mutating shared cache state.
    ir: object
    snapshots: tuple
    lowered_body_hits: int
    snapshot_hits: int
    eligible_functions: int = 0
    body_checks: int = 0
    body_skips: int = 0
    ownership_checks: int = 0
    ownership_skips: int = 0
    snapshots_built: int = 0
    source_body_skips: int = 0

    def __getattribute__(self, field):
        value = object.__getattribute__(self, field)
        if field == 'snapshots' and type(value) is _DeferredSnapshots:
            # Keep the public dataclass field a tuple on every access, including
            # repr, asdict and replace. Only emitted-C results defer this work.
            with _SNAPSHOT_LOCK:
                value = object.__getattribute__(self, field)
                if type(value) is _DeferredSnapshots:
                    value = tuple(generation.snapshot() for generation in value.generations)
                    object.__setattr__(self, field, value)
        return value

    def snapshot(self, name):
        return next(snapshot for snapshot in self.snapshots if snapshot.name == name)


class _SnapshotMode(Enum):
    EAGER = auto()     # Public FunctionReuseSession.compile()
    DEFERRED = auto()  # Public CEmissionSession.compile()
    OMIT = auto()      # CEmissionSession.emit() and build() expose no IR


@dataclass(frozen=True, slots=True)
class _StagedFunctions:
    ir: object
    entries: dict
    compilation: FunctionCompilation | None
    manifest: object = None


def _shared_record(position):
    """Stands in the bytes of a _FrozenTree for one shared record; _ThawTree binds it to that tree's table."""
    raise pickle.UnpicklingError('A frozen parse tree is read only through its own table')


class _ThawTree(pickle.Unpickler):
    def __init__(self, frozen):
        super().__init__(io.BytesIO(frozen.data))
        self._shared = frozen.shared

    def find_class(self, module, name):
        if name == '_shared_record' and module == __name__:
            return self._shared.__getitem__
        return super().find_class(module, name)


# What writing or loading the bytes of a tree may raise for a tree that must stay live.
_FROZEN_TREE_FAILURES = (RecursionError, pickle.PickleError, TypeError, AttributeError,
                         ValueError, ImportError, IndexError, EOFError)


class _FrozenTree:
    """One retained parse tree as immutable bytes instead of a live graph.

    The inherited cache copies an entry with copy.deepcopy on every hit; this
    record answers that copy by loading its bytes, so each hit is still a
    private tree that shares nothing mutable with the cache or another request.
    Sharing and cycles inside the tree are kept as deepcopy keeps them, and the
    immutable records that deepcopy returns as themselves (types, affine
    lengths, static tables) stay the same objects: the bytes hold only their
    position in shared.

    Writing the bytes reads the tree and changes nothing in it, and the bytes
    of a tree are those of its deepcopy, so a tree is frozen directly: no
    private live copy is made first. The bytes are first loaded by the request
    that reuses them, not when they are written.
    """
    __slots__ = ('data', 'shared')

    def __init__(self, data, shared):
        self.data, self.shared = data, shared

    @classmethod
    def freeze(cls, tree):
        """The frozen form of tree, or None when it must stay a live tree."""
        from crank_lang.frontend.frontend import StaticTable
        from crank_lang.semantics.affine import Affine
        shared = []

        def position(value):
            # The pickler remembers each object it wrote, so one record is placed once.
            shared.append(value)
            return _shared_record, (len(shared) - 1,)
        try:
            stream = io.BytesIO()
            pickler = pickle.Pickler(stream, protocol=pickle.HIGHEST_PROTOCOL)
            # Looked up by exact type inside the pickler: no call per ordinary object.
            pickler.dispatch_table = {Ty: position, Affine: position, StaticTable: position}
            pickler.dump(tree)
        except _FROZEN_TREE_FAILURES:
            return None
        return cls(stream.getvalue(), tuple(shared))

    def __deepcopy__(self, memo):
        return _ThawTree(self).load()


class _ProgramParseCache(ParseCache):
    """Parse cache bounded by the one program its session retains.

    A fixed bound smaller than a program evicts, on every request, exactly the
    trees the next request asks for first, so no unchanged source is ever
    reused. Here the bound is the configured floor or the number of distinct
    sources of the request in flight, whichever is larger: a request never
    evicts its own sources, and the next request starts from the size of the
    last one, so a program that shrank gives the room back. Keys and hashing
    are the inherited ones. A retained tree is held as bytes (_FrozenTree), not
    as a second live graph: a miss writes them from the tree it parsed, before
    any caller sees that tree, and a hit loads a private tree from them. A tree
    that cannot be frozen stays a live private copy, as in the inherited cache.
    Bytes that do not load are dropped by the request that asked for them: it
    parses the source again and keeps that revision as a live private copy.

    The bytes written here hold a plain Token or Node as its field values in
    field order, and a hit rebuilds it by calling the class on them. No field
    name is written per record and no state dict is built per record on a hit.
    A record with any other attribute layout or a subclass is written with its
    named state, and a tree this form cannot write (a Node that is reached
    again through its own fields without passing a list or dict) is written as
    _FrozenTree.freeze writes it, so what a hit returns is unchanged.
    """
    def __init__(self, max_entries=128, *, collect_identities=False):
        super().__init__(max_entries, collect_identities=collect_identities)
        self._floor = max_entries
        self._request_paths = set()
        self._keep_live = None  # The one key whose bytes just failed to load.

    def begin_request(self):
        self.max_entries = max(self._floor, len(self._request_paths))
        self._request_paths = set()
        self._trim()

    def _parse(self, path, source, *, item_docs=None):
        self._request_paths.add(str(path))
        self.max_entries = max(self.max_entries, len(self._request_paths))
        return super()._parse(path, source, item_docs=item_docs)

    @staticmethod
    def _positional(record):
        """The field names of a dataclass that record(*values) rebuilds exactly, or None."""
        from dataclasses import fields
        if hasattr(record, '__post_init__') or '__slots__' in vars(record):
            return None
        names = tuple(field.name for field in fields(record) if field.init)
        return names if len(names) == len(fields(record)) else None

    @classmethod
    def _freeze(cls, tree):
        """tree as a _FrozenTree with positional Token and Node records, or None."""
        from crank_lang.frontend.frontend import StaticTable, Token
        from crank_lang.semantics.affine import Affine
        shared = []

        def position(value):
            shared.append(value)
            return _shared_record, (len(shared) - 1,)

        def record(plain, names):
            names = list(names)

            def reduce(value):
                # Exact type by dispatch, so the class is plain itself. Any other
                # set or order of attributes is written with its names, as the
                # default reduction writes it. This runs once per record of a
                # miss: the state is read and compared without a call.
                state = value.__dict__
                if [*state] == names:
                    return plain, tuple(state.values())
                return value.__reduce_ex__(pickle.HIGHEST_PROTOCOL)
            return reduce
        table = {Ty: position, Affine: position, StaticTable: position}
        for plain in (Token, Node):
            names = cls._positional(plain)
            if names is not None:
                table[plain] = record(plain, names)
        try:
            stream = io.BytesIO()
            pickler = pickle.Pickler(stream, protocol=pickle.HIGHEST_PROTOCOL)
            pickler.dispatch_table = table
            pickler.dump(tree)
        except _FROZEN_TREE_FAILURES:
            return None
        return _FrozenTree(stream.getvalue(), tuple(shared))

    def _retain(self, key, result):
        if self._keep_live == key:
            self._keep_live = None
        else:
            # A Node is written after its fields: a cycle that reaches it without
            # passing a list or dict is not writable positionally.
            frozen = self._freeze(result) or _FrozenTree.freeze(result)
            if frozen is not None:
                return frozen
        return super()._retain(key, result)

    def _restore(self, key, held):
        if type(held) is not _FrozenTree:
            return super()._restore(key, held)
        try:
            return _ThawTree(held).load()
        except _FROZEN_TREE_FAILURES as error:
            self._keep_live = key
            raise _NotRestored from error


class FunctionReuseSession:
    """Experimental strict-bootstrap client, retaining one successful program.

    Source declaration checks and cross-function analyses run on every request.
    Eligible hits skip lowering, concrete body checking and ownership. Closed
    scalar hits can also skip their source body check. Other concrete functions
    carry only their concrete recheck and ownership check, and only while the
    declarations of the modules they can depend on are unchanged. Then an
    image hit that was already compared with the call sequence of its checked
    source carries that comparison. Final snapshots can be
    reused after dependency validation. No speedup is implied.
    """
    def __init__(self, *, verify_executable_hash=False):
        from crank_lang.incremental.compiler_bootstrap import _SessionGuard
        self._guard = _SessionGuard(verify_executable_hash=verify_executable_hash)
        self._entries = _Entries()
        # Unchanged sources (by path and SHA-256) reuse their parse tree and
        # syntax identity; each request still receives a private deep copy.
        self._parse_cache = _ProgramParseCache(collect_identities=True)

    def clear(self):
        self._entries.clear()
        self._parse_cache = type(self._parse_cache)(collect_identities=True)

    def close(self):
        self.clear()
        self._guard.close()

    @property
    def query_stats(self):
        """Query counts of the published request, or None when nothing is retained."""
        graph = getattr(self._entries, 'graph', None)
        return graph.stats if graph is not None else None

    def _validate(self, *, _check_compiler=True):
        from crank_lang.incremental.compiler_bootstrap import CompilerDrift
        try:
            self._guard._validate(_check_compiler=_check_compiler)
        except CompilerDrift:
            self.close()
            raise

    def compile(self, entry):
        stage = self._stage(entry, snapshot_mode=_SnapshotMode.EAGER)
        self._entries = stage.entries
        return stage.compilation

    def _stage(self, entry, *, snapshot_mode, _allow_parser_replay=False,
               _defer_compiler_validation=False, _without_reuse=False):
        from crank_lang.frontend.distinct_types import InstanceClash
        from crank_lang.incremental.compiler_bootstrap import CompilerDrift
        from crank_lang.incremental.query_graph import query_function_dependencies
        self._validate()
        dep = self._guard._runtime.dependencies
        invocation = str(Path(entry).absolute())
        resolved = str(Path(invocation).resolve())
        source_eligible = (_allow_parser_replay
                           or any(not entry.recipes and type(entry.body) is bytes
                                  for entry in self._entries.values()))
        self._parse_cache.begin_request()
        loader = dep._RecordingLoader(
            self._parse_cache, stable_identities=True,
            _certify_source_node=_closed_scalar_node if source_eligible else None,
            _certify_source_call=_raw_ordinary_call if _allow_parser_replay else None)
        try:
            program = loader.discover(invocation)
            with phase("dependency manifest"):
                before = dep._manifest_for_loader(
                    loader, invocation, resolved, self._guard._runtime.identity,
                    _check_compiler=not _defer_compiler_validation,
                    _verify_executable_hash=self._guard._verify_executable_hash)
            # Generic data checking can remove source declarations. Detect
            # native-only features before those templates can disappear.
            disabled = _without_reuse or ('type_spellings' in program.attrs
                                          and may_spell_native_only(loader.sources.values())
                                          and native_only_feature_token(program) is not None)
            with phase("interface revision"):
                interfaces = {}
                environments = _declaration_environments(
                    loader, program, getattr(self._entries, 'interfaces', None), interfaces)
                rechecked = call_checked = compact_rejected = frozenset()
                if environments is not None:
                    rechecked = environments.carried(getattr(self._entries, 'rechecked', None))
                    call_checked = environments.carried(getattr(self._entries, 'call_checked', None))
                    if _allow_parser_replay:
                        compact_rejected = environments.carried(
                            getattr(self._entries, 'compact_rejected', None))
            transaction = _Transaction(
                self._entries, disabled, _allow_parser_replay=_allow_parser_replay,
                _rechecked=rechecked, _call_checked=call_checked,
                _compact_rejected=compact_rejected)
            # This exact no-cache loader's parser graph has stayed local to
            # this producer. Declaration graphs are disjoint except immutable
            # types/identity metadata and the combined root's first token.
            # Exposed discovery and public checking retain ordinary copies.
            # The session parse cache hands out private deep copies only.
            loader._unexposed_generic_data = (type(loader) is dep._RecordingLoader
                                              and loader.parse_cache is self._parse_cache)
            ir = loader._check_and_lower_owned_fresh(
                stable_bindings=True, _function_reuse=transaction)
            candidates = {}

            def select(name, function):
                key = _key(function)
                staged = transaction.bodies.get(key[0]) if key is not None else None
                if staged is None:
                    return False
                candidates[name] = (key, staged)
                return True

            with phase("dependency summaries"):
                dependencies, graph = query_function_dependencies(
                    ir, select=select, previous=getattr(self._entries, 'graph', None))
            reusable = {}
            eligible = {}
            for name, dependency in dependencies.items():
                if dependency.whole_program_fallback:
                    continue
                key, staged = candidates[name]
                eligible[name] = (key, staged, dependency)
                previous = self._entries.get(key[0])
                if (previous is not None
                        and (key[0] in transaction.reused
                             or key[0] in transaction.fresh_shape_matches)
                        and key[0] not in transaction.remapped
                        and previous.key == key
                        and previous.dependencies == dependency):
                    reusable[name] = previous
            finals = {name: previous.final for name, previous in reusable.items()
                      if previous.final is not None}
            snapshot_hits = len(finals)
            for_emission = snapshot_mode is not _SnapshotMode.EAGER
            if snapshot_mode is not _SnapshotMode.OMIT:
                missing = tuple(name for name in eligible if name not in finals)
                if for_emission:
                    finals.update((name, _CheckedGeneration(ir, name)) for name in missing)
                else:
                    finals.update((snapshot.name, snapshot) for snapshot in
                                  _freeze_functions_verified(ir, missing))
            replacement = _Entries()
            replacement.graph = graph
            replacement.interfaces = interfaces
            if environments is not None and not transaction.disabled:
                # Every function here was checked in this request or carried
                # from one that checked it under this same environment.
                replacement.rechecked = (environments, frozenset(
                    key for function in ir.functions.values()
                    if (key := _recheck_key(function)) is not None))
            replacement.work = (transaction.body_checks, transaction.body_skips,
                                transaction.ownership_checks, transaction.ownership_skips)
            replacement.call_work = (transaction.call_checks, transaction.call_skips)
            replacement.compact_work = (transaction.compact_attempts, transaction.compact_skips)
            call_keys, rejected_keys = set(), set()
            for name, (key, (body_key, body), dependency) in eligible.items():
                previous = reusable.get(name)
                # Artifact-only requests keep an already published snapshot
                # payload but never capture one. A later inspecting request
                # can stage a payload without changing the existing C key.
                identity = (previous.emission_identity if previous is not None else
                            _EmissionIdentity(name) if for_emission else None)
                replacement[key[0]] = _Entry(body_key, body, finals.get(name), dependency,
                                              identity, transaction.recipes.get(key[0], ()))
                if type(body) is bytes and body_key in transaction.call_checked:
                    call_keys.add(body_key)
                    # The rejection describes this very image and the recipes
                    # replay published beside it, not a later capture.
                    if (transaction.compact_rejected.get(body_key) is body
                            and key[0] in transaction.reused
                            and key[0] not in transaction.remapped):
                        rejected_keys.add(body_key)
            if environments is not None and not transaction.disabled:
                # Published with the entries they describe: a function that was
                # lowered afresh, remapped or left unpublished is not carried.
                replacement.call_checked = (environments, frozenset(call_keys))
                replacement.compact_rejected = (environments, frozenset(rejected_keys))
            # The runtime validation right after this owns the compiler check;
            # nothing between the two can change the interpreter or sources.
            with phase("dependency manifest"):
                after = dep._manifest_for_loader(loader, invocation, resolved,
                                                 self._guard._runtime.identity,
                                                 _check_compiler=False)
            if after != before:
                raise dep.DependencyChanged('Dependencies changed during function reuse')
            self._validate(_check_compiler=not _defer_compiler_validation)
            compilation = None
            if snapshot_mode is not _SnapshotMode.OMIT:
                snapshots = tuple(finals[name] for name in eligible)
                compilation = FunctionCompilation(
                    ir, _DeferredSnapshots(snapshots) if for_emission else snapshots,
                    transaction.body_hits, snapshot_hits,
                    len(eligible), transaction.body_checks, transaction.body_skips,
                    transaction.ownership_checks, transaction.ownership_skips,
                    len(missing), transaction.source_body_skips)
            return _StagedFunctions(ir, replacement, compilation, after)
        except InstanceClash:
            if _without_reuse: raise
        except CompilerDrift:
            self.close()
            raise
        except BaseException:
            self._validate()
            raise
        # Lowering has to start again with fewer instances, and what this request
        # already took from the last one names them.
        return self._stage(entry, snapshot_mode=snapshot_mode, _allow_parser_replay=_allow_parser_replay,
                           _defer_compiler_validation=_defer_compiler_validation, _without_reuse=True)
