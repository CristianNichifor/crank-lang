"""Child process setup shared by the compiler and test drivers."""


def no_core_dump():
    """Save no core dumps of this process and its children: tests trap on purpose."""
    try: import resource
    except ImportError: return  # not a Unix system
    resource.setrlimit(resource.RLIMIT_CORE, (0, resource.getrlimit(resource.RLIMIT_CORE)[1]))
