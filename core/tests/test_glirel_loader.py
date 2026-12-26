"""Loading and calling the real GLiNER/GLiREL stack (`EXTRACTION_PROVIDER=gliner`), offline.

The stand-in `glirel` module keeps the parts of glirel 1.2.1 and huggingface-hub 1.x that broke
the loader, so CI covers it without torch. The last test runs the real libraries on a tiny
random model built on disk; it needs the `extraction` extra and is skipped without it.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from arango_memory.ingest.extract import (
    ExtractedEntity,
    GlinerExtractor,
    _glirel_spans,
    _load_glirel,
)

REPO = "jackboyla/glirel-large-v0"
FOLDER = "/cache/glirel"


class _FakeGLiREL:
    max_len = 512
    score = 0.9
    calls: list[dict[str, Any]] = []

    def __init__(self) -> None:
        self.config = SimpleNamespace(max_len=self.max_len)

    @classmethod
    def from_pretrained(cls, model_id: str, **kwargs: Any) -> Any:
        kwargs.pop("proxies", None)  # huggingface-hub 1.x drops both
        kwargs.pop("resume_download", None)
        return cls._from_pretrained(model_id=model_id, token=None, **kwargs)

    @classmethod
    def _from_pretrained(
        cls, *, model_id: str, proxies: Any, resume_download: Any, token: Any
    ) -> Any:
        assert model_id == FOLDER  # the repo name would need the network
        return cls()

    def predict_relations(
        self, tokens: list[str], labels: list[str], *, threshold: float, ner: Any, top_k: int
    ) -> list[dict[str, Any]]:
        self.calls.append({"tokens": tokens, "ner": ner})
        return [
            {
                "head_pos": [h[0], h[1] + 1],
                "tail_pos": [t[0], t[1] + 1],
                "head_text": tokens[h[0] : h[1] + 1],
                "tail_text": tokens[t[0] : t[1] + 1],
                "label": labels[0],
                "score": self.score,
            }
            for h in ner
            for t in ner
            if h[0] < t[0] and self.score > threshold
        ]


@pytest.fixture
def fake_glirel(monkeypatch: pytest.MonkeyPatch) -> type[_FakeGLiREL]:
    module = ModuleType("glirel")
    module.GLiREL = _FakeGLiREL  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "glirel", module)
    hub = ModuleType("huggingface_hub")
    hub.snapshot_download = lambda repo, **_: {REPO: FOLDER}[repo]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setattr(_FakeGLiREL, "calls", [])
    return _FakeGLiREL


def test_extra_declares_what_the_models_import() -> None:
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    extra = " ".join(pyproject["project"]["optional-dependencies"]["extraction"])
    assert "protobuf" in extra
    assert "loguru" in extra


def test_glirel_gets_token_spans_and_returns_entity_names(
    fake_glirel: type[_FakeGLiREL],
) -> None:
    relate = _load_glirel()
    out = relate("Alice Smith founded Acme Corp.", ["Alice Smith", "Acme Corp"], ["caused_by"])
    assert out == [("Alice Smith", "Acme Corp", "caused_by")]
    (call,) = fake_glirel.calls
    assert call["tokens"] == ["Alice", "Smith", "founded", "Acme", "Corp", "."]
    assert [n[:2] + n[3:] for n in call["ner"]] == [[0, 1, "Alice Smith"], [3, 4, "Acme Corp"]]


def test_glirel_is_not_called_without_a_pair(fake_glirel: type[_FakeGLiREL]) -> None:
    relate = _load_glirel()
    assert relate("Alice left.", ["Alice"], ["caused_by"]) == []
    assert relate("Nobody left.", [], ["caused_by"]) == []
    assert fake_glirel.calls == []


def test_glirel_skips_names_past_the_model_limit(
    fake_glirel: type[_FakeGLiREL], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fake_glirel, "max_len", 5)
    relate = _load_glirel()
    out = relate("Alice met Bob in Paris with Carol", ["Alice", "Bob", "Carol"], ["caused_by"])
    assert out == [("Alice", "Bob", "caused_by")]
    assert len(fake_glirel.calls[0]["tokens"]) == 5


def test_glirel_drops_low_scoring_relations(
    fake_glirel: type[_FakeGLiREL], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fake_glirel, "score", 0.29)
    relate = _load_glirel()
    assert relate("Alice met Bob", ["Alice", "Bob"], ["caused_by"]) == []


def test_glirel_spans_match_whole_tokens() -> None:
    _, spans = _glirel_spans("Article 5: Art's (Acme) deal", ["Art", "Acme", "Gone", ""], 512)
    assert spans == {(3, 3): "Art", (7, 7): "Acme"}


def test_glirel_spans_leave_out_a_name_found_only_inside_a_longer_one() -> None:
    names = ["Acme", "Acme Corp", "Bolt Ltd", "Berlin"]
    _, spans = _glirel_spans("Acme Corp sued Bolt Ltd in Berlin.", names, 512)
    assert spans == {(0, 1): "Acme Corp", (3, 4): "Bolt Ltd", (6, 6): "Berlin"}


def test_glirel_spans_use_the_next_mention_when_the_first_is_taken() -> None:
    _, spans = _glirel_spans(
        "Initech Holdings owns Initech.", ["Initech", "Initech Holdings"], 512
    )
    assert spans == {(0, 1): "Initech Holdings", (3, 3): "Initech"}


def test_real_glirel_loads_and_predicts_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    glirel_model = pytest.importorskip("glirel.model")
    spm = pytest.importorskip("sentencepiece")
    import torch
    from transformers import DebertaV2Config, DebertaV2Model

    # Random weights score every pair near 0.5; keep them all.
    monkeypatch.setattr("arango_memory.ingest.extract._GLIREL_THRESHOLD", 0.0)
    encoder, repo = tmp_path / "encoder", tmp_path / "glirel"
    encoder.mkdir()
    repo.mkdir()
    monkeypatch.setattr("huggingface_hub.snapshot_download", lambda *_, **__: str(repo))
    text = "Alice Smith founded Acme Corp."
    corpus = tmp_path / "corpus.txt"
    corpus.write_text(f"{text} caused_by associated_with\n" * 20)
    spm.SentencePieceTrainer.train(
        input=str(corpus), model_prefix=str(encoder / "spm"), vocab_size=60,
        hard_vocab_limit=False, pad_id=0, bos_id=1, eos_id=2, unk_id=3,
        pad_piece="[PAD]", bos_piece="[CLS]", eos_piece="[SEP]", unk_piece="[UNK]",
    )
    DebertaV2Model(DebertaV2Config(
        vocab_size=200, hidden_size=16, num_hidden_layers=1, num_attention_heads=2,
        intermediate_size=16,
    )).save_pretrained(encoder)
    (encoder / "tokenizer_config.json").write_text(json.dumps({"vocab_type": "spm"}))
    config_file = repo / "glirel_config.json"
    config_file.write_text(json.dumps({
        "model_name": str(encoder), "fine_tune": False, "subtoken_pooling": "first",
        "hidden_size": 16, "max_width": 12, "max_len": 512, "max_entity_pair_distance": None,
        "span_marker_mode": "markerv1", "rel_mode": "marker", "scorer": "dot", "dropout": 0.4,
        "ffn_mul": 4, "label_embed_strategy": "both", "fixed_relation_types": True,
    }))
    model = glirel_model.GLiREL(glirel_model.load_config_as_namespace(config_file))
    torch.save(model.state_dict(), repo / "pytorch_model.bin")

    ext = GlinerExtractor(ner=object())
    entities = [ExtractedEntity("Alice Smith", "Person"), ExtractedEntity("Acme Corp", "Org")]
    relations = ext.extract_relations(text, entities)
    assert {(r.source, r.target) for r in relations} == {
        ("Alice Smith", "Acme Corp"), ("Acme Corp", "Alice Smith"),
    }
