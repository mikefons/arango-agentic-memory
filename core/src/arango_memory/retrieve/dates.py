"""The date span a question points at ("four weeks ago", "last Saturday"), as a window of days.

Lexical and vector search match what a question says, not when: "what did I buy four weeks
ago?" shares no words with the turn that recorded the purchase, so that turn can rank nowhere
near the top. Turning the phrase into a window lets retrieval look at that span directly.
A question that asks for the span ("how many weeks ago...") names no date and gets no window.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

_WORDS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "a couple of": 2, "a few": 3,
}
_NUM = r"(\d{1,3}|a couple of|a few|" + "|".join(w for w in _WORDS if " " not in w) + r")"
_AGO = re.compile(r"\b" + _NUM + r"\s+(day|week|month|year)s?\s+ago\b", re.I)
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_LAST_DAY = re.compile(r"\b(?:last|this past|past)\s+(" + "|".join(_WEEKDAYS) + r")\b", re.I)
_LAST_SPAN = re.compile(r"\b(?:last|this past|past)\s+(weekend|week|month)\b", re.I)
_YESTERDAY = re.compile(r"\byesterday\b", re.I)

# Days of slack either side of a named span: people round ("a month ago" for 5 weeks), and a
# memory carries the date it was said, which can trail the event by a day or two.
_UNIT_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}


def _slack(unit: str, n: int) -> int:
    return {"day": max(2, n // 5), "week": 3 + n, "month": 7 + 3 * n, "year": 30 + 30 * n}[unit]


def _days_back(text: str, ref: datetime) -> tuple[int, int] | None:
    """(nearest, farthest) days before `ref` that the question points at, or None."""
    if m := _AGO.search(text):
        word, unit = m.group(1).lower(), m.group(2).lower()
        n = int(word) if word.isdigit() else _WORDS[word]
        centre, slack = n * _UNIT_DAYS[unit], _slack(unit, n)
        return max(0, centre - slack), centre + slack
    if m := _LAST_DAY.search(text):
        back = (ref.weekday() - _WEEKDAYS.index(m.group(1).lower())) % 7 or 7
        return max(0, back - 2), back + 2
    if m := _LAST_SPAN.search(text):
        return {"weekend": (0, 9), "week": (0, 11), "month": (0, 45)}[m.group(1).lower()]
    if _YESTERDAY.search(text):
        return 0, 2
    return None


def date_window(text: str, ref: datetime) -> tuple[str, str] | None:
    """ISO dates `[start, end)` covering the span `text` names relative to `ref`, or None."""
    span = _days_back(text, ref)
    if span is None:
        return None
    nearest, farthest = span
    start = (ref - timedelta(days=farthest)).date()
    end = (ref - timedelta(days=nearest)).date() + timedelta(days=1)
    return start.isoformat(), end.isoformat()
