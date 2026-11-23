"""Opt-in credential file loader.

The service NEVER reads a credential file unless EMAGR_CF_CREDENTIALS_FILE is
explicitly set. Parsed values are returned to the provider object only: they are
never logged, printed, persisted to metadata, or included in error messages.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from ..core.errors import ProviderUnavailable

_ACCOUNT = re.compile(r"^[a-fA-F0-9]{32}$")
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{30,200}$")
_ENV_NAMES = {"CLOUDFLARE_ACCOUNT_ID", "CF_ACCOUNT_ID", "ACCOUNT_ID", "ID"}
_TOKEN_NAMES = {"CLOUDFLARE_API_TOKEN", "CF_API_TOKEN", "API_TOKEN", "TOKEN", "API_KEY"}


class CredentialFormatError(Exception):
    pass


def load_credentials(path: str | os.PathLike) -> tuple[str, str]:
    """Return (account_id, api_token) from a file, with no value ever echoed."""
    try:
        text = Path(path).expanduser().read_text()
    except (OSError, UnicodeError) as exc:
        raise ProviderUnavailable("credential file could not be read") from exc
    if not text.strip():
        raise ProviderUnavailable("credential file is empty")

    candidates: list[str] = []
    account = token = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if "=" in line or ":" in line:
            delimiter = "=" if "=" in line else ":"
            key, _, value = line.partition(delimiter)
            name = key.strip().upper().replace("-", "_").replace(" ", "_")
            value = value.strip().strip('"').strip("'")
            if name in _ENV_NAMES and _ACCOUNT.fullmatch(value):
                account = account or value
            elif name in _TOKEN_NAMES and _TOKEN.fullmatch(value):
                token = token or value
            elif value:
                candidates.append(value)
        else:
            candidates.append(line)

    # Plain-line files: the 32-hex token is the account id, the longer opaque
    # token is the API key. Labels and other short fields are ignored.
    for value in candidates:
        if not account and _ACCOUNT.fullmatch(value):
            account = value
        elif not token and _TOKEN.fullmatch(value) and value != account:
            token = value
        elif not account:
            parts = value.split()
            for part in parts:
                if not account and _ACCOUNT.fullmatch(part):
                    account = part
                elif not token and _TOKEN.fullmatch(part) and part != account:
                    token = part

    if not account or not token:
        raise ProviderUnavailable("credential file did not contain a valid account id and token")
    return account, token
