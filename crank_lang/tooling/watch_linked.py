"""Choose the C interface admitted by one hosted incremental build watch.

Only the Crank side is cached. The ordinary backend still checks headers,
resolves libraries, stages objects and bitcode and verifies them after linking.
"""


def linked_imports(args):
    """Enable entry imports only when the build names a provider.

    This applies to executables and shared libraries alike. A header alone
    checks prototypes and supplies no definitions.
    """
    return bool(args.foreign_object or args.foreign_bitcode or args.link_library)


def accepts_linked(args, store):
    """Defer externally linked projects with a permission table to the full check.

    The table may have appeared since the last round, even when no Crank
    module changed. Manifest-provided C inputs are already declined by
    ModuleStore.check_pins independently of the command line.
    """
    return store.permissions is None or not (linked_imports(args) or args.foreign_header)
