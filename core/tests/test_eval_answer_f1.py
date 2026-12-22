"""The benchmark scores F1 on a *generated* answer, not the raw retrieved turn. No DB."""

from __future__ import annotations

from arango_memory.eval.locomo import _answer, _final_answer, _token_f1
from arango_memory.generation import FakeGenerator


def test_answer_generates_from_context_and_feeds_the_prompt() -> None:
    seen: dict[str, str | None] = {}

    def handler(prompt: str, system: str | None) -> str:
        seen["prompt"] = prompt
        seen["system"] = system
        return "March 2021"

    ans = _answer(
        "When did Alice join?",
        context="Alice: I joined in March 2021.",
        generator=FakeGenerator(handler=handler),
        style="short",
    )
    assert ans == "March 2021"
    assert "Alice: I joined in March 2021." in (seen["prompt"] or "")  # context is injected
    assert "When did Alice join?" in (seen["prompt"] or "")
    assert "unknown" in (seen["system"] or "").lower()  # the short answerer's system prompt


def test_reasoned_answer_keeps_only_the_final_answer_line() -> None:
    seen: dict[str, str | None] = {}

    def handler(prompt: str, system: str | None) -> str:
        seen["system"] = system
        return (
            "Relevant: [2023-05-25] Melanie: I ran a charity race last Saturday.\n"
            "Last Saturday before 2023-05-25 is 2023-05-20.\n"
            "Answer: 20 May 2023"
        )

    ans = _answer("When did Melanie run a charity race?", context="c",
                  generator=FakeGenerator(handler=handler))
    assert ans == "20 May 2023"
    system = seen["system"] or ""
    assert "relative to a message" in system  # relative dates count from the message's date
    assert "every item" in system  # lists come back whole
    assert "unknown" not in system.lower()


def test_final_answer_falls_back_to_the_whole_reply() -> None:
    assert _final_answer("Canada") == "Canada"
    assert _final_answer("x\n**Answer:** Canada, Greenland") == "Canada, Greenland"
    assert _final_answer("Answer: first\nmore\nAnswer: second") == "second"
    assert _final_answer("reasoning\nAnswer:") == "reasoning\nAnswer:"


def test_generated_answer_scores_far_higher_f1_than_the_raw_turn() -> None:
    # The core reason the old harness could never hit the F1 target: a long retrieved turn
    # vs a short gold answer has near-zero precision. A concise generated answer does not.
    gold = "March 2021"
    raw_turn = "Alice: honestly it's been ages, I think I joined the company in March 2021 or so"
    generated = "March 2021"
    assert _token_f1(generated, gold) == 1.0
    assert _token_f1(raw_turn, gold) < 0.3


def test_answer_returns_empty_on_generator_failure() -> None:
    def boom(prompt: str, system: str | None) -> str:
        raise RuntimeError("provider down")

    assert _answer("q", context="c", generator=FakeGenerator(handler=boom)) == ""
