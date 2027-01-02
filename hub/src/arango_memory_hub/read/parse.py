"""Loads data files from a repository that is not trusted."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable
from typing import Any

import yaml

_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_COMMENTS = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.S)
_TRAILING_COMMA = re.compile(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])')


def _guarded(load: Callable[[str], Any], data: bytes) -> Any:
    try:
        return load(data.decode("utf-8-sig"))
    except (ValueError, yaml.YAMLError, RecursionError, TypeError, AttributeError):
        # PyYAML raises the last two on some malformed keys.
        return None


def load_json(data: bytes) -> Any:
    """JSON, also with the comments and trailing commas of tsconfig files. None if broken."""
    plain = _guarded(json.loads, data)
    if plain is not None:
        return plain

    def relaxed(text: str) -> Any:
        text = _COMMENTS.sub(lambda m: m[1] or " ", text)
        return json.loads(_TRAILING_COMMA.sub(lambda m: m[1] or "", text))

    return _guarded(relaxed, data)


def load_toml(data: bytes) -> dict[str, Any] | None:
    loaded = _guarded(tomllib.loads, data)
    return loaded if isinstance(loaded, dict) else None


def load_yaml(data: bytes) -> list[Any] | None:
    """Every document in the file. None if broken."""
    loaded: list[Any] | None = _guarded(
        lambda text: list(yaml.load_all(text, Loader=_Loader)), data
    )
    return loaded


def mapping(value: Any) -> dict[str, Any]:
    return {k: v for k, v in value.items() if isinstance(k, str)} if isinstance(value, dict) else {}


def strings(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []
