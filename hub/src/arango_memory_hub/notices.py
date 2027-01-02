"""Who is told when a route changes in a way that can break its callers.

Only links that a team stated count. What the scanner found never warns on its own.
"""

from __future__ import annotations

from .facts import Fact
from .link import Evidence, LinkedMap, Ref, covers


class Notice(Fact):
    source: Ref  # the component whose people are told
    target: Ref
    route: str
    seen: list[Evidence]  # calls to this route
    maybe: list[Evidence]  # calls that may be to this route

    def text(self, name: str) -> str:
        for places, words in (
            (self.seen, "a call to this route was seen at"),
            (self.maybe, "a call that may be to this route was seen at"),
        ):
            if places:
                return f"{name} calls this service; {words} {places[0].path}:{places[0].line or 1}"
        return (
            f"{name} calls this service; no call to this route was seen, "
            "which does not prove there is none"
        )


def notices(found: LinkedMap, target: Ref, method: str | None, path: str) -> list[Notice]:
    """One for each component that states a link to `target`. `path` is as in `Serve.path`."""
    result = []
    for stated in found.stated:
        if stated.target != target:
            continue
        if stated.routes and not any(covers(r, method, path) for r in stated.routes):
            continue
        seen, maybe = [], []
        for item in found.links:
            if (item.kind, item.source, item.target) != ("calls", stated.source, target):
                continue
            called, _, where = item.through.partition(" ")
            if where != path:
                continue
            # A call whose method is not known is linked to only one of the path's routes.
            if item.certainty == "candidate":
                maybe += item.places
            elif method is None or called in (method, "ANY"):
                seen += item.places
        result.append(
            Notice(
                source=stated.source, target=target, route=f"{method or 'ANY'} {path}",
                seen=seen, maybe=maybe,
            )
        )  # fmt: skip
    return result
