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
    open_signup: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_path=os.environ.get("POKERBANK_DB", "pokerbank.db"),
            currency=os.environ.get("POKERBANK_CURRENCY", "PLN"),
            # A code that lets someone register without a game link (and that the
            # very first account, the banker, must know). Optional.
            invite_code=os.environ.get("POKERBANK_INVITE_CODE", ""),
            # Set to 1 when the site is served over HTTPS (it should be, in production).
            cookie_secure=os.environ.get("POKERBANK_COOKIE_SECURE", "") in ("1", "true", "yes"),
            # By default the only way in is a game link from a host (or the invite
            # code). Set to 1 to let anyone who finds the site create an account.
            open_signup=os.environ.get("POKERBANK_OPEN_SIGNUP", "") in ("1", "true", "yes"),
        )
