"""Turn printed values into typed ones. Step 3 adds dates and vendor names."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation


def parse_money(text: str | None) -> Decimal | None:
    """'$1,245,000.00' -> 1245000.00; '($47,250.00)' -> -47250.00; '-' -> None."""
    s = (text or "").strip()
    if not re.search(r"\d", s):
        return None
    negative = s.startswith("(") and s.endswith(")") or s.startswith("-")
    try:
        value = Decimal(re.sub(r"[^\d.]", "", s))
    except InvalidOperation:
        return None
    return -value if negative else value
