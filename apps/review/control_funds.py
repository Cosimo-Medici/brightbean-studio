"""Presentation of the optional fund sales section from the Mac's control snapshot."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

EVENTS = {
    "fund_launch": "Fundraising",
    "finance_hiring": "Finance hiring",
    "investor_expansion": "New investors",
    "executive_change": "Leadership change",
    "ai_adoption": "AI adoption",
    "admin_review": "Fund administration",
}
COLUMNS = (
    ("firms", "Firms"),
    ("repliedFirms", "Replied"),
    ("positiveFirms", "Positive"),
    ("bookedFirms", "Booked"),
    ("bookedCalls", "Bookings"),
    ("heldFirms", "Attended"),
    ("heldCalls", "Held calls"),
    ("paidFirms", "Paid"),
    ("pastAttendanceUnknown", "Attendance unknown"),
)


def _number(value):
    return value if type(value) is int and value >= 0 else None


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _fact(raw):
    if not isinstance(raw, dict):
        return None
    link = _text(raw.get("url"))
    try:
        parsed = urlsplit(link)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return None
        if any(c.isspace() or ord(c) < 32 or c == "\\" for c in link):
            return None
        _ = parsed.port
    except ValueError:
        return None
    change = _text(raw.get("change")).lstrip("*• ")
    if not change:
        return None
    return {"change": change, "timing": _text(raw.get("timing")) or "Source", "url": link}


def _cards(rows):
    cards = []
    for row in rows if isinstance(rows, list) else []:
        first = _fact(row)
        if not first or not all(_text(row.get(key)) for key in ("firm", "name", "title", "callQuestion")):
            continue
        firm = row["firm"].strip()
        if firm.isupper():
            firm = re.sub(
                r"\b(Llc|Lp|Llp|Reit|Usa|[A-Z][a-z]{1,2})\b",
                lambda m: m[0].upper() if m[0] not in {"The", "Of", "And", "Inc", "Co", "Ltd"} else m[0],
                firm.title(),
            )
        cards.append(
            {
                "firm": firm,
                "label": EVENTS.get(_text(row.get("kind")), "Fund activity"),
                "facts": [fact for fact in (first, _fact(row.get("related"))) if fact],
                **{
                    key: _text(row.get(key))
                    for key in (
                        "name",
                        "title",
                        "contactStatus",
                        "relevance",
                        "callQuestion",
                        "preparation",
                        "nextStep",
                    )
                },
            }
        )
        if len(cards) == 5:
            break
    return cards


def _row(counts, label, dimension, rates):
    total = _number(counts.get("firms"))
    values = []
    for key, _ in COLUMNS:
        n = _number(counts.get(key))
        value = f"{n:,}" if n is not None else "—"
        if rates and key.endswith("Firms") and total and n is not None:
            value += f" ({n / total:.0%})"
        values.append(value)
    return {"label": label, "dimension": dimension, "values": values}


def _table(group, days=None):
    counts = group.get("counts")
    if not isinstance(counts, dict) or _number(counts.get("firms")) is None:
        return None
    rows = [_row(counts, "All firms", "", bool(days))]
    cohorts = group.get("cohorts")
    for c in cohorts if isinstance(cohorts, list) else []:
        if isinstance(c, dict) and _number(c.get("firms")):
            rows.append(_row(c, _text(c.get("label")), _text(c.get("dimension")), bool(days)))
    return {"days": days, "total": counts["firms"], "rows": rows, "immature": _number(group.get("immatureFirms"))}


def present(raw):
    """Keep other Control sections usable when an older or unavailable Mac has no fund data."""
    if not isinstance(raw, dict):
        return None
    if raw.get("error"):
        return {"error": True}
    results = raw.get("results")
    results = results if isinstance(results, dict) else {}
    watch = raw.get("watch")
    coverage = results.get("coverage")
    tables = [_table(results)]
    windows = results.get("windows")
    for w in windows if isinstance(windows, list) else []:
        if isinstance(w, dict) and w.get("days") in (7, 30, 90):
            tables.append(_table(w, w["days"]))
    return {
        "brief": _cards(raw.get("brief")),
        "watch": {k: _number(watch.get(k)) for k in ("activeEvents", "activeFirms", "checkedSites", "successfulSites")}
        if isinstance(watch, dict)
        else {},
        "coverage": {k: _number(v) for k, v in coverage.items()} if isinstance(coverage, dict) else {},
        "headers": [heading for _, heading in COLUMNS],
        "tables": [t for t in tables if t],
        "counts": results["counts"] if tables[0] else None,
        "mature": any(t and t["total"] for t in tables[1:]),
    }
