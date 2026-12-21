"""Turn printed values into typed ones.

Extraction keeps every value exactly as printed (so it can be checked word
for word against the page), and these functions turn it into the typed value
that is stored. Each returns None when the text holds no value of that kind.
"""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal, InvalidOperation

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], start=1)}

_LONG_DATE = re.compile(r"\b([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})\b")
_US_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_WORD_NUMBERS = {w: i for i, w in enumerate(
    ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"])}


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


def parse_amount_or_zero(text: str | None) -> Decimal | None:
    """Like parse_money, but a printed dash means zero (an empty cell in a
    budget table). An empty string is still None."""
    s = (text or "").strip()
    if s in ("-", "\u2013", "\u2014"):
        return Decimal("0")
    return parse_money(s)


def parse_date(text: str | None) -> dt.date | None:
    """'March 3, 2025', '03/03/2025' (US, month first) or '2025-03-03'."""
    s = (text or "").strip()
    try:
        m = _LONG_DATE.search(s)
        if m and m.group(1).lower() in MONTHS:
            return dt.date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2)))
        m = _US_DATE.search(s)
        if m:
            return dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        m = _ISO_DATE.search(s)
        if m:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:      # 02/30/2025
        return None
    return None


def parse_percent(text: str | None) -> Decimal | None:
    """'10%' or '10 percent' -> 10."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:%|percent)", text or "", re.I)
    return Decimal(m.group(1)) if m else None


def parse_int(text: str | None) -> int | None:
    """'+6 days' -> 6, '-3 days' -> -3, '12 months' -> 12, 'seven (7)' -> 7, '0' -> 0."""
    s = (text or "").strip()
    m = re.search(r"([+-]?)\s*(\d[\d,]*)", s)
    if m:
        n = int(m.group(2).replace(",", ""))
        return -n if m.group(1) == "-" else n
    word = s.lower().split()[0] if s else ""
    return _WORD_NUMBERS.get(word)


def parse_quantity(text: str | None) -> Decimal | None:
    """'1,850' -> 1850; '' -> None."""
    s = (text or "").strip().replace(",", "")
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        return None
    return Decimal(s)


def squash(text: str | None) -> str:
    """Whitespace collapsed and typographic quotes and dashes made plain, for
    comparing a quoted span with the page text."""
    s = text or ""
    for a, b in (("\u2019", "'"), ("\u2018", "'"), ("\u201c", '"'), ("\u201d", '"'),
                 ("\u2013", "-"), ("\u2014", "-"), ("\u00a0", " ")):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()


COMPANY_SUFFIXES = {"inc", "llc", "co", "corp", "corporation", "company", "ltd", "lp", "llp", "the", "and"}


def name_key(name: str | None) -> str:
    """A company name reduced for matching: case, punctuation, '&' or 'and'
    and company suffixes ignored. 'TerraFirm Excavation & Grading, Inc.' and
    'Terrafirm Excavation and Grading' give the same key."""
    words = re.findall(r"[a-z0-9]+", (name or "").lower().replace("&", " and "))
    return " ".join(w for w in words if w not in COMPANY_SUFFIXES)
