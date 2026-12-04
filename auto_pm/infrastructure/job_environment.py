"""Environment values that a cockpit-launched check may inherit or persist."""

from collections.abc import Mapping


def without_credentials(environment: Mapping[str, str]) -> dict[str, str]:
    """Keep ordinary settings, excluding lease and desk credentials (including credential-file paths)."""
    return {
        key: value for key, value in environment.items()
        if "LEASE" not in key.upper() and not key.upper().startswith("AUTO_PM_DESK_CREDENTIAL")
    }
