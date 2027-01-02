"""Private pickle reducers shared by parse trees and checked IR snapshots."""
from dataclasses import fields
import pickle


def positional(record):
    """The field names of a dataclass that record(*values) rebuilds exactly, or None."""
    if hasattr(record, '__post_init__') or '__slots__' in vars(record):
        return None
    names = tuple(field.name for field in fields(record) if field.init and not field.kw_only)
    return names if len(names) == len(fields(record)) else None


class _PathReference:
    """Memoize a relocated token path once within a single pickle.

    Persistent IDs bypass the pickle memo. The first occurrence of this
    object loads the path through the snapshot's persistent ID and str
    returns that exact string. Subsequent occurrences use the memo.
    """
    __slots__ = ("path",)

    def __init__(self, path):
        self.path = path

    def __reduce__(self):
        return str, (self.path,)


def _record(plain, names, references=None):
    names = list(names)

    def reduce(value):
        # The dispatch table selects the exact type. Preserve extra, missing
        # and reordered attributes via the class's normal named state.
        state = value.__dict__
        if [*state] == names:
            values = tuple(state.values())
            if references and type(values[-1]) is str and values[-1] in references:
                values = (*values[:-1], references[values[-1]])
            return plain, values
        return value.__reduce_ex__(pickle.HIGHEST_PROTOCOL)
    return reduce


def record_reducers(paths=()):
    """For plain nodes and tokens a reader needs no intermediate state dictionary."""
    from crank_lang.frontend.frontend import Node, Token
    reducers = {}
    for plain in (Token, Node):
        names = positional(plain)
        if names is not None:
            refs = {path: _PathReference(path) for path in paths} if plain is Token and names[-1] == "file" else None
            reducers[plain] = _record(plain, names, refs)
    return reducers
