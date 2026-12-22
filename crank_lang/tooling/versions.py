"""Stable registry versions. Parse constraints once before scanning releases."""
import re


_NUMBER = r"(0|[1-9][0-9]{0,19})"
_VERSION = re.compile(r"\.".join([_NUMBER] * 3))
_TERM = re.compile(r"(>=|<=|>|<|=|\^|~)?[ \t]*([0-9.]+)")
_MAX = (1 << 64) - 1


def parse_version(text):
    """Return a numeric triple for a canonical stable release."""
    match = _VERSION.fullmatch(text) if isinstance(text, str) else None
    if match:
        version = tuple(map(int, match.groups()))
        if max(version) <= _MAX:
            return version
    raise ValueError(f"invalid registry version {text!r}, expected X.Y.Z with canonical u64 components")


def _after(version, index):
    # Carry at the component limit. (MAX + 1, 0, 0) is the exclusive end.
    while index and version[index] == _MAX:
        index -= 1
    return version[:index] + (version[index] + 1,) + (0,) * (2 - index)


def _bounds(constraint):
    """Intersect all terms into one half-open range of stable triples."""
    low, high = (0, 0, 0), (_MAX + 1, 0, 0)
    if not isinstance(constraint, str):
        raise ValueError("expected a registry version constraint")
    if constraint.strip(" \t") == "*":
        return low, high
    for term in constraint.split(","):
        match = _TERM.fullmatch(term.strip(" \t"))
        if not match:
            raise ValueError(f"invalid registry version constraint {constraint!r}")
        op, text = match.groups()
        version = parse_version(text)
        if op == ">":
            low = max(low, _after(version, 2))
        elif op == ">=":
            low = max(low, version)
        elif op == "<":
            high = min(high, version)
        elif op == "<=":
            high = min(high, _after(version, 2))
        else:
            low = max(low, version)
            # A caret fixes the first nonzero component, a tilde the minor.
            index = 2
            if op == "~":
                index = 1
            elif op == "^":
                index = 0 if version[0] else 1 if version[1] else 2
            high = min(high, _after(version, index))
    if low >= high:
        raise ValueError(f"empty registry version range {constraint!r}")
    return low, high


def satisfies(version, constraint):
    low, high = _bounds(constraint)
    return low <= parse_version(version) < high


def select_version(available, constraint):
    """Select the greatest matching release regardless of directory order."""
    low, high = _bounds(constraint)
    best = None
    for text in available:
        version = parse_version(text)
        if low <= version < high and (best is None or version > best):
            best = version
    if best is None:
        raise ValueError(f"no registry version matches {constraint!r}")
    return ".".join(map(str, best))
