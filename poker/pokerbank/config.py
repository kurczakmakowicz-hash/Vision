"""Runtime settings, read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    db_path: str
    currency: str
    invite_code: str
    cookie_secure: bool

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_path=os.environ.get("POKERBANK_DB", "pokerbank.db"),
            currency=os.environ.get("POKERBANK_CURRENCY", "PLN"),
            # When set, people need this code to register. Leave empty for open sign-up.
            invite_code=os.environ.get("POKERBANK_INVITE_CODE", ""),
            # Set to 1 when the site is served over HTTPS (it should be, in production).
            cookie_secure=os.environ.get("POKERBANK_COOKIE_SECURE", "") in ("1", "true", "yes"),
        )
