import os

import keyring
from keyring.errors import PasswordDeleteError

KEYRING_SERVICE = "vesper"


def env_var_name(name: str) -> str:
    return f"{name.upper()}_API_KEY"


def get_secret(name: str) -> str:
    value = os.environ.get(env_var_name(name)) or keyring.get_password(
        KEYRING_SERVICE, name
    )
    if not value:
        raise RuntimeError(
            f"No secret named {name!r}: set it in the keyring or the environment"
        )
    return value


def secret_source(name: str) -> str | None:
    """Return where `name` is configured ('env' or 'keyring'), or None if missing."""
    if os.environ.get(env_var_name(name)):
        return "env"
    if keyring.get_password(KEYRING_SERVICE, name):
        return "keyring"
    return None


def set_secret(name: str, value: str) -> None:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"Secret value for {name!r} must not be empty")
    keyring.set_password(KEYRING_SERVICE, name, cleaned)


def delete_secret(name: str) -> bool:
    """Remove `name` from the system keyring. Returns False if it was not present."""
    try:
        keyring.delete_password(KEYRING_SERVICE, name)
    except PasswordDeleteError:
        return False
    return True
