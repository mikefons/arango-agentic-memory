"""Tenant/agent-scoped episodic memory listing (DESIGN.md §19).

Direct collection scan over `idx_mem_scope` (`tenant_id`, `agent_id`, `invalid_at`) for
callers that need every stored memory of a set of agents without keyword/embedding bias
(for example, a cross-examination pass reading all specialists' claims). All projections
**exclude embeddings** (§17 inversion defense).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from arango.cursor import Cursor
from arango.database import StandardDatabase

from .models import utcnow_iso

# Public projection — never exposes embeddings (§17).
_PROJECT = """{
    id: m._key,
    text: m.text,
    agent_id: m.agent_id,
    type: m.type,
    kind: m.kind,
    event_time: m.event_time,
    created_at: m.created_at,
    pinned: NOT_NULL(m.pinned, false)
}"""

_LIST = f"""
FOR m IN memories
  FILTER m.tenant_id == @tenant_id AND m.invalid_at == null
  FILTER @agent_ids == null OR m.agent_id IN @agent_ids
  FILTER m.expires_at == null OR m.expires_at > @now
  FILTER @include_observations OR m.kind != "observation"
  SORT m.created_at ASC, m._key ASC
  LIMIT @limit
  RETURN {_PROJECT}
"""


def list_memories(
    db: StandardDatabase,
    *,
    tenant_id: str,
    agent_ids: Sequence[str] | None = None,
    limit: int = 200,
    include_observations: bool = False,
) -> list[dict[str, Any]]:
    """List live memories for a tenant (optionally scoped to `agent_ids`).

    Returns `[]` immediately when `agent_ids` is an explicit empty sequence — never falls
    back to tenant-wide reads when a caller's allow-list filtered everything out.
    """
    if agent_ids is not None and len(agent_ids) == 0:
        return []
    bind: dict[str, Any] = {
        "tenant_id": tenant_id,
        "agent_ids": list(agent_ids) if agent_ids is not None else None,
        "now": utcnow_iso(),
        "include_observations": include_observations,
        "limit": limit,
    }
    return list(cast(Cursor, db.aql.execute(_LIST, bind_vars=bind)))
