"""Choose the C interface admitted by one hosted incremental build watch.

Only the Crank side is cached. The ordinary backend still checks headers,
resolves libraries, stages objects and bitcode and verifies them after linking.
"""


def linked_imports(args):
    """Whether the command line names a provider.

    This applies to executables and shared libraries alike. A header alone
    checks prototypes and supplies no definitions.
    """
    return bool(args.foreign_object or args.foreign_bitcode or args.link_library)


def accepts_linked(args, store):
    """Reconsider providers and permissions on every save, even on cache hits."""
    provider = linked_imports(args) or bool(store.c_inputs)
    if store._has_imports and not provider: return False
    return store.permissions is None or not (provider or args.foreign_header)
