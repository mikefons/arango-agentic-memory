"""Internal record models and helpers shared across the pipeline.

Step 0 covers the minimal walking-skeleton records: episodes (WORM provenance)
and memories (episodic). Entities and edges are added in later steps.
See DESIGN.md §5.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime

# YYYY-MM-DD, optionally a time and a UTC offset
_ISO_TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})?)?", re.ASCII
)


def is_iso_time(value: str) -> bool:
    """True for an ISO 8601 date or date-time. `event_time` is written into retrieved
    context, so nothing but a date may pass."""
    if not _ISO_TIME.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


# LongMemEval: `2023/05/20 (Sat) 09:28` (weekday and time optional).
_SLASH_TIME = re.compile(
    r"(\d{4})/(\d{1,2})/(\d{1,2})(?:\s*\(\w{3}\))?(?:\s+(\d{1,2}):(\d{2}))?", re.ASCII
)
# LoCoMo: `1:56 pm on 8 May, 2023`.
_SPOKEN_TIME = re.compile(
    r"(\d{1,2}):(\d{2})\s*([ap]m)\s+on\s+(\d{1,2})\s+([A-Za-z]+),?\s+(\d{4})", re.I
)
_MONTHS = {m: i for i, m in enumerate(
    ("january", "february", "march", "april", "may", "june", "july", "august", "september",
     "october", "november", "december"), start=1)}
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def normalize_event_time(value: str | None) -> str | None:
    """An `event_time` as ISO 8601, so every stored time sorts and range-filters the same way.
    ISO passes through unchanged; the LongMemEval and LoCoMo formats are converted (to a
    date-time without offset: they carry none). Raises ValueError on anything else."""
    if value is None or not value.strip():
        return None
    value = value.strip()
    if is_iso_time(value):
        return value
    if m := _SLASH_TIME.fullmatch(value):
        y, mo, d, h, mi = m.groups()
        when = datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0))
        return when.isoformat() if h else when.date().isoformat()
    if m := _SPOKEN_TIME.fullmatch(value):
        h, mi, ampm, d, month, y = m.groups()
        if month.lower() in _MONTHS:
            hour = int(h) % 12 + (12 if ampm.lower() == "pm" else 0)
            return datetime(int(y), _MONTHS[month.lower()], int(d), hour, int(mi)).isoformat()
    raise ValueError(f"unrecognized event_time {value!r}; use an ISO 8601 date or date-time")


def display_event_time(value: str) -> str:
    """How a stored `event_time` reads in retrieved context: `2023-05-20 (Sat) 09:28`. The
    weekday is spelled out because answering models compute it poorly. A value that isn't
    ISO (written before times were normalized) is shown as stored."""
    if not is_iso_time(value):
        return value
    when = datetime.fromisoformat(value)
    day = f"{when.date().isoformat()} ({_WEEKDAYS[when.weekday()]})"
    return f"{day} {when:%H:%M}" if len(value) > 10 else day


def utcnow_iso() -> str:
    """ISO-8601 UTC timestamp."""
    return datetime.now(UTC).isoformat()


def idempotency_key(
    *, tenant_id: str, agent_id: str, session_id: str | None, content: str, turn_index: int
) -> str:
    """Deterministic key so retries/re-runs cannot duplicate a record (DESIGN.md §5).

    Used as the document `_key` for episodes/memories, making inserts naturally
    idempotent via overwrite_mode="ignore".
    """
    raw = f"{tenant_id}\x1f{agent_id}\x1f{session_id or ''}\x1f{turn_index}\x1f{content}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
