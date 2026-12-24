"""Resolve a project entry and its target-specific resource defaults."""
from pathlib import Path

from crank_lang.frontend.modules import nearest_config
from crank_lang.frontend.permissions import build_tables, read_config
from crank_lang.frontend.target_files import asked


def _defaults(config):
    if config is None:
        return {}, {}
    try:
        _, document = read_config(config)
        return build_tables(document)
    except ValueError as error:
        raise ValueError(f"E414 {config}: {error}") from None


def project_entry(directory):
    config = nearest_config(Path(directory) / "main.crk")
    if config is None:
        raise ValueError(f"No crank.toml at or above {directory}. Pass a source file explicitly.")
    # Expand Windows short directory names without following links in the entry.
    config = config.parent.resolve() / config.name
    defaults, _ = _defaults(config)
    entry = config.parent / defaults.get("entry", "main.crk")
    asked(entry)
    if not entry.is_file() or entry.resolve() != entry or nearest_config(entry) != config:
        raise ValueError(f"Expected a regular file at {entry} within {config}'s project. Pass a source file explicitly.")
    return entry


def build_defaults(path, target, *, profile=None, memory_limit=None, wasm_memory_pages=None):
    """Flags override each field independently. A combined build has one profile."""
    from crank_lang.backends.shared.resource_profile import validate_memory_bound, validate_profile
    base, targets = _defaults(nearest_config(Path(path).resolve()))

    def choose(key, fallback):
        if key in targets.get(target, {}):
            return targets[target][key]
        common = base.get(key, fallback)
        if target != "both":
            return common
        native, wasm = (targets.get(t, {}).get(key, common) for t in ("native", "wasm"))
        if native != wasm:
            raise ValueError(f"Conflicting {key} defaults. Select --target native or wasm, or set --{key}.")
        return native

    if profile is None:
        profile = choose("profile", "hosted")
    if memory_limit is None and wasm_memory_pages is None:
        memory_limit = choose("memory-limit", None)
    validate_profile(profile, target)
    validate_memory_bound(profile, memory_limit, wasm_memory_pages)
    return profile, memory_limit
