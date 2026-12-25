"""Figures in text: find them, normalise them, compare them.

The answer check (verify.py) needs to know which figures an answer states and
whether each one is printed in a source the answer cites. A figure is one of:

  money    $1,400,325.00, $1,400,325, ($47,250.00), -$47,250.00
  percent  10%, 5.5 percent
  date     April 18, 2025, Apr 18, 2025, 04/18/2025, 2025-04-18
  days     7 calendar days, 12 days, 30-day

Each becomes a (kind, canonical) pair, so "$2,500" and "$2,500.00" match and
"04/18/2025" matches "April 18, 2025". Money is compared without its sign: a
credit is written "($47,250.00)" in the documents and "-$47,250.00" or "a
credit of $47,250.00" in prose. Plain counts ("3 change orders"), years and
document numbers are not figures.
"""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal, InvalidOperation

_MONTHS = {}
for _i, _m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                         "september", "october", "november", "december"], start=1):
    _MONTHS[_m] = _i
    _MONTHS[_m[:3]] = _i
_MONTHS["sept"] = 9

_MONEY = re.compile(r"\(?-?\$\s?-?\(?\d[\d,]*(?:\.\d+)?\)?")
_PERCENT = re.compile(r"\b(\d+(?:\.\d+)?)\s?(?:%|percent\b)")
_LONG_DATE = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b")
_US_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DAYS = re.compile(r"\b(\d{1,4})(?:\s|-)(?:(?:calendar|working|business)\s)?days?\b", re.I)

Figure = tuple[str, str]


def money_key(value) -> str:
    """A Decimal, int or float amount as its canonical form."""
    return f"{abs(Decimal(str(value))).quantize(Decimal('0.01'))}"


def date_key(value: dt.date) -> str:
    return value.isoformat()


def figures_in(text: str | None) -> set[Figure]:
    out: set[Figure] = set()
    s = text or ""
    for m in _MONEY.finditer(s):
        digits = re.sub(r"[^\d.]", "", m.group(0))
        try:
            out.add(("money", money_key(Decimal(digits))))
        except InvalidOperation:
            pass
    for m in _PERCENT.finditer(s):
        out.add(("percent", _plain(Decimal(m.group(1)))))
    for m in _LONG_DATE.finditer(s):
        month = _MONTHS.get(m.group(1).lower())
        if month:
            d = _date(int(m.group(3)), month, int(m.group(2)))
            if d:
                out.add(("date", date_key(d)))
    for m in _US_DATE.finditer(s):
        d = _date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        if d:
            out.add(("date", date_key(d)))
    for m in _ISO_DATE.finditer(s):
        d = _date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d:
            out.add(("date", date_key(d)))
    for m in _DAYS.finditer(s):
        out.add(("days", str(int(m.group(1)))))
    return out


def figures_of_value(value) -> set[Figure]:
    """The figures a typed tool value stands for (what a source can back)."""
    if value is None or isinstance(value, bool):
        return set()
    if isinstance(value, dt.date):
        return {("date", date_key(value))}
    if isinstance(value, Decimal) or isinstance(value, float):
        return {("money", money_key(value)), ("percent", _plain(Decimal(str(value))))}
    if isinstance(value, int):
        return {("days", str(value)), ("percent", str(value)), ("money", money_key(value))}
    return figures_in(str(value))


def format_money(value) -> str | None:
    if value is None:
        return None
    v = Decimal(str(value)).quantize(Decimal("0.01"))
    s = f"${abs(v):,.2f}"
    return f"-{s}" if v < 0 else s


def format_date(value: dt.date | None) -> str | None:
    return f"{value:%B} {value.day}, {value.year}" if value else None


def _plain(d: Decimal) -> str:
    s = format(d.normalize(), "f")
    return s


def _date(y: int, m: int, d: int) -> dt.date | None:
    try:
        return dt.date(y, m, d)
    except ValueError:
        return None
