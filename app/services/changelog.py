"""Before/after change lists for the audit trail.

The activity log is only useful if an entry answers "what exactly changed?".
These helpers turn two field snapshots into a compact, display-ready list that
is stored on ``AuditLog.meta["changes"]`` and summarised on the entry itself.
"""

from __future__ import annotations

import json
from typing import Any

# ``AuditLog.summary`` is String(240); leave a little room for the "(+n more)".
SUMMARY_LIMIT = 232


def snapshot_field(label: str, value: Any, display: str | None = None) -> dict:
    """One entry of a snapshot: the raw value (for equality) and its label."""
    return {"label": label, "value": value, "display": display if display is not None else _default_display(value)}


def _default_display(value: Any) -> str:
    if value is None:
        return "None"
    if isinstance(value, bool):
        return "On" if value else "Off"
    if isinstance(value, dict):
        return _compact_json(value)
    if isinstance(value, float):
        return f"{value:g}"
    text = str(value)
    return text if text.strip() else "(empty)"


def _compact_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True) or "{}"
    except (TypeError, ValueError):
        return str(value)


def diff(before: dict[str, dict], after: dict[str, dict]) -> list[dict]:
    """Compare two snapshots and return the fields whose raw value changed."""
    changes: list[dict] = []
    for field, current in after.items():
        previous = before.get(field)
        if previous is None:
            continue
        if previous["value"] == current["value"]:
            continue
        changes.append({
            "field": field,
            "label": current["label"],
            "before": previous["display"],
            "after": current["display"],
            "before_raw": _jsonable(previous["value"]),
            "after_raw": _jsonable(current["value"]),
        })
    return changes


def _jsonable(value: Any) -> Any:
    """SQL round trips JSON, so hand it only JSON-native values."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return str(value)


def summarize(changes: list[dict], *, prefix: str = "", limit: int = SUMMARY_LIMIT) -> str:
    """`Updated Drill — Selling price $120.00 → $99.00, On hand 5 → 4`.

    Change lists longer than the column allow are cut at the last whole entry
    and counted, so a summary never ends mid-value.
    """
    if not prefix:
        prefix = ""
    if not changes:
        return prefix or "No changes"

    head = prefix
    parts: list[str] = []
    used = len(head)
    for change in changes:
        part = f"{change['label']} {change['before']} → {change['after']}"
        extra = len(part) + (2 if parts else 0)
        if used + extra > limit:
            break
        parts.append(part)
        used += extra
    omitted = len(changes) - len(parts)
    text = " — ".join(filter(None, [head, ", ".join(parts)])) if parts else head
    if omitted > 0:
        text = f"{text} (+{omitted} more)"
    return text[:240]
