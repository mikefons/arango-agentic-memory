"""Pluggable entity + relation extraction (DESIGN.md §8 Stage 2).

The §8 Stage 2 tiers, all behind the `Extractor` Protocol:
  - `FakeExtractor`   — deterministic capitalized-span heuristic; no models, used
                        by tests and the simulation harness.
  - `SpacyExtractor`  — spaCy NER (tier A; behind the `extraction` extra).
  - `GlinerExtractor` — GLiNER zero-shot NER + GLiREL typed relations (tier B;
                        `extraction` extra; torch — kept out of CI).
  - `HaikuExtractor`  — LLM extraction via a `Generator` (tier C; keyless in CI
                        via `FakeGenerator`).
  - `LayeredExtractor`— the A→B→C chain: spaCy, then GLiNER fill, escalating to
                        Haiku only on empty/ambiguous turns.

An extractor may also produce **typed relations** (`extract_relations`); the
store path writes those `relates_to` edges, falling back to co-occurrence
`associated_with` for pairs no extractor typed (DESIGN.md §5). `get_extractor`
selects an implementation from settings.
"""

from __future__ import annotations

import json
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from ..config import Settings, settings
from ..telemetry import metrics
from ..telemetry.logging import logger

_CAP_SPAN = re.compile(r"\b[A-Z][a-zA-Z0-9]*(?:\s+[A-Z][a-zA-Z0-9]*)*\b")

# The §5 base relation types, stored as one undirected edge per entity pair. A deployment can
# name more (`RELATION_LABELS` in the environment); those are stored directed, one edge per type
# (`entities.relation_edge`).
RELATION_LABELS = ("caused_by", "occurred_during", "subtopic_of", "associated_with")
DEFAULT_RELATION = "associated_with"


def coerce_relation(label: str, allowed: Sequence[str] = RELATION_LABELS) -> str:
    """Map a raw relation label to one of `allowed` (generic fallback otherwise)."""
    norm = label.strip().lower().replace(" ", "_").replace("-", "_")
    return norm if norm in allowed else DEFAULT_RELATION

# Map spaCy entity labels → our §5 label set.
_SPACY_LABELS = {
    "PERSON": "Person",
    "ORG": "Organization",
    "GPE": "Location",
    "LOC": "Location",
    "FAC": "Location",
    "EVENT": "Event",
    "PRODUCT": "Object",
    "WORK_OF_ART": "Object",
}
# spaCy also tags quantities and times. They are values, not things to link memories by.
_SPACY_VALUE_LABELS = frozenset(
    {"CARDINAL", "DATE", "MONEY", "ORDINAL", "PERCENT", "QUANTITY", "TIME"}
)
# A spaced dash ("Acme Corp — revenue: ...") usually sets off a heading or field name, and the
# model often misses a name right before one. A spaced slash ("Acme / Globex") sets two names
# side by side, which the model takes for one. Read both as a sentence break.
_SEPARATOR = re.compile(r" [—–/] ")
# Business and finance shorthand spaCy takes for organizations. Matched exactly (case too), so
# an acronym not listed (IBM, SEC) is kept. At the end of a longer name it is trimmed off
# ("Acme CFO" is about Acme); elsewhere in a name it stays ("CRM Dynamics").
_JARGON = frozenset({
    "ARR", "CEO", "CFO", "COO", "CRM", "CTO", "EBITDA", "ERP", "GAAP", "IP", "KPI", "LOI",
    "MRR", "MSA", "NDA", "NRR", "Q&A", "SOW", "SaaS",
})
# Document words it takes for organizations. Dropped only when they are the whole name, so
# "Acme Asset Management" is kept.
_GENERIC = frozenset({"Letter of Intent", "Management"})
_ARTICLES = frozenset({"A", "An", "The", "a", "an", "the"})
# Job titles it reads into a name ("Acme CFO Jane Doe"). A name of two words or more after one
# is taken for the person; one word ("CFO Partners") leaves the span alone.
_TITLES = frozenset({"CEO", "CFO", "COO", "CTO"})
# Words that belong to the title when they come right before it ("Interim CFO Jane Doe").
_TITLE_LEADS = _TITLES | _ARTICLES | frozenset(
    {"&", "Acting", "Chief", "Co", "Deputy", "Former", "Incoming", "Interim", "New", "and"}
)
_PERIOD = re.compile(r"(?:FY|Q[1-4])(?: ?(?:\d{2}|\d{4}))?")  # FY, FY2025, Q4, Q4 25


# "Acme's" and "Acme Foods'" (straight or curly apostrophe).
_POSSESSIVE = re.compile(r"(?:['\u2019]s|(?<=[sS])['\u2019])$")


def strip_possessive(name: str) -> str:
    """`name` without a trailing possessive ending."""
    return _POSSESSIVE.sub("", name.strip()).strip()


def _listed_names(span: str) -> list[str]:
    """The names in a span the model read as one: "Acme Foods, Globex Retail" is two. Split
    only when every part is two words or more, which leaves "Acme, Inc." and a firm named for
    its partners ("Skadden, Arps, Slate") whole."""
    parts = span.split(", ")
    return parts if all(len(part.split()) > 1 for part in parts) else [span]


def _split_at_title(span: str) -> list[tuple[str, str | None]]:
    """(name span, label) pairs: "Acme CFO Jane Doe" is "Acme" and the person "Jane Doe". A
    label of None keeps the model's."""
    words = span.split()
    for i, word in enumerate(words):
        after = words[i + 1 :]
        if word in _TITLES and len(after) > 1 and all(
            w[:1].isupper() and w not in _JARGON for w in after[:2]
        ):
            before = words[:i]
            while before and before[-1] in _TITLE_LEADS:
                before.pop()
            return [(" ".join(before), None), (" ".join(after), "Person")]
    return [(span, None)]


def _entity_name(span: str) -> str | None:
    """The name in a span, without a possessive ending, trailing shorthand or a bracket the
    model cut off ("Acme (Series"). None if nothing but an article, shorthand, a reporting
    period or a document word is there."""
    if span.count("(") > span.count(")"):
        span = span.rpartition("(")[0]
    words = strip_possessive(span).split()
    keep = 2 if words and words[0] in _ARTICLES else 1  # never trim down to the article
    while len(words) > keep and (words[-1] in _JARGON or _PERIOD.fullmatch(words[-1])):
        words.pop()
    name = strip_possessive(" ".join(words))
    parts = name.split()
    bare = " ".join(parts[1:] if parts and parts[0] in _ARTICLES else parts)
    if not bare or bare in _JARGON or bare in _GENERIC or _PERIOD.fullmatch(bare):
        return None
    return name


@dataclass(frozen=True)
class ExtractedEntity:
    name: str
    label: str


@dataclass(frozen=True)
class ExtractedRelation:
    source: str  # entity name
    target: str  # entity name
    relationship: str  # a base type, or a configured one read source → target


@runtime_checkable
class Extractor(Protocol):
    """Optional attribute `io_bound: bool` — True when `extract` mostly waits on the network
    (an LLM call), so the batched graph pass may run memories concurrently (IN-7). It is kept
    off the Protocol's required members so extractors that predate it still satisfy
    `isinstance`; read it via `is_io_bound`, which treats a missing attribute as I/O-bound
    (the pre-flag behavior). CPU-bound extractors should declare False: under the GIL, threads
    only contend (spaCy measured 3x slower at 8 threads than at 1)."""

    name: str

    def extract(self, text: str) -> list[ExtractedEntity]: ...

    def extract_relations(
        self, text: str, entities: Sequence[ExtractedEntity]
    ) -> list[ExtractedRelation]: ...


class FakeExtractor:
    """Deterministic: capitalized spans → entities (label `Concept`). No models."""

    io_bound = False

    def __init__(self) -> None:
        self.name = "fake-caps"

    def extract(self, text: str) -> list[ExtractedEntity]:
        seen: dict[str, ExtractedEntity] = {}
        for match in _CAP_SPAN.findall(text):
            span = match.strip()
            if len(span) > 1 and span not in seen:
                seen[span] = ExtractedEntity(name=span, label="Concept")
        return list(seen.values())

    def extract_relations(
        self, text: str, entities: Sequence[ExtractedEntity]
    ) -> list[ExtractedRelation]:
        return []  # untyped: store path falls back to co-occurrence


class SpacyExtractor:
    """spaCy NER (tier A; behind the `extraction-spacy` extra). No typed relations.

    Quantities, times, business shorthand and a few document words are dropped; a possessive
    ending, trailing shorthand or a cut-off bracket is not part of a name; a comma list of names
    is split, as is a name at a job title; and a spaced dash or slash is read as a sentence
    break. The pipeline is injectable so that logic
    is testable without spaCy."""

    io_bound = False

    def __init__(self, model: str = "en_core_web_sm", *, nlp: Any | None = None) -> None:
        self._nlp = nlp or _load_spacy(model)
        self.name = f"spacy:{model}"

    def extract(self, text: str) -> list[ExtractedEntity]:
        seen: dict[tuple[str, str], ExtractedEntity] = {}
        for ent in self._nlp(_SEPARATOR.sub(". ", text)).ents:
            if ent.label_ in _SPACY_VALUE_LABELS:
                continue
            label = _SPACY_LABELS.get(ent.label_, "Concept")
            for listed in _listed_names(ent.text):
                for span, titled in _split_at_title(listed):
                    name = _entity_name(span)
                    if name is not None:
                        kind = titled or label
                        seen.setdefault((name, kind), ExtractedEntity(name=name, label=kind))
        return list(seen.values())

    def extract_relations(
        self, text: str, entities: Sequence[ExtractedEntity]
    ) -> list[ExtractedRelation]:
        return []


def _dedupe_entities(entities: Iterable[ExtractedEntity]) -> list[ExtractedEntity]:
    seen: dict[tuple[str, str], ExtractedEntity] = {}
    for ent in entities:
        seen.setdefault((ent.name, ent.label), ent)
    return list(seen.values())


# Injectable seams so the torch/LLM tiers are testable without torch or a key.
RelationFn = Callable[[str, list[str], list[str]], list[tuple[str, str, str]]]


class GlinerExtractor:
    """Tier B — GLiNER zero-shot NER + GLiREL typed relations (the `extraction`
    extra; torch, kept out of CI). The NER model and relation function are
    injectable so the logic is testable with deterministic fakes."""

    io_bound = False

    def __init__(
        self,
        model: str = "urchade/gliner_mediumv2.1",
        *,
        ner: Any | None = None,
        relation_fn: RelationFn | None = None,
        entity_labels: Sequence[str] = (),
        relation_labels: Sequence[str] = (),
        threshold: float = 0.5,
    ) -> None:
        self.name = f"gliner:{model}"
        self._ner = ner or _load_gliner(model)
        self._relation_fn = relation_fn or _load_glirel()
        self.entity_labels = list(entity_labels) or ["Person", "Organization", "Location"]
        self.relation_labels = list(relation_labels) or list(RELATION_LABELS)
        self.threshold = threshold

    def extract(self, text: str) -> list[ExtractedEntity]:
        spans = self._ner.predict_entities(text, self.entity_labels, threshold=self.threshold)
        return _dedupe_entities(
            ExtractedEntity(name=s["text"], label=s.get("label", "Concept")) for s in spans
        )

    def extract_relations(
        self, text: str, entities: Sequence[ExtractedEntity]
    ) -> list[ExtractedRelation]:
        names = [e.name for e in entities]
        return [
            ExtractedRelation(src, tgt, coerce_relation(rel, self.relation_labels))
            for src, tgt, rel in self._relation_fn(text, names, self.relation_labels)
            if src != tgt
        ]


_HAIKU_SYSTEM = (
    "You extract a knowledge graph from text. Return ONLY JSON of the form "
    '{{"entities": [{{"name": str, "label": str}}], '
    '"relations": [{{"source": str, "target": str, "relationship": str}}]}}. '
    "Use these entity labels: {labels}. Use these relationship labels: {relations}. "
    "Names in relations must match extracted entity names. No prose, no code fences."
)
_HAIKU_BATCH_SYSTEM = (
    "You extract a knowledge graph from each numbered passage below. Return ONLY JSON of the "
    'form {{"items": [{{"index": int, "entities": [{{"name": str, "label": str}}], '
    '"relations": [{{"source": str, "target": str, "relationship": str}}]}}]}} '
    "with one entry for every input index (1..N). "
    "Use these entity labels: {labels}. Use these relationship labels: {relations}. "
    "Names in relations must match extracted entity names in that same item. "
    "No prose, no code fences."
)
# Added only when the deployment names its own types: the base ones are stored undirected.
_HAIKU_DIRECTION = (
    ' Read each relation as source, relationship, target: "A owns B" has source A and target B. '
    "Use the most specific relationship label that the text supports."
)
_HAIKU_CACHE_MAX = 2048
_HAIKU_BATCH_MIN_MAX_TOKENS = 4096


class HaikuExtractor:
    """Tier C — LLM extraction via a `Generator` (keyless in CI via `FakeGenerator`).
    One LLM call per text serves both `extract` and `extract_relations` (cached).
    During bulk writes (`write_entities_many`), `extract_batch` packs up to
    `settings.extraction_batch_size` passages per LLM call and falls back per-item for
    any missing/truncated entry."""

    io_bound = True

    def __init__(
        self,
        generator: Any | None = None,
        *,
        entity_labels: Sequence[str] = (),
        relation_labels: Sequence[str] = (),
        max_tokens: int = 2048,
        max_cache_size: int = _HAIKU_CACHE_MAX,
    ) -> None:
        self.name = "haiku"
        self._gen = generator
        self.entity_labels = list(entity_labels) or [
            "Person", "Organization", "Location", "Event", "Object", "Concept",
        ]
        self.relation_labels = list(relation_labels) or list(RELATION_LABELS)
        self.max_tokens = max_tokens
        self._max_cache_size = max_cache_size
        # Bounded per-text LRU cache so `extract` + `extract_relations` for one memory share a
        # single LLM call without growing unboundedly across a long-lived server process.
        self._cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def _generator(self) -> Any:
        with self._lock:
            if self._gen is None:
                from ..generation import get_generator

                self._gen = get_generator()
            return self._gen

    def _system_prompt(self, template: str) -> str:
        system = template.format(
            labels=", ".join(self.entity_labels), relations=", ".join(self.relation_labels)
        )
        if not set(self.relation_labels) <= set(RELATION_LABELS):
            system += _HAIKU_DIRECTION
        return system

    def _cache_get(self, text: str) -> dict[str, Any] | None:
        with self._lock:
            data = self._cache.get(text)
            if data is not None:
                self._cache.move_to_end(text)
            return data

    def _cache_put(self, text: str, data: dict[str, Any]) -> None:
        if self._max_cache_size <= 0:
            return
        with self._lock:
            self._cache[text] = data
            self._cache.move_to_end(text)
            while len(self._cache) > self._max_cache_size:
                self._cache.popitem(last=False)

    def _call(self, text: str) -> dict[str, Any]:
        cached = self._cache_get(text)
        if cached is not None:
            return cached
        system = self._system_prompt(_HAIKU_SYSTEM)
        raw = self._generator().complete(text, system=system, max_tokens=self.max_tokens)
        data = _parse_json_object(raw)
        if getattr(raw, "truncated", False):
            # A cut-off reply fails to parse as a whole; the entity list comes first, so it
            # usually survives intact. Relations after the cut are lost.
            metrics.emit("degraded", op="extract", reason="truncated")
            logger.warning("haiku extraction cut off at max_tokens",
                           extra={"max_tokens": self.max_tokens})
            data = data or _salvage_entities(raw)
        self._cache_put(text, data)
        return data

    def _safe_call(self, text: str) -> dict[str, Any]:
        try:
            return self._call(text)
        except Exception as exc:  # noqa: BLE001 — degrade on any extractor fault, never break ingest
            logger.warning("entity extraction failed; skipping this memory's entities",
                           extra={"reason": type(exc).__name__, "detail": str(exc)})
            return {}

    def _call_chunk(self, chunk: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Extract a chunk of unique uncached texts in one LLM call, falling back per item
        for any index the batch dropped, truncated, or failed on."""
        if len(chunk) == 1:
            return {chunk[0]: self._safe_call(chunk[0])}
        system = self._system_prompt(_HAIKU_BATCH_SYSTEM)
        prompt = "\n\n".join(f"[{i}] {text}" for i, text in enumerate(chunk, start=1))
        batch_max_tokens = max(self.max_tokens, _HAIKU_BATCH_MIN_MAX_TOKENS)
        parsed: dict[int, dict[str, Any]] = {}
        try:
            raw = self._generator().complete(prompt, system=system, max_tokens=batch_max_tokens)
            truncated = bool(getattr(raw, "truncated", False))
            if truncated:
                metrics.emit("degraded", op="extract", reason="truncated")
                logger.warning("haiku batch extraction cut off; falling back per item",
                               extra={"batch_size": len(chunk), "max_tokens": batch_max_tokens})
            else:
                obj = _parse_json_object(raw)
                items = obj.get("items")
                if isinstance(items, list):
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        idx = item.get("index")
                        if (
                            isinstance(idx, int)
                            and not isinstance(idx, bool)
                            and 1 <= idx <= len(chunk)
                        ):
                            parsed[idx] = {
                                "entities": item.get("entities", []),
                                "relations": item.get("relations", []),
                            }
        except Exception as exc:  # noqa: BLE001 — batch fault falls back per item
            logger.warning("haiku batch extraction failed; falling back per item",
                           extra={"batch_size": len(chunk), "reason": type(exc).__name__,
                                  "detail": str(exc)})

        results: dict[str, dict[str, Any]] = {}
        for i, text in enumerate(chunk, start=1):
            data = parsed.get(i)
            if data is not None:
                self._cache_put(text, data)
                results[text] = data
            else:
                results[text] = self._safe_call(text)
        return results

    def _entities_from(self, data: dict[str, Any]) -> list[ExtractedEntity]:
        ents = (
            ExtractedEntity(name=str(e["name"]), label=str(e.get("label", "Concept")))
            for e in data.get("entities", [])
            if isinstance(e, dict) and e.get("name")
        )
        return _dedupe_entities(ents)

    def _relations_from(self, data: dict[str, Any]) -> list[ExtractedRelation]:
        out: list[ExtractedRelation] = []
        for r in data.get("relations", []):
            if isinstance(r, dict) and r.get("source") and r.get("target"):
                src, tgt = str(r["source"]), str(r["target"])
                if src != tgt:
                    label = coerce_relation(str(r.get("relationship", "")), self.relation_labels)
                    out.append(ExtractedRelation(src, tgt, label))
        return out

    def extract(self, text: str) -> list[ExtractedEntity]:
        return self._entities_from(self._call(text))

    def extract_relations(
        self, text: str, entities: Sequence[ExtractedEntity]
    ) -> list[ExtractedRelation]:
        return self._relations_from(self._call(text))

    def extract_batch(
        self,
        texts: Sequence[str],
        *,
        batch_size: int | None = None,
        concurrency: int | None = None,
    ) -> list[tuple[list[ExtractedEntity], list[ExtractedRelation]]]:
        """Extract entities + relations for every text in `texts`, packing up to `batch_size`
        uncached passages per LLM call and running chunks concurrently."""
        if not texts:
            return []
        bs = batch_size if batch_size is not None else settings.extraction_batch_size
        workers = concurrency if concurrency is not None else settings.extraction_concurrency
        by_text: dict[str, dict[str, Any]] = {}
        uncached: list[str] = []
        for text in dict.fromkeys(texts):
            cached = self._cache_get(text)
            if cached is not None:
                by_text[text] = cached
            else:
                uncached.append(text)
        if uncached:
            step = max(1, bs)
            chunks = [uncached[i : i + step] for i in range(0, len(uncached), step)]
            if len(chunks) == 1 or workers <= 1:
                for chunk in chunks:
                    by_text.update(self._call_chunk(chunk))
            else:
                with ThreadPoolExecutor(max_workers=min(workers, len(chunks))) as executor:
                    for chunk_res in executor.map(self._call_chunk, chunks):
                        by_text.update(chunk_res)
        return [
            (
                self._entities_from(by_text.get(text, {})),
                self._relations_from(by_text.get(text, {})),
            )
            for text in texts
        ]


class LayeredExtractor:
    """The §8 Stage 2 A→B→C chain: a base NER tier (spaCy/fake), a GLiNER fill,
    and a Haiku tier that fires only when the cheaper tiers come up short."""

    def __init__(
        self,
        base: Extractor,
        gliner: Extractor | None = None,
        haiku: Extractor | None = None,
        *,
        escalate_below: int = 1,
    ) -> None:
        self.name = "layered"
        self.base = base
        self.gliner = gliner
        self.haiku = haiku
        self.escalate_below = escalate_below

    @property
    def io_bound(self) -> bool:
        # Any tier that may block on the network (normally the Haiku escalation) makes the chain
        # worth threading; a spaCy/GLiNER-only chain is CPU-bound.
        return any(is_io_bound(t) for t in (self.base, self.gliner, self.haiku) if t is not None)

    def _cheap_entities(self, text: str) -> list[ExtractedEntity]:
        ents = list(self.base.extract(text))
        if self.gliner is not None:
            ents += self.gliner.extract(text)
        return _dedupe_entities(ents)

    def extract(self, text: str) -> list[ExtractedEntity]:
        ents = self._cheap_entities(text)
        if self.haiku is not None and len(ents) < self.escalate_below:
            ents = _dedupe_entities([*ents, *self.haiku.extract(text)])
        return ents

    def extract_relations(
        self, text: str, entities: Sequence[ExtractedEntity]
    ) -> list[ExtractedRelation]:
        rels: list[ExtractedRelation] = []
        if self.gliner is not None:
            rels += self.gliner.extract_relations(text, entities)
        if not rels and self.haiku is not None:
            rels += self.haiku.extract_relations(text, entities)
        seen: dict[tuple[str, str, str], ExtractedRelation] = {}
        for r in rels:
            seen.setdefault((r.source, r.target, r.relationship), r)
        return list(seen.values())


def is_io_bound(extractor: Extractor) -> bool:
    """Whether `extractor` benefits from concurrent extraction (see `Extractor.io_bound`)."""
    return bool(getattr(extractor, "io_bound", True))


class SerializedExtractor:
    """Lets threads share a CPU-bound extractor: calls take a lock, so the models run one at
    a time (they contend under the GIL anyway) while the DB round trips overlap."""

    io_bound = False

    def __init__(self, inner: Extractor) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self.name = inner.name

    def extract(self, text: str) -> list[ExtractedEntity]:
        with self._lock:
            return self._inner.extract(text)

    def extract_relations(
        self, text: str, entities: Sequence[ExtractedEntity]
    ) -> list[ExtractedRelation]:
        with self._lock:
            return self._inner.extract_relations(text, entities)

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._inner, attr)


def serialize_if_cpu_bound(extractor: Extractor) -> Extractor:
    """`extractor` behind one lock if it is CPU-bound; I/O-bound and already wrapped ones
    pass through."""
    if is_io_bound(extractor):
        return extractor
    if isinstance(extractor, SerializedExtractor):
        return extractor
    return SerializedExtractor(extractor)


def _parse_json_object(raw: str) -> dict[str, Any]:
    """Best-effort parse of a JSON object from an LLM response (tolerates fences)."""
    if not raw:
        return {}
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{") :] if "{" in text else text
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end < start:
        return {}
    try:
        obj = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return {}
    return obj if isinstance(obj, dict) else {}


_ENTITIES_KEY = re.compile(r'"entities"\s*:\s*\[')


def _salvage_entities(raw: str) -> dict[str, Any]:
    """The complete `"entities"` array of a reply cut off later on, or {}."""
    found = _ENTITIES_KEY.search(raw)
    if found is None:
        return {}
    try:
        ents, _ = json.JSONDecoder().raw_decode(raw, found.end() - 1)
    except json.JSONDecodeError:
        return {}
    return {"entities": ents} if isinstance(ents, list) else {}


def _load_spacy(model: str) -> Any:  # pragma: no cover - needs the extra
    try:
        import spacy
    except ImportError as exc:
        raise RuntimeError(
            "SpacyExtractor needs the 'extraction-spacy' extra (spacy)."
        ) from exc
    return spacy.load(model)


def _load_gliner(model: str) -> Any:  # pragma: no cover - needs the extra + torch
    try:
        from gliner import GLiNER
    except ImportError as exc:
        raise RuntimeError("GlinerExtractor needs the 'extraction' extra (gliner).") from exc
    return GLiNER.from_pretrained(model)


# GLiREL's own word splitter, so punctuation is not glued to a name ("Acme." is two tokens).
_GLIREL_TOKEN = re.compile(r"\w+(?:[-_]\w+)*|\S")
# GLiREL scores every pair: stated relations mostly over 0.5, unrelated names mostly under 0.3.
_GLIREL_THRESHOLD = 0.5


def _glirel_spans(
    text: str, names: Sequence[str], max_tokens: int
) -> tuple[list[str], dict[tuple[int, int], str]]:
    """The first `max_tokens` tokens of `text`, and the first free mention of each name in them
    as (first token, last token). Longer names go first, so "Acme" is not found inside "Acme
    Corp". A name with no mention of its own, on token boundaries, is left out."""
    tokens = list(_GLIREL_TOKEN.finditer(text))[:max_tokens]
    starts = {m.start(): i for i, m in enumerate(tokens)}
    ends = {m.end(): i for i, m in enumerate(tokens)}
    spans: dict[tuple[int, int], str] = {}
    taken: set[int] = set()
    for name in sorted(dict.fromkeys(filter(None, names)), key=len, reverse=True):
        for found in re.finditer(re.escape(name), text):
            if found.start() not in starts or found.end() not in ends:
                continue
            first, last = starts[found.start()], ends[found.end()]
            if taken.isdisjoint(range(first, last + 1)):
                spans[(first, last)] = name
                taken.update(range(first, last + 1))
                break
    return [m.group() for m in tokens], spans


def _load_glirel() -> RelationFn:
    try:
        from glirel import GLiREL
        from huggingface_hub import snapshot_download
    except ImportError as exc:
        raise RuntimeError("GLiREL relations need the 'extraction' extra (glirel).") from exc

    class _GLiREL(GLiREL):  # type: ignore[misc]
        # glirel 1.2.1 requires these two, and huggingface-hub 1.0+ drops them even when they are
        # given to `from_pretrained`. Fixed upstream but not released (jackboyla/GLiREL#28).
        @classmethod
        def _from_pretrained(cls, **kwargs: Any) -> Any:
            return super()._from_pretrained(
                **{"proxies": None, "resume_download": None, **kwargs}
            )

    # Loaded from its folder: given the repo name, huggingface-hub looks online for a `config.json`
    # the repo doesn't have, so a cached model would not load with HF_HUB_OFFLINE=1.
    folder = snapshot_download(
        "jackboyla/glirel-large-v0", allow_patterns=["glirel_config.json", "pytorch_model.bin"]
    )
    model = _GLiREL.from_pretrained(folder)

    def _fn(text: str, names: list[str], labels: list[str]) -> list[tuple[str, str, str]]:
        tokens, spans = _glirel_spans(text, names, model.config.max_len)
        if len(spans) < 2:
            return []
        ner = [[start, end, "ENTITY", name] for (start, end), name in spans.items()]
        results = model.predict_relations(
            tokens, labels, threshold=_GLIREL_THRESHOLD, ner=ner, top_k=1
        )
        # Positions come back with an exclusive end.
        return [
            (
                spans[(r["head_pos"][0], r["head_pos"][1] - 1)],
                spans[(r["tail_pos"][0], r["tail_pos"][1] - 1)],
                r["label"],
            )
            for r in results
        ]

    return _fn


def get_extractor(config: Settings | None = None) -> Extractor:
    """Build the configured extractor (DESIGN.md §8 Stage 2)."""
    cfg = config or settings
    provider = cfg.extraction_provider
    if provider == "fake":
        return FakeExtractor()
    if provider == "spacy":
        return SpacyExtractor(model=cfg.spacy_model)
    if provider == "gliner":
        return GlinerExtractor(
            model=cfg.gliner_model,
            entity_labels=cfg.gliner_entity_labels,
            relation_labels=cfg.relation_labels,
        )
    if provider == "haiku":
        return HaikuExtractor(
            entity_labels=cfg.gliner_entity_labels, relation_labels=cfg.relation_labels
        )
    return LayeredExtractor(
        base=SpacyExtractor(model=cfg.spacy_model),
        gliner=GlinerExtractor(
            model=cfg.gliner_model,
            entity_labels=cfg.gliner_entity_labels,
            relation_labels=cfg.relation_labels,
        ),
        haiku=HaikuExtractor(
            entity_labels=cfg.gliner_entity_labels, relation_labels=cfg.relation_labels
        ),
        escalate_below=cfg.extraction_escalate_below,
    )


def cooccurring_pairs(
    entities: Sequence[ExtractedEntity], *, max_pairs: int | None = None,
) -> list[tuple[ExtractedEntity, ExtractedEntity]]:
    """Unordered entity pairs that co-occur in one memory → `relates_to` edges (§5).

    `max_pairs` (IN-3) bounds the all-pairs blow-up: a turn with E entities otherwise yields
    E(E−1)/2 pairs, which is both an ingestion cost and graph noise. When set, at most
    `max_pairs` pairs are generated (early return), so dense turns are down-sampled rather than
    minting hundreds of low-signal `associated_with` edges. Ordinary turns (small E) are
    unaffected."""
    pairs: list[tuple[ExtractedEntity, ExtractedEntity]] = []
    for i in range(len(entities)):
        for j in range(i + 1, len(entities)):
            pairs.append((entities[i], entities[j]))
            if max_pairs is not None and len(pairs) >= max_pairs:
                return pairs
    return pairs
