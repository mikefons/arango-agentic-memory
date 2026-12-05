"""Convert 2WikiMultiHopQA into one shared-corpus dataset for the runner (graph-arm test).

2WikiMultiHopQA (Ho et al., COLING 2020) builds multi-hop questions over Wikipedia whose hops go
through a bridge entity, the case the graph arm is meant for. This reads the HippoRAG 2 release
(`osunlp/HippoRAG_2` on Hugging Face): a question file in the original 2Wiki format (`context`
as `[title, sentences]`, `supporting_facts` as `[title, sentence_id]`) and a corpus file of
`{title, text}` passages. Both are bring-your-own and never committed.

    python -m arango_memory.eval.twowiki_convert 2wikimultihopqa.json \
        2wikimultihopqa_corpus.json twowiki.json [--limit N] [--full-corpus]

Output is one pooled sample: every question retrieves against the same corpus. By default the
corpus is the passages in the selected questions' contexts (each question brings its gold
passages and 8 or so distractors); `--full-corpus` uses the whole corpus file. A question's
`gold_facts` are its supporting passages, and `category` is its 2Wiki type (`compositional`,
`inference`, `comparison`, `bridge_comparison`).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def convert(
    questions: list[dict[str, Any]],
    corpus: list[dict[str, Any]],
    *,
    limit: int | None = None,
    full_corpus: bool = False,
) -> tuple[dict[str, Any], dict[str, int]]:
    """(dataset with one pooled sample, conversion stats)."""
    text_by_title = {str(p["title"]): str(p["text"]).strip() for p in corpus}
    selected = questions[:limit] if limit is not None else questions
    qa: list[dict[str, Any]] = []
    titles: dict[str, None] = {}  # insertion-ordered set
    excluded = 0
    for raw in selected:
        gold_titles = list(dict.fromkeys(str(t) for t, _ in raw.get("supporting_facts", [])))
        gold = [text_by_title[t] for t in gold_titles if t in text_by_title]
        if not gold or len(gold) != len(gold_titles):
            excluded += 1  # a supporting passage missing from the corpus can't be retrieved
            continue
        for title, _sentences in raw.get("context", []):
            if str(title) in text_by_title:
                titles[str(title)] = None
        qa.append({
            "question": str(raw["question"]),
            "answer": str(raw.get("answer", "")),
            "gold_facts": gold,
            "category": str(raw.get("type", "multi-hop")),
        })
    chosen = list(text_by_title) if full_corpus else list(titles)
    turns = [{"speaker": t, "text": text_by_title[t]} for t in chosen if text_by_title[t]]
    sample = {"sample_id": "2wiki-pooled", "sessions": [turns], "qa": qa}
    stats = {"questions": len(qa), "corpus_paragraphs": len(turns), "excluded": excluded}
    return {"samples": [sample]}, stats


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arango_memory.eval.twowiki_convert")
    parser.add_argument("questions", help="2wikimultihopqa.json (HippoRAG 2 release)")
    parser.add_argument("corpus", help="2wikimultihopqa_corpus.json")
    parser.add_argument("output", help="path to write the converted dataset")
    parser.add_argument("--limit", type=int, default=None, help="keep the first N questions")
    parser.add_argument(
        "--full-corpus", action="store_true",
        help="ingest the whole corpus file, not only the selected questions' context passages",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    questions = json.loads(Path(args.questions).read_text())
    corpus = json.loads(Path(args.corpus).read_text())
    dataset, stats = convert(
        questions, corpus, limit=args.limit, full_corpus=args.full_corpus
    )
    Path(args.output).write_text(json.dumps(dataset, indent=2))
    print(
        f"converted {stats['questions']} questions, {stats['corpus_paragraphs']} pooled "
        f"passages ({stats['excluded']} excluded) → {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
