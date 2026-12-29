"""Indian-rupee formatting for prices shown in the API, assistant and dashboard."""

from __future__ import annotations

import math

CRORE = 10_000_000
LAKH = 100_000


def _indian_group(n: int) -> str:
    s = str(abs(n))
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join([*parts, tail])


def inr(value: float | int | None, compact: bool = True) -> str:
    """Format a rupee amount, e.g. 1200000 -> '₹12 L', 22700000 -> '₹2.27 Cr'.

    Large values use lakh/crore because that is how fab costs are read in India.
    """
    if value is None:
        return "–"
    v = float(value)
    if not math.isfinite(v):
        return "–"
    sign = "-" if v < 0 else ""
    amount = abs(v)
    if compact and amount >= CRORE:
        text = f"{amount / CRORE:.2f}".rstrip("0").rstrip(".") + " Cr"
    elif compact and amount >= LAKH:
        text = f"{amount / LAKH:.2f}".rstrip("0").rstrip(".") + " L"
    else:
        text = _indian_group(round(amount))
    return f"{sign}₹{text}"
