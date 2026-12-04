"""Helpers shared by the LangChain adapter's writers."""

from __future__ import annotations

from langchain_core.messages import BaseMessage

from ..models import is_iso_time


def event_time_of(message: BaseMessage) -> str | None:
    """The message's `additional_kwargs["event_time"]`, validated like `/v1/store`."""
    value = message.additional_kwargs.get("event_time")
    if value is None:
        return None
    if isinstance(value, str) and is_iso_time(value):
        return value
    raise ValueError("event_time must be an ISO 8601 date or date-time")
