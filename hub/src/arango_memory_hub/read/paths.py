"""Route paths, in one form for every framework and client."""

from __future__ import annotations

import re

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")

_REST = (
    re.compile(r"^\{[^{}]*(?::path|\*)[^{}]*\}$"),  # {name:path}, {*name}
    re.compile(r"^<path:[^<>]+>$"),
    re.compile(r"^\[{1,2}\.\.\.[^\[\]]+\]{1,2}$"),  # [...slug], [[...slug]]
    re.compile(r"^(?::\w+)?\*\w*$|^:\w+[*+]$|^\(\.\*\)$"),
)
PARAMETER = re.compile(r"\{[^{}]*\}|<[^<>]+>|\[[^\[\]]+\]|:\w+(?:\([^()]*\))?\??")
# A long mixed segment is more likely a key than a name, so it is not kept.
_KEY_LIKE = re.compile(r"^(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9_:+=-]{24,}$")
_WEBHOOK_LIKE = re.compile(r"^[A-Z0-9]{9,}$|^bot\d+")
MAX_SEGMENTS = 30


def normal(path: str, *, served: bool) -> str | None:
    """`/users/{user_id}/`, `/users/:id` and `/users/<int:id>` all become `/users/{}`."""
    path = re.split(r"[?#]", path, maxsplit=1)[0]
    found = []
    for segment in path.split("/"):
        if not segment:
            continue
        if segment == "{*}" or (served and any(rule.match(segment) for rule in _REST)):
            found.append("{*}")
            break
        if served:
            segment = PARAMETER.sub("{}", segment)
        else:
            segment = re.sub(r"\{[^{}]*\}", "{}", segment)
            if _KEY_LIKE.match(segment) or _WEBHOOK_LIKE.match(segment):
                segment = "{}"
        if segment != "{}" and not re.fullmatch(r"(?:[\w.~!$&'()*+,;=:@%-]|\{\})+", segment):
            return None  # a regular expression, or not a path at all
        found.append("{}" if segment.replace("{}", "") == "" else segment)
    if len(found) > MAX_SEGMENTS or ".." in found:
        return None
    return "/" + "/".join(found)


_GROUP = re.compile(r"\((?:\?P<\w+>)?(?:[^()\\]|\\.)*\)")


def from_regex(pattern: str) -> str | None:
    """A Django `re_path` pattern, when it is simple enough to be read as a path."""
    plain = pattern.removeprefix("^").removesuffix("$").removesuffix("\\Z")
    plain = _GROUP.sub("{}", plain).replace("\\.", ".").replace("\\-", "-").replace("/?", "/")
    return None if re.search(r"[\\^$*+?()|\[\]]", plain) else plain
