"""PII redaction at ingestion (DESIGN.md §17).

Redacted text is what gets persisted. A deterministic regex pass (on unless
`REDACT_PII=false`) handles structured secrets and PII, and runs before a write is
queued; in full mode an additional generator pass at commit catches contextual PII
(names, addresses, phone numbers), which the regex pass does not. `REDACT_NAMES=false`
keeps names in that pass, so people stay in the memory graph. Patterns are
deliberately specific so ordinary prose and numbers pass through untouched.
"""

from __future__ import annotations

import re
from typing import Any

from ..config import settings
from ..generation import Generator

# (compiled pattern, placeholder). Order matters: whole blocks and credentials first (an
# e-mail pattern would otherwise eat part of a URL password), then structured PII.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # PEM private keys, including one cut off before its END line.
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # user:password in a URL; the scheme and host stay.
    (
        re.compile(r"""(?<=://)[^\s/?#:@\[\]"'<>]*:[^\s/?#\[\]"'<>]+(?=@)"""),
        "[REDACTED_CREDENTIALS]",
    ),
    # OpenAI (classic, project, service, admin), Anthropic, OpenRouter.
    (
        re.compile(
            r"\bsk-(?:(?:proj|svcacct|admin|or-v1|ant-(?:api|admin|oat)\d{2})-[A-Za-z0-9_-]{16,}"
            r"|[A-Za-z0-9]{16,}\b)"
        ),
        "[REDACTED_KEY]",
    ),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9-]{10,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bAKIA[A-Za-z0-9-]{10,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}"), "[REDACTED_KEY]"),
    (re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bwhsec_[A-Za-z0-9]{24,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{36,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bpypi-AgE[A-Za-z0-9_-]{40,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bhf_[A-Za-z0-9]{30,}"), "[REDACTED_KEY]"),
    # JSON Web Tokens. Anchored to the start of a token run (linear on hostile input).
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
        ),
        "[REDACTED_TOKEN]",
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{12,}\b"), "[REDACTED_TOKEN]"),
    (
        re.compile(r"(?i)(?<=authorization: )basic\s+[A-Za-z0-9+/]{8,}={0,2}"),
        "[REDACTED_TOKEN]",
    ),
    # Anchored to the start of a run of address characters, so a long run with no "@" is
    # scanned once, not once per word in it. Leading punctuation is kept.
    (
        re.compile(r"(?<![\w.+-])([.+-]*)\w[\w.+-]*@[\w-]+\.[\w.-]+\b"),
        r"\1[REDACTED_EMAIL]",
    ),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[REDACTED_SSN]"),
    (re.compile(r"\b(?:\d[ -]?){13,16}\b"), "[REDACTED_CARD]"),
]

# Argument names whose string values are secrets whatever they look like. Matched whole
# (case-insensitive, "-" read as "_"), so `max_tokens` or `token_count` are untouched.
_SECRET_FIELDS = frozenset({
    "access_token", "api_key", "apikey", "auth_token", "authorization", "client_secret",
    "cookie", "passwd", "password", "private_key", "proxy_authorization", "refresh_token",
    "secret", "secret_key", "set_cookie", "token", "x_api_key",
})
_SECRET_PLACEHOLDER = "[REDACTED_SECRET]"
_MAX_DEPTH = 32  # deeper tool arguments are dropped rather than walked

_LLM_SYSTEM = (
    "Redact personal data (names, addresses, phone numbers) from the text by "
    "replacing each with a [REDACTED_PII] placeholder. Return ONLY the redacted "
    "text, preserving everything else verbatim."
)
_LLM_SYSTEM_KEEP_NAMES = (
    "Redact addresses and phone numbers from the text by replacing each with a "
    "[REDACTED_PII] placeholder. Keep names of people and organizations as written. "
    "Return ONLY the redacted text, preserving everything else verbatim."
)


def redact_regex(text: str) -> str:
    """Apply the deterministic structured-PII patterns."""
    for pattern, placeholder in _PATTERNS:
        text = pattern.sub(placeholder, text)
    return text


def redact_value(value: Any, *, secret: bool = False, depth: int = 0) -> Any:
    """A redacted copy of JSON-shaped data (tool arguments): every string and key gets the
    regex pass, and every string under a secret-named field is replaced outright."""
    if isinstance(value, str):
        if secret and value:
            return _SECRET_PLACEHOLDER
        return redact_regex(value)
    if not isinstance(value, (dict, list, tuple)):
        return value
    if depth >= _MAX_DEPTH:
        return "[REDACTED_TOO_DEEP]"
    if isinstance(value, dict):
        return {
            redact_regex(str(key)): redact_value(
                item,
                secret=secret or str(key).lower().replace("-", "_") in _SECRET_FIELDS,
                depth=depth + 1,
            )
            for key, item in value.items()
        }
    return [redact_value(item, secret=secret, depth=depth + 1) for item in value]


# The model pass rewrites the text, so its reply is as long as the input. Long text goes in
# pieces, each with an output budget above its size (a token is rarely under one character,
# and the margin covers placeholders and thinking).
_CHUNK_CHARS = 6000
_OUTPUT_MARGIN = 2048


def _chunks(text: str) -> list[str]:
    """Split into pieces of at most `_CHUNK_CHARS`, preferably after a line break or space.
    Joining them gives back `text`."""
    pieces = []
    while len(text) > _CHUNK_CHARS:
        cut = text.rfind("\n", 0, _CHUNK_CHARS) + 1 or text.rfind(" ", 0, _CHUNK_CHARS) + 1
        cut = cut or _CHUNK_CHARS
        pieces.append(text[:cut])
        text = text[cut:]
    return [*pieces, text]


def _model_pass(text: str, generator: Generator, system: str) -> str:
    body = text.strip()
    if not body:
        return text
    out = generator.complete(body, system=system, max_tokens=len(body) + _OUTPUT_MARGIN)
    if getattr(out, "truncated", False):
        # Storing it would lose the rest; storing the input would keep the names.
        raise RuntimeError("redaction model output was cut off; the text was not stored")
    if not out.strip():
        return text
    start = text.index(body)
    return text[:start] + out.strip() + text[start + len(body):]


def redact(text: str, *, mode: str = "lite", generator: Generator | None = None) -> str:
    """Redact PII. Regex always; full mode adds a generator pass for contextual PII
    (names only while `redact_names` is on)."""
    redacted = redact_regex(text)
    if mode == "full" and generator is not None:
        system = _LLM_SYSTEM if settings.redact_names else _LLM_SYSTEM_KEEP_NAMES
        redacted = "".join(_model_pass(p, generator, system) for p in _chunks(redacted))
    return redacted
