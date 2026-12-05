"""Normalisation helpers: numbers, dates, column headers, text for matching."""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Optional

_NUM_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?|[-+]?\.\d+")


def parse_number(text: str | float | int | None) -> Optional[Decimal]:
    """Parse '18,50,000.00', '1,200', 'INR 85,000', '< 10' -> Decimal. Returns None if no number."""
    if text is None:
        return None
    if isinstance(text, (int, float, Decimal)):
        try:
            return Decimal(str(text))
        except InvalidOperation:
            return None
    m = _NUM_RE.search(str(text).replace("−", "-"))
    if not m:
        return None
    try:
        return Decimal(m.group(0).replace(",", ""))
    except InvalidOperation:
        return None


_DATE_FORMATS = ["%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%d/%m/%y"]


def parse_date(text: str | None) -> Optional[date]:
    """Day-first parsing (Indian convention) for ambiguous numeric dates."""
    if not text:
        return None
    if isinstance(text, (datetime,)):
        return text.date()
    if isinstance(text, date):
        return text
    s = str(text).strip()
    m = re.search(r"\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{1,2} [A-Za-z]{3,9} \d{4}|[A-Za-z]{3,9} \d{1,2}, \d{4}", s)
    if m:
        s = m.group(0)
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def norm_id(text: str | None) -> str:
    """Normalise identifiers: 'INV-KPS-2026-0931' == 'inv kps 2026 0931'."""
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


# Canonical column names for line-item tables. Order matters: first match wins.
COLUMN_SYNONYMS: list[tuple[str, list[str]]] = [
    ("sl", ["sl", "s.no", "sno", "sr", "sr.no", "no.", "#", "line", "item no"]),
    ("code", ["item code", "part no", "part number", "code", "sku", "material code", "product code", "model"]),
    ("description", ["description", "item", "particulars", "material", "product", "goods"]),
    ("unit", ["unit", "uom", "u.o.m", "units"]),
    ("qty", ["qty delivered", "qty supplied", "quantity delivered", "qty received", "qty", "quantity", "delivered"]),
    ("rate", ["rate", "unit price", "price", "unit rate", "rate per unit"]),
    ("amount", ["amount", "total", "line total", "value", "net amount"]),
]

SPEC_COLUMN_SYNONYMS: list[tuple[str, list[str]]] = [
    ("ref", ["ref", "clause", "sl", "s.no", "#"]),
    ("parameter", ["parameter", "characteristic", "attribute", "property", "description", "item"]),
    ("requirement", ["requirement", "required value", "specified", "specification", "criteria"]),
    ("value", ["value", "data", "rating", "offered", "supplier value", "typical"]),
]


def map_columns(header: list[str], synonyms=COLUMN_SYNONYMS) -> dict[int, str]:
    """Map header cell index -> canonical name. Longest synonym match wins per cell."""
    mapping: dict[int, str] = {}
    used: set[str] = set()
    for idx, raw in enumerate(header):
        h = clean(raw).lower()
        if not h:
            continue
        best: tuple[int, str] | None = None
        for canon, syns in synonyms:
            if canon in used:
                continue
            for s in syns:
                if h == s or h.startswith(s + " ") or h.startswith(s + "(") or h.startswith(s + ".") or (len(s) > 3 and s in h):
                    if best is None or len(s) > best[0]:
                        best = (len(s), canon)
        if best:
            mapping[idx] = best[1]
            used.add(best[1])
    return mapping


CHARGE_WORDS = ["freight", "transport", "handling", "packing", "packaging", "insurance", "loading", "unloading",
                "installation", "commissioning", "testing", "delivery charge", "courier", "cartage", "surcharge"]


def charge_keyword(description: str) -> Optional[str]:
    d = description.lower()
    for w in CHARGE_WORDS:
        if w in d:
            return w
    return None


ABBREVIATIONS = {
    r"\bpf\b": "power factor",
    r"\bthdi\b": "input current thd",
    r"\bthd\b": "thd",
    r"\bonline\b": "double conversion",
    r"\bautonomy\b": "backup time",
    r"\bwithstand\b": "rating",
    r"\bsound pressure\b": "noise",
    r"\bacoustic noise\b": "noise",
    r"\bip\b": "degree of protection",
    r"\bdeg\b": "",
}


def norm_param(name: str) -> str:
    s = clean(name).lower()
    s = re.sub(r"\(.*?\)", " ", s)
    s = s.replace("/", " ").replace(",", " ").replace("-", " ")
    for pat, rep in ABBREVIATIONS.items():
        s = re.sub(pat, rep, s)
    s = re.sub(r"\b(and|the|of|at|in|mode|level|nominal|typical|overall|rated)\b", " ", s)
    return clean(s)


def fmt_inr(x, symbol: str = "₹", decimals: int = 0) -> str:
    """Indian digit grouping: 12278844 -> ₹1,22,78,844"""
    if x is None:
        return "-"
    neg = float(x) < 0
    s = f"{abs(float(x)):.{decimals}f}"
    whole, _, frac = s.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return ("-" if neg else "") + symbol + whole + ("." + frac if decimals else "")
