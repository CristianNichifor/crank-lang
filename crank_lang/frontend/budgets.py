"""Optional project limits for check --budgets."""
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.permissions import _place, read_config

KEYS = ("max-file-lines", "max-function-lines", "max-unsafe-blocks", "max-retained-checks")


def parse_budgets(config, lines, document):
    """Validate the same limits for disk and in-memory project manifests."""
    def bad(message, key="budgets"):
        raise Fault("E414", f"{config}: {message}", _place(config, lines, key, section="budgets"),
                    "Use nonnegative integers for " + ", ".join(KEYS) + ".")

    table = document.get("budgets", {})
    if not isinstance(table, dict):
        bad("[budgets] must be a table")
    for key, limit in table.items():
        if key not in KEYS:
            bad(f"unknown key {key} in [budgets]", key)
        if type(limit) is not int or limit < 0:
            bad(f"[budgets] {key} must be a nonnegative integer", key)
    return table


def load_budgets(entry) -> dict[str, int]:
    """Read fresh limits even when the checked program came from a semantic cache."""
    from crank_lang.frontend.modules import ConfigError, nearest_config
    try:
        config = nearest_config(entry)
        if config is None:
            return {}
        return parse_budgets(config, *read_config(config))
    except ConfigError as error:
        raise error.fault(None) from None
