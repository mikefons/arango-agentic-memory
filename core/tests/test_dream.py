"""Consolidation / Dream State pass (DESIGN.md §13)."""

from __future__ import annotations

import threading

import pytest
from arango.database import StandardDatabase

from arango_memory.config import settings
from arango_memory.generation import Completion, FakeGenerator
from arango_memory.ingest.store import store
from arango_memory.lifecycle import short_forms
from arango_memory.lifecycle.dream import _different_amounts, run_dream_state
from arango_memory.lifecycle.short_forms import merge_entities
from arango_memory.security.forget import forget_memories


def _key_of(db: StandardDatabase, tenant: str, name: str) -> str:
    return next(
        db.aql.execute(
            "FOR e IN entities FILTER e.tenant_id == @t AND e.name == @n RETURN e._key",
            bind_vars={"t": tenant, "n": name},
        )
    )


def _gen(conflict: str = "DIFFERENT", summary: str = "") -> FakeGenerator:
    # The conflict-review system prompt is the only one mentioning "DIFFERENT".
    def handler(prompt: str, system: str | None) -> str:
        return conflict if system and "DIFFERENT" in system else summary

    return FakeGenerator(handler=handler)


def _flag(db: StandardDatabase, key: str, conflict_with: str) -> None:
    db.collection("entities").update(
        {"_key": key, "needs_review": True, "conflict_with": conflict_with}
    )


def test_distinct_verdict_clears_flag_without_supersede(db: StandardDatabase) -> None:
    t = "t_d1"
    store(db, content="Acme Corp and Globex Inc", tenant_id=t, agent_id="a")
    acme, globex = _key_of(db, t, "Acme Corp"), _key_of(db, t, "Globex Inc")
    _flag(db, acme, globex)

    result = run_dream_state(db, tenant_id=t, generator=_gen(conflict="DIFFERENT"))
    assert result.cleared == 1
    assert result.superseded == 0
    assert not result.breaker_tripped
    assert db.collection("entities").get(acme)["needs_review"] is False
    assert db.collection("Supersedes").count() == 0


def test_same_verdict_merges(db: StandardDatabase) -> None:
    t = "t_d2"
    store(db, content="Acme Corp and Globex Inc", tenant_id=t, agent_id="a")
    acme, globex = _key_of(db, t, "Acme Corp"), _key_of(db, t, "Globex Inc")
    _flag(db, acme, globex)

    # breaker_threshold=1.0 so a single 100%-deprecation run still applies.
    result = run_dream_state(
        db, tenant_id=t, generator=_gen(conflict="SAME"), breaker_threshold=1.0
    )
    assert result.superseded == 1
    retired = db.collection("entities").get(globex)
    assert retired["invalid_at"] is not None and retired["merged_into"] == acme
    assert db.collection("entities").get(acme)["needs_review"] is False


def test_distills_summary_for_well_attested_entity(db: StandardDatabase) -> None:
    t = "t_d3"
    store(db, content="Zeta launched", tenant_id=t, agent_id="a")
    zeta = _key_of(db, t, "Zeta")
    db.collection("entities").update({"_key": zeta, "mention_count": 5})

    result = run_dream_state(db, tenant_id=t, generator=_gen(summary="Zeta is a product."))
    assert result.consolidated == 1
    entity = db.collection("entities").get(zeta)
    assert entity["summary"] == "Zeta is a product."
    assert entity["consolidated_at"] is not None


def test_circuit_breaker_halts_mass_deprecation(db: StandardDatabase) -> None:
    t = "t_d4"
    store(db, content="Acme Corp and Globex Inc", tenant_id=t, agent_id="a")
    store(db, content="Stark Co and Wayne Co", tenant_id=t, agent_id="a")
    acme, globex = _key_of(db, t, "Acme Corp"), _key_of(db, t, "Globex Inc")
    stark, wayne = _key_of(db, t, "Stark Co"), _key_of(db, t, "Wayne Co")
    _flag(db, acme, globex)
    _flag(db, stark, wayne)

    # Both flagged → both would supersede → 100% deprecation > 0.5 → halt.
    result = run_dream_state(db, tenant_id=t, generator=_gen(conflict="SAME"))
    assert result.breaker_tripped is True
    assert result.superseded == 0
    assert db.collection("Supersedes").count() == 0
    assert db.collection("entities").get(acme)["needs_review"] is True   # nothing applied
    assert db.collection("entities").get(globex)["invalid_at"] is None


def test_distillation_reads_only_the_most_recent_mentions(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = "t_d5"
    for day in range(1, 6):
        store(db, content=f"Zeta update {day}", tenant_id=t, agent_id="a",
              event_time=f"2024-01-0{day}T00:00:00Z")
    zeta = _key_of(db, t, "Zeta")
    db.collection("entities").update({"_key": zeta, "mention_count": 5})
    monkeypatch.setattr(settings, "dream_distill_max_mentions", 2)
    prompts: list[str] = []

    def handler(prompt: str, system: str | None) -> str:
        prompts.append(prompt)
        return "Zeta ships updates."

    run_dream_state(db, tenant_id=t, generator=FakeGenerator(handler=handler))
    assert prompts == ["- Zeta update 5\n- Zeta update 4"]


def _conflict_and_two_summaries(db: StandardDatabase, tenant: str) -> dict[str, str]:
    """Acme flagged against Globex, and Acme and Zeta due a summary: three model calls."""
    store(db, content="Acme Corp and Globex Inc", tenant_id=tenant, agent_id="a")
    store(db, content="Zeta launched", tenant_id=tenant, agent_id="a")
    keys = {n: _key_of(db, tenant, n) for n in ("Acme Corp", "Globex Inc", "Zeta")}
    _flag(db, keys["Acme Corp"], keys["Globex Inc"])
    for name in ("Acme Corp", "Zeta"):
        db.collection("entities").update({"_key": keys[name], "mention_count": 5})
    return keys


def test_model_calls_overlap_and_each_reply_reaches_its_entity(db: StandardDatabase) -> None:
    t = "t_d6"
    keys = _conflict_and_two_summaries(db, t)
    all_started = threading.Barrier(3, timeout=10)  # breaks if the calls run one at a time

    def handler(prompt: str, system: str | None) -> str:
        all_started.wait()
        if system and "DIFFERENT" in system:
            return "SAME"
        return "About Zeta." if "Zeta" in prompt else "About Acme."

    result = run_dream_state(db, tenant_id=t, generator=FakeGenerator(handler=handler))
    assert (result.superseded, result.consolidated) == (1, 2)
    entities = db.collection("entities")
    assert entities.get(keys["Acme Corp"])["summary"] == "About Acme."
    assert entities.get(keys["Zeta"])["summary"] == "About Zeta."
    assert entities.get(keys["Globex Inc"])["invalid_at"] is not None


def test_failed_model_call_costs_only_its_own_entity(db: StandardDatabase) -> None:
    t = "t_d7"
    keys = _conflict_and_two_summaries(db, t)

    def handler(prompt: str, system: str | None) -> str:
        if "Zeta" in prompt:
            raise RuntimeError("model down")
        return "SAME" if system and "DIFFERENT" in system else "About Acme."

    with pytest.raises(RuntimeError, match="model down"):
        run_dream_state(db, tenant_id=t, generator=FakeGenerator(handler=handler))
    entities = db.collection("entities")
    assert entities.get(keys["Acme Corp"])["summary"] == "About Acme."
    assert entities.get(keys["Acme Corp"])["needs_review"] is False
    assert entities.get(keys["Globex Inc"])["invalid_at"] is not None
    assert entities.get(keys["Zeta"])["summary"] == ""

    # The next run asks only for what failed.
    prompts: list[str] = []
    gen = FakeGenerator(handler=lambda p, s: prompts.append(p) or "About Zeta.")
    assert run_dream_state(db, tenant_id=t, generator=gen).consolidated == 1
    assert prompts == ["- Zeta launched"]
    assert entities.get(keys["Zeta"])["summary"] == "About Zeta."


def test_failed_conflict_check_stays_flagged(db: StandardDatabase) -> None:
    t = "t_d9"
    keys = _conflict_and_two_summaries(db, t)

    def handler(prompt: str, system: str | None) -> str:
        if system and "DIFFERENT" in system:
            raise RuntimeError("model down")
        return "A summary."

    with pytest.raises(RuntimeError, match="model down"):
        run_dream_state(db, tenant_id=t, generator=FakeGenerator(handler=handler))
    entities = db.collection("entities")
    assert entities.get(keys["Acme Corp"])["needs_review"] is True
    assert entities.get(keys["Globex Inc"])["invalid_at"] is None
    assert entities.get(keys["Zeta"])["summary"] == "A summary."


def test_summary_is_rewritten_only_when_its_source_changes(db: StandardDatabase) -> None:
    t = "t_d10"
    store(db, content="Zeta launched", tenant_id=t, agent_id="a", event_time="2024-01-01T00:00:00Z")
    zeta = _key_of(db, t, "Zeta")
    db.collection("entities").update({"_key": zeta, "mention_count": 5})
    prompts: list[str] = []

    def dream(model: str = "m1") -> int:
        prompts.clear()
        gen = FakeGenerator(handler=lambda p, s: prompts.append(p) or "About Zeta.", model=model)
        run_dream_state(db, tenant_id=t, generator=gen)
        return len(prompts)

    assert (dream(), dream()) == (1, 0)

    later = store(db, content="Zeta closed", tenant_id=t, agent_id="a",
                  event_time="2024-02-01T00:00:00Z")
    assert dream() == 1
    assert prompts == ["- Zeta closed\n- Zeta launched"]
    assert dream() == 0

    forget_memories(db, tenant_id=t, memory_keys=later.memory_ids)
    assert dream() == 1
    assert prompts == ["- Zeta launched"]
    assert (dream("m2"), dream("m2")) == (1, 0)


def test_entity_with_no_memories_left_is_not_summarised(db: StandardDatabase) -> None:
    t = "t_d11"
    stored = store(db, content="Zeta launched", tenant_id=t, agent_id="a")
    db.collection("entities").update({"_key": _key_of(db, t, "Zeta"), "mention_count": 5})
    forget_memories(db, tenant_id=t, memory_keys=stored.memory_ids)
    assert run_dream_state(db, tenant_id=t, generator=_gen(summary="Made up.")).consolidated == 0


def test_cut_off_summary_is_not_stored(db: StandardDatabase) -> None:
    t = "t_d12"
    store(db, content="Zeta launched", tenant_id=t, agent_id="a")
    zeta = _key_of(db, t, "Zeta")
    db.collection("entities").update({"_key": zeta, "mention_count": 5, "summary": "Old."})
    cut = Completion("Zeta is a company that")
    cut.truncated = True
    assert run_dream_state(db, tenant_id=t, generator=_gen(summary=cut)).consolidated == 0
    assert db.collection("entities").get(zeta)["summary"] == "Old."


@pytest.mark.parametrize(
    ("a", "b", "different"),
    [
        ("$2M annually", "$1.4M", True),
        ("$8.0M ARR", "$5.2M ARR", True),
        ("$1.4M", "€1.4M", True),
        ("$2M", "$2B", True),
        ("$2 thousand", "$2 trillion", True),
        ("99.9% uptime", "97.5 percent uptime", True),
        ("$400,000", "$400K", False),
        ("$2.0M annually", "$2 million", False),
        ("99.9% uptime", "99.90% production uptime", False),
        ("$1.4M breach-of-contract suit", "$1.4M", False),
        ("$40M to $50M", "$50M", False),  # one in common: left to the model
        ("$2M annually", "Halcyon deal", False),
        ("Acme Corp", "Globex Inc", False),
    ],
)
def test_different_amounts(a: str, b: str, different: bool) -> None:
    assert _different_amounts(a, b) is different
    assert _different_amounts(b, a) is different


def test_different_amounts_are_never_merged(db: StandardDatabase) -> None:
    t = "t_d8"
    store(db, content="Acme Corp and Globex Inc", tenant_id=t, agent_id="a")
    annual, suit = _key_of(db, t, "Acme Corp"), _key_of(db, t, "Globex Inc")
    entities = db.collection("entities")
    entities.update({"_key": annual, "name": "$2M annually"})
    entities.update({"_key": suit, "name": "$1.4M"})
    _flag(db, annual, suit)

    # The model would call them the same; it must not get the say.
    result = run_dream_state(
        db, tenant_id=t, generator=_gen(conflict="SAME"), breaker_threshold=1.0
    )
    assert (result.superseded, result.cleared) == (0, 1)
    assert entities.get(annual)["needs_review"] is False
    assert entities.get(annual)["invalid_at"] is None
    assert entities.get(suit)["invalid_at"] is None


def _linked(db: StandardDatabase, key: str) -> set[str]:
    return set(db.aql.execute(
        "FOR m IN 1..1 INBOUND @e mentions RETURN m.text", bind_vars={"e": f"entities/{key}"}))


def test_conflict_check_sees_what_was_said_about_each_name(db: StandardDatabase) -> None:
    t = "t_d13"
    store(db, content="Acme Corp makes soup", tenant_id=t, agent_id="a")
    store(db, content="Globex Inc " + "x" * 400, tenant_id=t, agent_id="a")
    _flag(db, _key_of(db, t, "Acme Corp"), _key_of(db, t, "Globex Inc"))
    prompts: list[str] = []

    def handler(prompt: str, system: str | None) -> str:
        prompts.append(prompt)
        return "DIFFERENT"

    run_dream_state(db, tenant_id=t, generator=FakeGenerator(handler=handler))
    (prompt,) = prompts
    a, b = prompt.split("\n\n")
    assert a.startswith("A: Acme Corp (") and a.endswith("- Acme Corp makes soup")
    assert b.startswith("B: Globex Inc (") and len(b.splitlines()[1]) == 302  # clipped


def test_merge_takes_the_links_and_later_writes_along(db: StandardDatabase) -> None:
    t = "t_d14"
    store(db, content="Acme Corp makes soup", tenant_id=t, agent_id="a")
    store(db, content="Acme Corp hired Dana", tenant_id=t, agent_id="a")
    store(db, content="Globex Inc sells soup", tenant_id=t, agent_id="a")
    acme, globex = _key_of(db, t, "Acme Corp"), _key_of(db, t, "Globex Inc")
    _flag(db, globex, acme)
    run_dream_state(db, tenant_id=t, generator=_gen(conflict="SAME"), breaker_threshold=1.0)
    entities = db.collection("entities")
    assert _linked(db, globex) == set()
    assert _linked(db, acme) == {
        "Acme Corp makes soup", "Acme Corp hired Dana", "Globex Inc sells soup"}
    assert entities.get(acme)["mention_count"] == 3

    store(db, content="Globex Inc moved to Ohio", tenant_id=t, agent_id="a")
    assert "Globex Inc moved to Ohio" in _linked(db, acme)
    assert entities.get(acme)["mention_count"] == 4


def test_merges_in_a_chain_end_at_one_entity(db: StandardDatabase) -> None:
    t = "t_d15"
    for text in ("Acme Corp makes soup", "Globex Inc sells soup", "Initech Inc ships soup"):
        store(db, content=text, tenant_id=t, agent_id="a")
    a, b, c = (_key_of(db, t, n) for n in ("Acme Corp", "Globex Inc", "Initech Inc"))
    entities = db.collection("entities")
    assert merge_entities(db, tenant_id=t, pairs=[(a, b), (b, c), (c, a)]) == [(a, b), (b, c)]
    assert (entities.get(a)["merged_into"], entities.get(b)["merged_into"]) == (c, c)
    assert entities.get(c)["invalid_at"] is None
    assert entities.get(c)["mention_count"] == 3
    assert len(_linked(db, c)) == 3
    assert _linked(db, a) == _linked(db, b) == set()


def test_conflict_with_a_merged_entity_is_checked_against_the_one_it_joined(
    db: StandardDatabase,
) -> None:
    t = "t_d16"
    for text in ("Acme Corp makes soup", "Globex Inc sells soup", "Initech Inc ships soup"):
        store(db, content=text, tenant_id=t, agent_id="a")
    a, b, c = (_key_of(db, t, n) for n in ("Acme Corp", "Globex Inc", "Initech Inc"))
    merge_entities(db, tenant_id=t, pairs=[(b, c)])
    _flag(db, a, b)
    run_dream_state(db, tenant_id=t, generator=_gen(conflict="SAME"), breaker_threshold=1.0)
    survivors = [k for k in (a, c) if db.collection("entities").get(k)["invalid_at"] is None]
    assert len(survivors) == 1
    assert len(_linked(db, survivors[0])) == 3


def test_an_unfinished_merge_is_finished_by_the_next_run(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = "t_d17"
    store(db, content="Acme Corp makes soup", tenant_id=t, agent_id="a")
    store(db, content="Globex Inc sells soup", tenant_id=t, agent_id="a")
    acme, globex = _key_of(db, t, "Acme Corp"), _key_of(db, t, "Globex Inc")
    with monkeypatch.context() as m:
        m.setattr(short_forms, "settle", lambda *a, **k: None)  # cut short after retiring
        merge_entities(db, tenant_id=t, pairs=[(globex, acme)])
    assert _linked(db, globex) == {"Globex Inc sells soup"}
    run_dream_state(db, tenant_id=t, generator=_gen())
    assert _linked(db, globex) == set()
    assert len(_linked(db, acme)) == 2


def test_dream_db_round_trips_do_not_grow_with_candidate_count(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batched target/mention reads and flag/summary writes stay O(1) as entities grow."""
    from arango.aql import AQL
    from arango.collection import StandardCollection

    def measure(tenant: str, pairs: int) -> int:
        names = [
            ("Orion", "Vega"),
            ("Cygnus", "Draco"),
            ("Lyra", "Taurus"),
            ("Hydra", "Perseus"),
            ("Carina", "Cetus"),
            ("Pavo", "Tucana"),
        ]
        for i, (a_name, b_name) in enumerate(names[:pairs]):
            ra = store(
                db, content=f"{a_name} Corp builds rockets {i}", tenant_id=tenant, agent_id="a"
            )
            rb = store(
                db, content=f"{b_name} Labs builds probes {i}", tenant_id=tenant, agent_id="a"
            )
            ak, bk = ra.entity_ids[0], rb.entity_ids[0]
            _flag(db, ak, bk)
            db.collection("entities").update({"_key": ak, "mention_count": 5})

        calls = 0
        orig_aql = AQL.execute
        orig_get = StandardCollection.get
        orig_upd = StandardCollection.update

        def count_aql(self: AQL, *args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            return orig_aql(self, *args, **kwargs)

        def count_get(self: StandardCollection, *args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            return orig_get(self, *args, **kwargs)

        def count_upd(self: StandardCollection, *args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            return orig_upd(self, *args, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(AQL, "execute", count_aql)
            m.setattr(StandardCollection, "get", count_get)
            m.setattr(StandardCollection, "update", count_upd)
            res = run_dream_state(
                db, tenant_id=tenant, generator=_gen(conflict="DIFFERENT", summary="Summary.")
            )
        assert res.cleared == pairs and res.consolidated == pairs
        return calls

    small = measure("t_dream_rt_small", 2)
    large = measure("t_dream_rt_large", 6)
    assert small == large, f"dream DB round trips grew with candidates: {small} -> {large}"
