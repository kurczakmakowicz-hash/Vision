"""Money is stored as an integer number of minor units (cents / grosze).

Never floats: 0.1 + 0.2 != 0.3, and that is not a bug you want in a bank.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

# One million in major units. A sanity cap, not a business rule.
MAX_AMOUNT = 1_000_000_00

_AMOUNT_RE = re.compile(r"^\d{1,9}([.,]\d{1,2})?$")


class MoneyError(ValueError):
    pass


def parse_amount(text: str, *, allow_zero: bool = False) -> int:
    """Parse what a person typed ("50", "50.5", "50,50") into minor units."""
    cleaned = (text or "").strip().replace(" ", "")
    if not cleaned:
        raise MoneyError("Enter an amount.")
    if not _AMOUNT_RE.match(cleaned):
        raise MoneyError("Enter an amount like 50 or 50.50.")
    try:
        value = Decimal(cleaned.replace(",", "."))
    except InvalidOperation as exc:  # pragma: no cover - the regex already guards this
        raise MoneyError("Enter an amount like 50 or 50.50.") from exc
    minor = int(value * 100)
    if minor == 0 and not allow_zero:
        raise MoneyError("The amount must be more than zero.")
    if minor > MAX_AMOUNT:
        raise MoneyError("That amount is too large.")
    return minor


def format_amount(minor: int) -> str:
    """1050 -> '10.50', -1050 -> '-10.50'."""
    sign = "-" if minor < 0 else ""
    whole, frac = divmod(abs(int(minor)), 100)
    return f"{sign}{whole:,}.{frac:02d}".replace(",", " ")


def format_signed(minor: int) -> str:
    """Like format_amount, with an explicit + for credits."""
    return ("+" if minor > 0 else "") + format_amount(minor)
