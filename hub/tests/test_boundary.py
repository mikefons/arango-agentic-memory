"""The rules that keep the hub additive (docs/CODE_GRAPH.md section 2).

A1, A3, A6 and A7 are here. For A2, this file checks that the hub does not change the core's API or
tools, and CI refuses a pull request that changes both `hub/` and `core/`.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from arango.database import StandardDatabase
from arango_memory.api.app import create_app as create_core_app
from arango_memory.client import ArangoMemoryClient
from arango_memory.config import Settings as CoreSettings
from arango_memory.doctor import as_dicts, run_checks
from arango_memory.embedding import get_embedder
from fastapi.testclient import TestClient

from arango_memory_hub.api.app import create_app as create_hub_app
from arango_memory_hub.config import HubSettings
from arango_memory_hub.schema import PREFIX, uninstall

ROOT = Path(__file__).resolve().parents[2]

_MENTIONS_HUB = re.compile(r"arango[_-]memory[_-]hub|\bhub_|\bHUB_|/hub/|\bproject hub\b", re.I)


def test_a1_core_code_never_mentions_the_hub() -> None:
    sources = [p for p in (ROOT / "core" / "src").rglob("*") if p.suffix in {".py", ".txt", ".md"}]
    assert sources
    assert [str(p) for p in sources if _MENTIONS_HUB.search(p.read_text())] == []


_CORE_SURFACE = """
import asyncio, json, sys
if sys.argv[1] == "with-hub":
    import arango_memory_hub.api.app, arango_memory_hub.cli
from arango_memory.api.app import create_app
from arango_memory.config import Settings
from arango_memory.mcp.server import build_server
tools = asyncio.run(build_server().list_tools())
print(json.dumps([
    create_app().openapi(),
    [t.model_dump(mode="json") for t in tools],
    Settings(_env_file=None).model_dump(mode="json"),
], sort_keys=True))
"""


def test_a2_core_api_tools_and_settings_are_the_same_with_the_hub_loaded() -> None:
    def surface(mode: str) -> str:
        return subprocess.run(
            [sys.executable, "-c", _CORE_SURFACE, mode], capture_output=True, text=True, check=True
        ).stdout

    alone = surface("alone")
    assert len(alone) > 1000
    assert surface("with-hub") == alone


def _core_state(db: StandardDatabase) -> dict[str, Any]:
    """Everything in the database that is not the hub's: structure, and every document."""
    state: dict[str, Any] = {"graphs": sorted(g["name"] for g in db.graphs()), "views": db.views()}
    state["graphs"] = [g for g in state["graphs"] if not g.startswith(PREFIX)]
    for collection in db.collections():
        name = collection["name"]
        if name.startswith((PREFIX, "_")):
            continue
        handle = db.collection(name)
        state[name] = {
            "indexes": sorted(
                (i["name"], i["type"], str(i["fields"])) for i in handle.indexes()
            ),
            "documents": sorted((d["_key"], d["_rev"]) for d in handle.all()),
        }
    return state


def _store(core: TestClient, text: str) -> None:
    response = core.post(
        "/v1/store",
        json={
            "content": text,
            "ctx": {
                "tenant_id": "t", "agent_id": "a", "session_id": "s", "access_level": "write",
            },
            "sync": True,
        },
    )
    assert response.status_code == 200, response.text


def _doctor(db: StandardDatabase, settings: CoreSettings) -> list[dict[str, str]]:
    return as_dicts(run_checks(db, embedder=get_embedder(settings), cfg=settings))


def test_a3_a6_a7_the_core_is_untouched_while_the_hub_runs_and_after_it_is_removed(
    core_settings: CoreSettings, db: StandardDatabase
) -> None:
    with TestClient(create_core_app(ArangoMemoryClient(core_settings))) as core:
        _store(core, "Billing owns invoices.")
        before, report = _core_state(db), _doctor(db, core_settings)
        assert before["memories"]["documents"]

        with TestClient(create_hub_app(HubSettings(_env_file=None), core_settings)) as hub:
            assert hub.get("/ready").status_code == 200
            assert _core_state(db) == before
            _store(core, "Shipping calls billing.")

        # The hub has stopped, and then its data is removed. Memory works throughout.
        _store(core, "Orders moved to Kafka.")
        running = _core_state(db)
        uninstall(db)
        assert _core_state(db) == running
        assert {c["name"] for c in db.collections() if c["name"].startswith(PREFIX)} == set()
        assert [c["name"] for c in _doctor(db, core_settings)] == [c["name"] for c in report]
        assert [c["status"] for c in _doctor(db, core_settings)] == [c["status"] for c in report]
        _store(core, "Refunds need approval.")
