"""Write the OpenAPI schema the TypeScript client's types are generated from.

    python scripts/export_openapi.py          # rewrite packages/client/openapi.json

`tests/test_openapi_schema.py` fails when the committed file is stale.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

OUTPUT = Path(__file__).resolve().parents[2] / "packages" / "client" / "openapi.json"


def _without_defaults(node: Any, *, is_name_map: bool = False) -> Any:
    """Drop `default` keywords: some come from server settings, so they vary by machine."""
    if isinstance(node, list):
        return [_without_defaults(item) for item in node]
    if not isinstance(node, dict):
        return node
    return {
        key: _without_defaults(
            value, is_name_map=not is_name_map and key in {"properties", "schemas"}
        )
        for key, value in node.items()
        if is_name_map or key != "default"
    }


def _refs(node: Any, schemas: dict[str, Any], found: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            name = ref.rsplit("/", 1)[-1]
            if name not in found:
                found.add(name)
                _refs(schemas[name], schemas, found)
        for value in node.values():
            _refs(value, schemas, found)
    elif isinstance(node, list):
        for item in node:
            _refs(item, schemas, found)


def client_schema() -> dict[str, Any]:
    # Imported here: importing the app builds one from the current settings.
    from arango_memory.api.app import create_app

    schema = create_app().openapi()
    schema["info"]["version"] = "0"  # the package version; not part of the API's shape
    schemas = schema["components"]["schemas"]
    sent: set[str] = set()
    returned: set[str] = set()
    for operations in schema["paths"].values():
        for operation in operations.values():
            _refs(operation.get("requestBody", {}), schemas, sent)
            _refs(operation["responses"].get("200", {}), schemas, returned)
    # The server serializes every response field, defaulted or not.
    for name in returned - sent:
        if "properties" in schemas[name]:
            schemas[name]["required"] = sorted(schemas[name]["properties"])
    result: dict[str, Any] = _without_defaults(schema)
    return result


def render() -> str:
    return json.dumps(client_schema(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    # The schema needs no real provider; don't load whatever a local .env selects.
    for name in ("EMBEDDING", "EXTRACTION", "GENERATION", "RERANKER"):
        os.environ[f"{name}_PROVIDER"] = "fake"
    OUTPUT.write_text(render())
    print(f"wrote {OUTPUT}")
