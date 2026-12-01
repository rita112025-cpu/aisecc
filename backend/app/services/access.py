"""Local API access token.

The token lives in data/.token. Its file permissions are restricted by install.ps1 (owner, SYSTEM and
Administrators only), so other local accounts cannot read it and therefore cannot call the API.
It is deliberately NOT embedded in any served page: anyone can fetch the page. start.ps1 hands it to the
browser in the URL fragment (`#t=`), which is never sent to the server; the frontend stores it in
sessionStorage and removes it from the address bar.
"""

from __future__ import annotations

import secrets
from pathlib import Path

TOKEN_HEADER = "X-AISECC-Token"  # noqa: S105 - header name, not a secret value
MIN_LENGTH = 32


def load_or_create_token(path: Path) -> str:
    """Read the token file, or create a new random token. Creation is what install/start rely on."""
    if path.is_file():
        existing = path.read_text(encoding="utf-8").strip()
        if len(existing) >= MIN_LENGTH:
            return existing
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token, encoding="utf-8")
    return token


def is_valid(presented: str | None, expected: str) -> bool:
    return bool(presented) and secrets.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))
