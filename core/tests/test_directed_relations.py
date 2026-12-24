"""Relation types a deployment adds to the base four: directed, one edge per type."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from arango.database import StandardDatabase
from pydantic import ValidationError

from arango_memory.config import Settings
from arango_memory.embedding import get_embedder
from arango_memory.generation import FakeGenerator
from arango_memory.graph_api import tenant_graph
from arango_memory.ingest.entities import GraphMemory, write_entities, write_entities_many
from arango_memory.ingest.extract import (
    RELATION_LABELS,
    ExtractedEntity,
    ExtractedRelation,
    HaikuExtractor,
    coerce_relation,
)
from arango_memory.lifecycle.short_forms import merge_short_forms

_LABELS = ("customer_of", "sued", "owns", *RELATION_LABELS)
_Rel = tuple[str, str, str]


class _Scripted:
    """The two-word names in the text, and the relations scripted for it."""

    name = "scripted"
    io_bound = False

    def __init__(self, relations: dict[str, list[_Rel]]) -> None:
        self._relations = relations
        self._names = {n for rels in relations.values() for a, b, _ in rels for n in (a, b)}

    def extract(self, text: str) -> list[ExtractedEntity]:
        return [ExtractedEntity(n, "Organization") for n in sorted(self._names) if n in text]

    def extract_relations(
        self, text: str, entities: Sequence[ExtractedEntity]
    ) -> list[ExtractedRelation]:
        return [ExtractedRelation(*r) for r in self._relations.get(text, [])]


def _write(db: StandardDatabase, tenant: str, turns: dict[str, list[_Rel]], batch: bool) -> None:
    extractor = _Scripted(turns)
    embedder = get_embedder()
    if batch:
        memories = [GraphMemory(f"m{i}", f"e{i}", text) for i, text in enumerate(turns)]
        write_entities_many(db, memories, tenant_id=tenant, agent_id="a",
                            extractor=extractor, embedder=embedder)
        return
    for i, text in enumerate(turns):
        write_entities(db, memory_key=f"m{i}", episode_key=f"e{i}", content=text,
                       tenant_id=tenant, agent_id="a", extractor=extractor, embedder=embedder)


def _relations(db: StandardDatabase, tenant: str) -> dict[_Rel, int]:
    graph = tenant_graph(db, tenant_id=tenant)
    names = {n["id"]: n["name"] for n in graph["nodes"]}
    return {(names[e["source"]], names[e["target"]], e["relationship"]): e["corroboration"]
            for e in graph["edges"]}


@pytest.mark.parametrize("batch", [False, True])
def test_each_type_keeps_its_direction_and_its_own_edge(db: StandardDatabase, batch: bool) -> None:
    v, n = "Vertex Foods", "Northwind Robotics"
    _write(db, "t", {
        f"{v} buys from {n}": [(v, n, "customer_of")],
        f"{v} still buys from {n}": [(v, n, "customer_of")],
        f"{v} took {n} to court": [(v, n, "sued")],
        f"{n} sued {v} back": [(n, v, "sued")],
    }, batch)
    assert _relations(db, "t") == {
        (v, n, "customer_of"): 2, (v, n, "sued"): 1, (n, v, "sued"): 1}


@pytest.mark.parametrize("batch", [False, True])
def test_a_later_mention_together_does_not_replace_the_type(
    db: StandardDatabase, batch: bool
) -> None:
    r, o = "Ridgeline Ventures", "Orion Retail"
    _write(db, "t", {f"{r} owns {o}": [(r, o, "owns")], f"{r} and {o} met": []}, batch)
    found = _relations(db, "t")
    assert found[(r, o, "owns")] == 1
    assert sorted(rel for _, _, rel in found) == ["associated_with", "owns"]


@pytest.mark.parametrize("batch", [False, True])
def test_base_types_still_share_one_edge(db: StandardDatabase, batch: bool) -> None:
    a, b = "Acme Foods", "Globex Retail"
    _write(db, "t", {f"{a} {b} 1": [(a, b, "caused_by")], f"{a} {b} 2": [(b, a, "subtopic_of")]},
           batch)
    assert list(_relations(db, "t").values()) == [2]


def test_merging_a_short_name_keeps_type_and_direction(db: StandardDatabase) -> None:
    r, o = "Ridgeline Ventures", "Orion Retail"
    _write(db, "t", {
        f"{o} is owned by {r}": [(r, o, "owns")],
        f"Ridgeline owns {o}": [("Ridgeline", o, "owns")],
        f"{o} sued Ridgeline": [(o, "Ridgeline", "sued")],
    }, False)
    assert merge_short_forms(db, tenant_id="t") == 1
    found = {k: c for k, c in _relations(db, "t").items() if k[2] != "associated_with"}
    assert found == {(r, o, "owns"): 2, (o, r, "sued"): 1}


def test_only_configured_types_are_kept() -> None:
    assert coerce_relation("Customer Of", _LABELS) == "customer_of"
    assert coerce_relation("customer_of") == "associated_with"
    assert coerce_relation("befriended", _LABELS) == "associated_with"


def test_haiku_is_told_the_direction_only_when_types_are_added() -> None:
    systems: list[str] = []

    def handler(prompt: str, system: str | None) -> str:
        systems.append(system or "")
        return ('{"entities": [{"name": "A"}, {"name": "B"}], "relations": '
                '[{"source": "A", "target": "B", "relationship": "owns"}]}')

    added = HaikuExtractor(generator=FakeGenerator(handler), relation_labels=_LABELS)
    assert added.extract_relations("x", []) == [ExtractedRelation("A", "B", "owns")]
    base = HaikuExtractor(generator=FakeGenerator(handler))
    assert base.extract_relations("x", []) == [ExtractedRelation("A", "B", "associated_with")]
    assert "source A and target B" in systems[0] and "source A" not in systems[1]


def test_relation_labels_come_from_the_environment(monkeypatch: Any) -> None:
    monkeypatch.setenv("RELATION_LABELS", '["owns","associated_with"]')
    assert Settings().relation_labels == ("owns", "associated_with")
    monkeypatch.setenv("RELATION_LABELS", '["Owns it!"]')
    with pytest.raises(ValidationError):
        Settings()
