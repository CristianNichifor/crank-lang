"""Private pickle reducers shared by parse trees and checked IR snapshots."""
from dataclasses import fields
import pickle


def positional(record):
    """The field names of a dataclass that record(*values) rebuilds exactly, or None."""
    if hasattr(record, '__post_init__') or '__slots__' in vars(record):
        return None
    names = tuple(field.name for field in fields(record) if field.init and not field.kw_only)
    return names if len(names) == len(fields(record)) else None


def _record(plain, names):
    names = list(names)

    def reduce(value):
        # The dispatch table selects the exact type. Preserve extra, missing
        # and reordered attributes via the class's normal named state.
        state = value.__dict__
        if [*state] == names:
            return plain, tuple(state.values())
        return value.__reduce_ex__(pickle.HIGHEST_PROTOCOL)
    return reduce


def record_reducers():
    """For plain nodes and tokens a reader needs no intermediate state dictionary."""
    from crank_lang.frontend.frontend import Node, Token
    return {plain: _record(plain, names) for plain in (Token, Node)
            if (names := positional(plain)) is not None}
