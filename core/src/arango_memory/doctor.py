"""`ops doctor`: one read-only health report for a deployment.

Each check looks at one thing an operator would otherwise find with a separate command or
an ad-hoc query, and says ok / warn / fail with a hint at the fix. Nothing is created,
changed or deleted, so the doctor can run against production at any time.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal, cast

from arango.cursor import Cursor
from arango.database import StandardDatabase
from arango.exceptions import AQLQueryExecuteError

from .config import Settings, settings
from .embedding import Embedder
from .lifecycle.decay import decay_sweep
from .models import utcnow_iso
from .schema.collections import (
    DEAD_LETTER_COLLECTION,
    DOCUMENT_COLLECTIONS,
    EDGE_COLLECTIONS,
    GRAPH_NAME,
    SEARCH_VIEW,
    STALE_VECTOR_ENTRY,
    WRITE_QUEUE_COLLECTION,
    has_vector_index,
    vector_training_threshold,
)
from .schema.migrations import MIGRATIONS, recorded_version

Status = Literal["ok", "warn", "fail"]

# A queued write older than this means the worker is not keeping up (or not running).
QUEUE_STALE_SECONDS = 600.0
# Share of live episodic memories past the decay floor above which the sweep looks unscheduled.
DECAY_BACKLOG_WARN = 0.10
# Share of live entities no memory mentions above which the graph is worth a look.
ORPHAN_WARN = 0.05


@dataclass
class Check:
    name: str
    status: Status
    detail: str
    hint: str = ""


def _scalar(db: StandardDatabase, query: str, bind_vars: dict[str, Any] | None = None) -> Any:
    return next(iter(cast(Cursor, db.aql.execute(query, bind_vars=bind_vars or {}))), None)


def _age_seconds(iso: str | None, now: str) -> float | None:
    if not iso:
        return None
    return (datetime.fromisoformat(now) - datetime.fromisoformat(iso)).total_seconds()


def _fmt_age(seconds: float) -> str:
    if seconds < 120:
        return f"{seconds:.0f} s"
    if seconds < 7200:
        return f"{seconds / 60:.0f} min"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} days"


def check_schema(db: StandardDatabase) -> Check:
    """Collections, view and graph exist, and every migration has been applied."""
    have = {c["name"] for c in cast("list[dict[str, Any]]", db.collections())}
    missing = [c for c in (*DOCUMENT_COLLECTIONS, DEAD_LETTER_COLLECTION, *EDGE_COLLECTIONS)
               if c not in have]
    views = {v["name"] for v in cast("list[dict[str, Any]]", db.views())}
    if SEARCH_VIEW not in views:
        missing.append(f"view {SEARCH_VIEW}")
    if not db.has_graph(GRAPH_NAME):
        missing.append(f"graph {GRAPH_NAME}")
    latest = max((m.version for m in MIGRATIONS), default=0)
    applied = recorded_version(db)
    if missing:
        return Check("schema", "fail", f"missing: {', '.join(missing)}",
                     "start the core once (it creates the schema), or run `python -m "
                     "arango_memory.check`")
    if applied < latest:
        return Check("schema", "fail", f"migrations at v{applied}, code expects v{latest}",
                     "start the core once: it applies pending migrations on startup")
    if applied > latest:
        return Check("schema", "warn", f"migrations at v{applied}, newer than this code "
                     f"(v{latest})", "the database was used by a newer release; upgrade")
    return Check("schema", "ok", f"all collections present, migrations at v{applied}")


def _model_label(embedder: Embedder) -> str:
    if embedder.version == embedder.model:
        return embedder.model
    return f"{embedder.model} (version {embedder.version})"


# Every index entry read back once: all IVF cells probed, no limit short of the whole index.
_PROBE_ALL = """
FOR doc IN memories
  SORT APPROX_NEAR_COSINE(doc.embedding, @qvec, {nProbe: @lists}) DESC
  LIMIT @n
  // LENGTH(doc) reads each document back, which is what fails on a stale entry.
  COLLECT AGGREGATE n = SUM(LENGTH(doc) > 0 ? 1 : 0)
  RETURN n
"""


def find_stale_vector_entry(db: StandardDatabase) -> str | None:
    """The server's message if the vector index holds an entry for a document revision that no
    longer exists, else None. Reads every entry, so its cost grows with the corpus."""
    indexes = cast(list[dict[str, Any]], db.collection("memories").indexes())
    params = next(i for i in indexes if i.get("type") == "vector")["params"]
    bind: dict[str, Any] = {
        "qvec": [1.0] * int(params["dimension"]), "lists": int(params["nLists"]),
        "n": cast(int, db.collection("memories").count()) + 1,
    }
    try:
        list(cast(Cursor, db.aql.execute(_PROBE_ALL, bind_vars=bind)))
    except AQLQueryExecuteError as exc:
        if STALE_VECTOR_ENTRY in str(exc):
            return str(exc)
        raise
    return None


def check_vector_index(db: StandardDatabase, cfg: Settings) -> Check:
    """Whether the vector arm has its index, which reads of large scopes need."""
    if has_vector_index(db):
        stale = find_stale_vector_entry(db)
        if stale:
            return Check("vector index", "fail", f"holds an entry for a missing document: {stale}",
                         "run `arango-memory-ops vector-rebuild`; until then the vector arm "
                         "falls back to an exact scan")
        return Check("vector index", "ok", "trained")
    count = cast(int, db.collection("memories").count())
    need = vector_training_threshold(cfg.vector_n_lists, cfg.vector_train_factor)
    if count < need:
        limit = cfg.vector_exact_max_memories
        scans = limit and cfg.embedding_provider != "fake"
        until = (f"until then reads of up to {limit} memories use an exact scan" if scans
                 else "retrieval uses keyword and graph search until then")
        return Check("vector index", "ok",
                     f"deferred until {need} memories ({count} now); {until}")
    return Check("vector index", "warn", f"missing with {count} memories (threshold {need})",
                 "run `arango-memory-ops vector-diag` for the reason, then `vector-rebuild`")


def check_embeddings(db: StandardDatabase, embedder: Embedder) -> Check:
    """Memories or entities embedded by a different model or version than the configured one."""
    query = ("RETURN COUNT(FOR d IN @@coll FILTER d.invalid_at == null "
             "AND d.embedding_version != @v RETURN 1)")
    stale = {coll: cast(int, _scalar(db, query, {"@coll": coll, "v": embedder.version}))
             for coll in ("memories", "entities")}
    if not any(stale.values()):
        return Check("embeddings", "ok", f"all on {_model_label(embedder)}")
    return Check("embeddings", "warn",
                 f"{stale['memories']} memories and {stale['entities']} entities not on "
                 f"{_model_label(embedder)}; vector search skips them",
                 "run `arango-memory-ops embeddings-migrate`")


def check_write_queue(db: StandardDatabase, cfg: Settings, now: str) -> Check:
    """Writes waiting in the durable queue, and how long the oldest has waited."""
    if cfg.write_queue_backend != "arango":
        return Check("write queue", "ok",
                     "in-memory queue: lives in the core process, not visible from here")
    row = cast("dict[str, Any]", _scalar(db, (
        "LET q = (FOR d IN @@coll RETURN d) "
        "RETURN { n: LENGTH(q), oldest: MIN(q[*].enqueued_at), "
        "expired: LENGTH(FOR d IN q FILTER d.leased_until != null AND d.leased_until < @now "
        "RETURN 1) }"), {"@coll": WRITE_QUEUE_COLLECTION, "now": now}))
    if not row["n"]:
        return Check("write queue", "ok", "empty")
    age = _age_seconds(row["oldest"], now) or 0.0
    detail = f"{row['n']} queued, oldest {_fmt_age(age)}"
    if row["expired"]:
        detail += f", {row['expired']} with an expired lease"
    if age > QUEUE_STALE_SECONDS:
        return Check("write queue", "warn", detail,
                     "check that a core with a running write worker is up "
                     "(`/health` → `write_worker`)")
    return Check("write queue", "ok", detail)


def check_dead_letters(db: StandardDatabase, now: str) -> Check:
    """Writes that ran out of retries (§15)."""
    rows = list(cast(Cursor, db.aql.execute(
        "FOR d IN @@coll SORT d.failed_at RETURN { at: d.failed_at, error: d.error }",
        bind_vars={"@coll": DEAD_LETTER_COLLECTION})))
    if not rows:
        return Check("dead letters", "ok", "none")
    age = _age_seconds(rows[0]["at"], now)
    errors = Counter(str(r["error"] or "").split(":", 1)[0][:60] for r in rows)
    top = "; ".join(f"{e or 'unknown'} ×{n}" for e, n in errors.most_common(3))
    since = f", oldest {_fmt_age(age)} ago" if age is not None else ""
    return Check("dead letters", "warn", f"{len(rows)} failed writes{since}: {top}",
                 "fix the cause, then run `arango-memory-ops replay`")


def check_decay(db: StandardDatabase, cfg: Settings) -> Check:
    """Superseded memories already unread long enough that no sweep has retired."""
    overdue = decay_sweep(db, after_days=cfg.sweep_superseded_after_days, dry_run=True)
    live = cast(int, _scalar(db, "RETURN COUNT(FOR m IN memories FILTER m.type == 'episodic' "
                                 "AND m.invalid_at == null RETURN 1)"))
    if not overdue:
        return Check("decay", "ok", f"no superseded memories due to retire ({live} live)")
    share = overdue / live if live else 0.0
    detail = f"{overdue} of {live} live memories ({share:.0%}) are superseded and due to retire"
    if share > DECAY_BACKLOG_WARN:
        return Check("decay", "warn", detail,
                     "schedule `POST /v1/decay` (see ops.md, Scheduled jobs); retrieval "
                     "already ranks their successors first, the sweep retires them")
    return Check("decay", "ok", detail)


def check_graph(db: StandardDatabase) -> Check:
    """Entities no memory mentions, and edges whose endpoint is gone."""
    row = cast("dict[str, Any]", _scalar(db, (
        "LET live = COUNT(FOR e IN entities FILTER e.invalid_at == null RETURN 1) "
        "LET orphans = COUNT(FOR e IN entities FILTER e.invalid_at == null "
        "  FILTER LENGTH(FOR m IN mentions FILTER m._to == e._id LIMIT 1 RETURN 1) == 0 "
        "  RETURN 1) "
        "LET dangling = COUNT(FOR m IN mentions "
        "  FILTER DOCUMENT(m._from) == null OR DOCUMENT(m._to) == null RETURN 1) "
        "RETURN { live, orphans, dangling }")))
    live, orphans, dangling = row["live"], row["orphans"], row["dangling"]
    detail = f"{live} live entities, {orphans} with no mentions, {dangling} dangling mention edges"
    if dangling:
        return Check("graph", "warn", detail,
                     "dangling edges point at deleted memories or entities; they are skipped "
                     "at read time but signal a partial delete")
    if live and orphans / live > ORPHAN_WARN:
        return Check("graph", "warn", detail,
                     "entities left behind by forgets or merges; harmless to retrieval but "
                     "they count against entity resolution")
    return Check("graph", "ok", detail)


def run_checks(db: StandardDatabase, *, embedder: Embedder,
               cfg: Settings | None = None) -> list[Check]:
    """Run every check. The schema check runs first; if it fails, the rest are skipped, since
    they read collections that may not exist."""
    config = cfg or settings
    now = utcnow_iso()
    schema = check_schema(db)
    if schema.status == "fail":
        return [schema]
    checks: list[tuple[str, Callable[[], Check]]] = [
        ("vector index", lambda: check_vector_index(db, config)),
        ("embeddings", lambda: check_embeddings(db, embedder)),
        ("write queue", lambda: check_write_queue(db, config, now)),
        ("dead letters", lambda: check_dead_letters(db, now)),
        ("decay", lambda: check_decay(db, config)),
        ("graph", lambda: check_graph(db)),
    ]
    results = [schema]
    for name, run in checks:
        try:
            results.append(run())
        except Exception as exc:  # noqa: BLE001 — one broken check must not hide the others
            results.append(Check(name, "fail", f"check errored: {type(exc).__name__}: {exc}"))
    return results


def as_dicts(checks: list[Check]) -> list[dict[str, str]]:
    return [asdict(c) for c in checks]
