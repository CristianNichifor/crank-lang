"""Source identifiers accepted by both collection installs and offline recovery."""
import re

HTTPS_REPOSITORY = re.compile(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?/[a-zA-Z0-9._~/-]+")
_NUMBER = r"(0|[1-9][0-9]{0,19})"
_VERSION = re.compile(r"\.".join([_NUMBER] * 3))
MAX_COMPONENT = (1 << 64) - 1


def parse_version(text):
    """Return a numeric triple for a canonical stable release."""
    match = _VERSION.fullmatch(text) if isinstance(text, str) else None
    if match:
        version = tuple(map(int, match.groups()))
        if max(version) <= MAX_COMPONENT:
            return version
    raise ValueError(f"invalid registry version {text!r}, expected X.Y.Z with canonical u64 components")


def license_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.+-]{0,99}", value):
        raise ValueError("supply a single license identifier")
    return value


def registry_revision(origin):
    """The version and license of a registry pin, checked as for publication."""
    if not origin.startswith("registry+"):
        raise ValueError("existing pin is not from a registry")
    version, _, identifier = origin.removeprefix("registry+").partition("#")
    parse_version(version)
    return version, license_id(identifier)
