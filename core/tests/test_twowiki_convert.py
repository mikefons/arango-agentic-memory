"""2WikiMultiHopQA (HippoRAG 2 release) → pooled runner dataset. Pure, no DB."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from arango_memory.eval.locomo import load_dataset
from arango_memory.eval.twowiki_convert import convert, main

_CORPUS = [
    {"title": "Film X", "text": "Film X is a 1990 film directed by Ann Lee."},
    {"title": "Ann Lee", "text": "Ann Lee was born in Oslo."},
    {"title": "Weather", "text": "It rained all week."},
    {"title": "Unused", "text": "Nobody asks about this."},
]
_QUESTIONS: list[dict[str, Any]] = [
    {
        "_id": "q1",
        "question": "Where was the director of Film X born?",
        "answer": "Oslo",
        "type": "compositional",
        "context": [["Film X", ["Film X is a 1990 film."]], ["Ann Lee", ["Born in Oslo."]],
                    ["Weather", ["Rain."]]],
        "supporting_facts": [["Film X", 0], ["Ann Lee", 0], ["Ann Lee", 1]],
    },
    {
        "_id": "q2",
        "question": "Who is Missing?",
        "answer": "x",
        "type": "inference",
        "context": [["Weather", ["Rain."]]],
        "supporting_facts": [["Not In Corpus", 0]],
    },
]


def test_pools_context_passages_with_corpus_text_as_gold() -> None:
    dataset, stats = convert(_QUESTIONS, _CORPUS)
    assert stats == {"questions": 1, "corpus_paragraphs": 3, "excluded": 1}
    (sample,) = dataset["samples"]
    assert [t["speaker"] for t in sample["sessions"][0]] == ["Film X", "Ann Lee", "Weather"]
    (qa,) = sample["qa"]
    assert qa["gold_facts"] == [_CORPUS[0]["text"], _CORPUS[1]["text"]]  # one per passage
    assert qa["category"] == "compositional"


def test_full_corpus_and_limit() -> None:
    dataset, stats = convert(_QUESTIONS, _CORPUS, limit=1, full_corpus=True)
    assert stats["corpus_paragraphs"] == 4 and stats["questions"] == 1


def test_output_loads_as_a_runner_dataset(tmp_path: Path) -> None:
    q, c, out = tmp_path / "q.json", tmp_path / "c.json", tmp_path / "out.json"
    q.write_text(json.dumps(_QUESTIONS))
    c.write_text(json.dumps(_CORPUS))
    assert main([str(q), str(c), str(out)]) == 0
    (sample,) = load_dataset(out)
    assert sample.qa[0].support() == [_CORPUS[0]["text"], _CORPUS[1]["text"]]
