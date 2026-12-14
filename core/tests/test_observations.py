"""Observations: beliefs drawn from several memories, linked to their evidence (DESIGN.md §13)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable

import pytest
from arango.database import StandardDatabase

from arango_memory.config import settings
from arango_memory.generation import FakeGenerator
from arango_memory.ingest.store import store
from arango_memory.lifecycle.dream import run_dream_state
from arango_memory.lifecycle.observations import _parse, run_observations
from arango_memory.retrieve.search import force_view_sync, retrieve
from arango_memory.security.forget import forget_memories

NO_ENTITIES = 10_000  # mention threshold no entity reaches: only the user subject


def _put(db: StandardDatabase, t: str, text: str, when: str, agent: str = "a") -> str:
    return store(db, content=text, tenant_id=t, agent_id=agent, event_time=when).memory_ids[0]


def _reply(*items: dict) -> str:
    return json.dumps({"observations": list(items)})


def _gen(handler: Callable[[str], str]) -> tuple[FakeGenerator, list[str]]:
    prompts: list[str] = []

    def wrapped(prompt: str, system: str | None) -> str:
        prompts.append(prompt)
        return handler(prompt)

    return FakeGenerator(handler=wrapped), prompts


def _observations(db: StandardDatabase, t: str, *, live: bool = True) -> list[dict]:
    query = """
    FOR o IN memories
      FILTER o.tenant_id == @t AND o.kind == "observation"
         AND (!@live OR o.invalid_at == null)
      SORT o.created_at
      RETURN o
    """
    return list(db.aql.execute(query, bind_vars={"t": t, "live": live}))


def test_parse_keeps_only_cited_valid_items() -> None:
    reply = "Here you go:\n" + _reply(
        {"text": "the user likes jazz", "evidence": [1, 2], "replaces": None},
        {"text": "no evidence", "evidence": []},
        {"text": "out of range", "evidence": [9]},
        {"text": "bool is not a number", "evidence": [True]},
        {"text": "  ", "evidence": [1]},
        {"text": "refines", "evidence": [2, 2], "replaces": "O1"},
        {"text": "bad label", "evidence": [1], "replaces": "O7"},
    )
    items = _parse(reply, n_memories=2, n_current=1)
    assert items is not None
    assert [(i.text, i.evidence, i.replaces) for i in items] == [
        ("the user likes jazz", [1, 2], None),
        ("refines", [2], "O1"),
        ("bad label", [1], None),
    ]
    assert _parse("no json here", 2, 0) is None
    assert _parse('{"observations": "nope"}', 2, 0) is None
    assert _parse('{"observations": [', 2, 0) is None


def test_writes_a_linked_observation_and_is_incremental(db: StandardDatabase) -> None:
    t = "t_obs1"
    first = _put(db, t, "my first concert this year was jazz", "2023-03-01")
    second = _put(db, t, "went to my second concert, a rock show", "2023-05-07")
    gen, prompts = _gen(lambda p: _reply(
        {"text": "the user went to 2 concerts in 2023", "evidence": [1, 2], "replaces": None}))

    result = run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)

    assert (result.subjects, result.calls, result.written) == (1, 1, 1)
    assert "1. [2023-03-01 (Wed)] my first concert" in prompts[0]
    [obs] = _observations(db, t)
    assert obs["type"] == "semantic" and obs["subject"] == "user" and obs["agent_id"] == "a"
    assert obs["evidence"] == [first, second] and obs["proof_count"] == 2
    assert (obs["evidence_from"], obs["evidence_to"], obs["event_time"]) == (
        "2023-03-01", "2023-05-07", "2023-05-07")
    edges = {e["_to"] for e in db.collection("evidence").all()
             if e["_from"] == f"memories/{obs['_key']}"}
    assert edges == {f"memories/{first}", f"memories/{second}"}

    again = run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    assert again.calls == 0 and len(prompts) == 1  # nothing new to read; not fed its own output


def test_refinement_replaces_and_inherits_evidence(db: StandardDatabase) -> None:
    t = "t_obs2"
    old_ev = _put(db, t, "my favourite drink is tea", "2023-01-10")
    gen, _ = _gen(lambda p: _reply({"text": "the user prefers tea", "evidence": [1]}))
    run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    [before] = _observations(db, t)

    new_ev = _put(db, t, "i switched my morning drink to coffee", "2023-06-02")
    gen, prompts = _gen(lambda p: _reply({
        "text": "the user preferred tea until June 2023, then switched to coffee",
        "evidence": [1], "replaces": "O1"}))
    result = run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)

    assert (result.written, result.replaced) == (1, 1)
    assert "O1. the user prefers tea" in prompts[0]
    [after] = _observations(db, t)
    assert after["evidence"] == [old_ev, new_ev] and after["proof_count"] == 2
    assert after["evidence_from"] == "2023-01-10"
    stale = db.collection("memories").get(before["_key"])
    assert stale["invalid_at"] is not None and stale["superseded_by"] == after["_key"]


def test_unparsed_reply_leaves_memories_for_the_next_pass(db: StandardDatabase) -> None:
    t = "t_obs3"
    _put(db, t, "my sister lives nearby", "2023-02-02")
    gen, _ = _gen(lambda p: "I can't tell")
    result = run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    assert (result.unparsed, result.written) == (1, 0)

    gen, prompts = _gen(lambda p: _reply({"text": "the user has a sister", "evidence": [1]}))
    retry = run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    assert retry.written == 1 and len(prompts) == 1


def test_observations_stay_within_one_agent(db: StandardDatabase) -> None:
    t = "t_obs4"
    a = _put(db, t, "my dog is called rex", "2023-01-01", agent="a")
    b = _put(db, t, "my cat is called tom", "2023-01-01", agent="b")
    gen, prompts = _gen(lambda p: _reply({"text": "pet: " + p.split("is called ")[1].split()[0],
                                          "evidence": [1]}))
    run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)

    assert len(prompts) == 2 and all(p.count("is called") == 1 for p in prompts)
    by_agent = {o["agent_id"]: o for o in _observations(db, t)}
    assert by_agent["a"]["evidence"] == [a] and by_agent["b"]["evidence"] == [b]


def test_entity_subjects_group_their_mentions(db: StandardDatabase) -> None:
    t = "t_obs5"
    _put(db, t, "we drove to Lisbon in spring", "2023-04-01")
    _put(db, t, "the trip to Lisbon was too short", "2023-04-09")

    def handler(prompt: str) -> str:
        if prompt.startswith("Subject: Lisbon"):
            return _reply({"text": "Lisbon trip in April 2023", "evidence": [1, 2]})
        return _reply()

    gen, prompts = _gen(handler)
    run_observations(db, tenant_id=t, generator=gen, mention_threshold=2)
    assert any(p.startswith("Subject: Lisbon") for p in prompts)
    [obs] = _observations(db, t)
    assert obs["subject"].startswith("entity:") and obs["subject_name"] == "Lisbon"
    assert obs["proof_count"] == 2


def test_forgetting_evidence_invalidates_the_observation(db: StandardDatabase) -> None:
    t = "t_obs6"
    ev = _put(db, t, "my address is on elm street", "2023-01-01")
    gen, _ = _gen(lambda p: _reply({"text": "the user lives on elm street", "evidence": [1]}))
    run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    assert len(_observations(db, t)) == 1

    assert forget_memories(db, tenant_id=t, memory_keys=[ev]) == 1
    assert _observations(db, t) == []


def test_run_cap_bounds_writes_and_defers_the_rest(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    t = "t_obs7"
    monkeypatch.setattr(settings, "observations_max_per_run", 1)
    _put(db, t, "my car is blue", "2023-01-01")
    gen, _ = _gen(lambda p: _reply({"text": "one", "evidence": [1]},
                                   {"text": "two", "evidence": [1]}))
    result = run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    assert result.capped and result.written == 1
    # Not marked observed: the next pass reads it again.
    monkeypatch.setattr(settings, "observations_max_per_run", 500)
    gen, prompts = _gen(lambda p: _reply())
    run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    assert len(prompts) == 1


def test_observation_text_is_redacted(db: StandardDatabase) -> None:
    t = "t_obs8"
    _put(db, t, "my work mail changed", "2023-01-01")
    gen, _ = _gen(lambda p: _reply({"text": "the user's email is sam@example.com",
                                    "evidence": [1]}))
    run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    [obs] = _observations(db, t)
    assert "sam@example.com" not in obs["text"]


def test_retrieval_serves_observations_with_their_date(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "observation_floor_rank", 0)  # the floor is tested alone
    t = "t_obs9"
    _put(db, t, "my first concert this year was jazz", "2023-03-01")
    gen, _ = _gen(lambda p: _reply(
        {"text": "the user went to a jazz concert in March 2023", "evidence": [1]}))
    run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    force_view_sync(db, t)
    result = retrieve(db, query="jazz concert", tenant_id=t, agent_id="a")
    assert re.search(r"- \[2023-03-01 \(Wed\)\] the user went to a jazz concert", result.context)


def test_observations_take_extra_slots_not_memory_slots(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "observation_floor_rank", 0)  # the floor is tested alone
    t = "t_obs_slots"
    keys = [_put(db, t, f"my jazz concert number {i} with friends", f"2023-03-0{i}")
            for i in range(1, 4)]
    gen, _ = _gen(lambda p: _reply(
        {"text": "the user goes to jazz concerts", "evidence": [1, 2]},
        {"text": "the user sees jazz concerts with friends", "evidence": [3]}))
    run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    force_view_sync(db, t)

    def read(slots: int | None) -> list[str]:
        return [h.key for h in retrieve(db, query="jazz concert friends", tenant_id=t,
                                        agent_id="a", k=2, observation_slots=slots,
                                        record_access=False).hits]

    default = read(None)  # settings.observation_slots = 3, but only 2 observations exist
    assert len(default) == 4 and set(default[:2]) <= set(keys)
    assert all(k.startswith("obs-") for k in default[2:])
    assert read(1)[:2] == default[:2] and len(read(1)) == 3
    assert read(0) == default[:2]  # 0 leaves observations out of reads
    reranked = retrieve(db, query="jazz concert friends", tenant_id=t, agent_id="a", k=2,
                        rerank=True, record_access=False).hits
    assert [h.key.startswith("obs-") for h in reranked] == [False, False, True, True]


def test_dream_runs_observations_only_when_enabled(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    t = "t_obs10"
    _put(db, t, "my plan is to learn piano", "2023-01-01")
    gen, _ = _gen(lambda p: _reply({"text": "the user is learning piano", "evidence": [1]})
                  if p.startswith("Subject:") else "")
    assert run_dream_state(db, tenant_id=t, generator=gen).observations == 0
    monkeypatch.setattr(settings, "observations", True)
    assert run_dream_state(db, tenant_id=t, generator=gen).observations == 1


def test_shows_the_current_observations_nearest_the_new_memories(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    t = "t_obs11"
    _put(db, t, "my garden has roses", "2023-01-01")
    texts = ["the user likes chess", "my bike needs a new chain", "the user owns a red kayak"]
    gen, _ = _gen(lambda p: _reply(*({"text": x, "evidence": [1]} for x in texts)))
    run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    assert len(_observations(db, t)) == 3

    # Fake embeddings only match identical text: the new memory repeats one observation.
    monkeypatch.setattr(settings, "observations_max_current", 1)
    _put(db, t, "my bike needs a new chain", "2023-02-01")
    gen, prompts = _gen(lambda p: _reply())
    run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    assert "O1. my bike needs a new chain" in prompts[0] and "O2." not in prompts[0]


def test_user_subject_follows_the_recorded_role(db: StandardDatabase) -> None:
    t = "t_obs12"
    store(db, content="what sauce goes with pasta", tenant_id=t, agent_id="a",
          message_type="human", event_time="2023-01-01", turn_index=0)
    store(db, content="I'd suggest a light tomato sauce", tenant_id=t, agent_id="a",
          message_type="ai", event_time="2023-01-01", turn_index=1)
    _put(db, t, "my kayak is red", "2023-01-02")  # no role recorded: first-person wording
    _put(db, t, "the weather was mild", "2023-01-03")  # no role, no first person: left out
    gen, prompts = _gen(lambda p: _reply())
    run_observations(db, tenant_id=t, generator=gen, mention_threshold=NO_ENTITIES)
    [prompt] = prompts
    assert "what sauce goes with pasta" in prompt and "my kayak is red" in prompt
    assert "light tomato sauce" not in prompt and "weather" not in prompt


def test_observation_floor_keeps_only_those_scoring_like_the_top_memories() -> None:
    from arango_memory.retrieve.search import _Candidate, _observation_floor

    def cand(key: str, score: float) -> _Candidate:
        return _Candidate(key=key, text=key, embedding=[], type="semantic", fused_score=score)

    memories = [cand(f"m{i}", s) for i, s in enumerate([0.9, 0.5, 0.3, 0.1])]
    observed = [cand("broad", 0.2), cand("close", 0.6), cand("tie", 0.3)]
    assert [c.key for c in _observation_floor(memories, observed, 3)] == ["close", "tie"]
    assert [c.key for c in _observation_floor(memories, observed, 9)] == ["broad", "close", "tie"]
    assert _observation_floor(memories, observed, 0) == observed
    assert _observation_floor([], observed, 3) == observed
