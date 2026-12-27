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


def _project(directory, *, inspect=False):
    config = nearest_config(Path(directory) / "main.crk")
    if config is None:
        if inspect:
            return Path(directory).resolve() / "main.crk", None, {}, {}
        raise ValueError(f"No crank.toml at or above {directory}. Pass a source file explicitly.")
    # Expand Windows short directory names without following links in the entry.
    config = config.parent.resolve() / config.name
    base, targets = _defaults(config)
    entry = config.parent / base.get("entry", "main.crk")
    asked(entry)
    if not entry.is_file() or entry.resolve() != entry or nearest_config(entry) != config:
        raise ValueError(f"Expected a regular file at {entry} within {config}'s project. Pass a source file explicitly.")
    return entry, config, base, targets


def project_entry(directory):
    return _project(directory)[0]


def _settings(base, targets, target, profile, memory_limit, wasm_memory_pages):
    """Select each build field and record the table or flag that supplied it."""
    from crank_lang.backends.shared.resource_profile import validate_memory_bound, validate_profile

    def choose(key, fallback):
        common = (base[key], "build") if key in base else (fallback, "default")

        def selected(name):
            table = targets.get(name, {})
            return (table[key], "target." + name) if key in table else common

        if target != "both" or key in targets.get("both", {}):
            return selected(target)
        native, wasm = selected("native"), selected("wasm")
        if native[0] != wasm[0]:
            raise ValueError(f"Conflicting {key} defaults. Select --target native or wasm, or set --{key}.")
        return native if native == wasm else (native[0], native[1] + "+" + wasm[1])

    if profile is None:
        profile, profile_source = choose("profile", "hosted")
    else:
        profile_source = "flag"
    if memory_limit is None and wasm_memory_pages is None:
        memory_limit, limit_source = choose("memory-limit", None)
    else:
        limit_source = "flag" if memory_limit is not None else "default"
    validate_profile(profile, target)
    validate_memory_bound(profile, memory_limit, wasm_memory_pages)
    return profile, memory_limit, profile_source, limit_source


def build_defaults(path, target, *, profile=None, memory_limit=None, wasm_memory_pages=None):
    """Flags override each field independently. A combined build has one profile."""
    base, targets = _defaults(nearest_config(Path(path).resolve()))
    return _settings(base, targets, target, profile, memory_limit, wasm_memory_pages)[:2]


def describe_build(file=None, target=None, profile=None, memory_limit=None, wasm_memory_pages=None):
    """Show the effective settings without reading source or starting a compiler."""
    from crank_lang.backends.shared.resource_profile import validate_wasm_memory_pages
    if file is None:
        entry, config, base, targets = _project(Path.cwd(), inspect=True)
        entry_source = "build" if "entry" in base else "default"
    else:
        entry, entry_source = Path(file).resolve(), "flag"
        config = nearest_config(entry)
        base, targets = _defaults(config)
    target_source = "default" if target is None else "flag"
    if target is None: target = "both"
    profile, memory_limit, profile_source, limit_source = _settings(
        base, targets, target, profile, memory_limit, wasm_memory_pages)
    validate_wasm_memory_pages(wasm_memory_pages, target)
    if wasm_memory_pages is not None and memory_limit is not None:
        raise ValueError("--wasm-memory-pages and --memory-limit cannot be combined; use --memory-limit")
    return {
        "manifest": str(config) if config is not None else None,
        "entry": str(entry), "target": target, "profile": profile,
        "memory_limit": memory_limit, "wasm_memory_pages": wasm_memory_pages,
        "sources": {"entry": entry_source, "target": target_source, "profile": profile_source,
                    "memory_limit": limit_source, "wasm_memory_pages": "flag" if wasm_memory_pages is not None else "default"},
    }
