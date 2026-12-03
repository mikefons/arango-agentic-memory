"""The TypeScript client's schema must match the API (packages/client/openapi.json)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "export_openapi.py"


def test_committed_client_schema_is_current() -> None:
    spec = importlib.util.spec_from_file_location("export_openapi", _SCRIPT)
    assert spec and spec.loader
    export = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(export)

    assert export.OUTPUT.read_text() == export.render(), (
        "stale client schema: run `python scripts/export_openapi.py` in core/, "
        "then `npm run generate` in packages/client/"
    )
