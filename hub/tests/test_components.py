from __future__ import annotations

import json
from pathlib import Path

import pytest

from arango_memory_hub.components import keep_ids
from arango_memory_hub.facts import Component, Package
from arango_memory_hub.hub_file import HubFile, StatedComponent
from arango_memory_hub.read.repository import read_repository
from arango_memory_hub.read.services import address

from .repo_builder import git, make_repo

THIS_REPOSITORY = Path(__file__).resolve().parents[2]


def test_this_repositorys_components_are_found() -> None:
    named = HubFile(components=[StatedComponent(path="examples/mcp-memory", name="MCP example")])
    facts = read_repository(THIS_REPOSITORY, name="here", hub_file=named)
    assert {c.path: c.kind for c in facts.components} == {
        "core": "service",
        "examples/diligence-room": "app",
        "examples/mcp-memory": "app",
        "examples/vercel-agent": "app",
        "hub": "service",
        "packages/client": "library",
        "packages/vercel": "library",
    }
    assert facts == read_repository(THIS_REPOSITORY, name="here", hub_file=named)


def test_signs_of_a_component(tmp_path: Path) -> None:
    facts = read_repository(
        make_repo(
            tmp_path / "r",
            {
                "billing/Dockerfile": "FROM x",
                "billing/app/main.py": "x = 1",
                "worker/main.py": "x = 1",
                "deploy/Dockerfile.proxy": "FROM nginx",
                "tools/pyproject.toml": "[tool.ruff]\nline-length = 100\n",
                "compose.yaml": """
services:
  api:
    build: {context: ., dockerfile: billing/Dockerfile}
    environment: [ "MODE=fast", "ORDERS_URL=http://user:pw@orders:8000/v1?key=s3cret" ]
  worker:
    build: ./worker
    environment:
      BILLING_ADDR: billing:9000
      CACHE: ${CACHE_URL:-http://cache:6379}
  db: {image: postgres}
""",
                "k8s/orders.yaml": """
apiVersion: apps/v1
kind: Deployment
metadata: {name: orders}
spec:
  template:
    spec:
      containers:
        - env:
            - {name: BILLING_ADDR, value: "billing:9000"}
            - {name: TOKEN, valueFrom: {secretKeyRef: {name: t, key: k}}}
---
apiVersion: v1
kind: Service
metadata: {name: orders}
""",
            },
        )
    )
    assert {c.path: (c.id, c.kind) for c in facts.components} == {
        "billing": ("dir:billing", "service"),
        "worker": ("dir:worker", "service"),
    }
    assert {(s.source, s.name): (s.component, s.addresses) for s in facts.services} == {
        ("compose", "api"): ("billing", {"ORDERS_URL": "orders:8000"}),
        ("compose", "worker"): (
            "worker", {"BILLING_ADDR": "billing:9000", "CACHE": "cache:6379"},
        ),
        ("compose", "db"): (None, {}),
        ("kubernetes", "orders"): (None, {"BILLING_ADDR": "billing:9000"}),
    }  # fmt: skip
    assert "s3cret" not in facts.model_dump_json() and "pw@" not in facts.model_dump_json()


@pytest.mark.parametrize("value", ["fast", "some text", "sk-12345", 8080, None, "postgres://u:p@db/x"])
def test_only_service_addresses_are_kept(value: object) -> None:
    assert address(value) is None


def test_a_moved_or_described_component_keeps_its_id(tmp_path: Path) -> None:
    root = make_repo(
        tmp_path / "r",
        {
            "svc/Dockerfile": "FROM x",
            "svc/main.py": "x = 1",
            "ui/package.json": json.dumps({"name": "@acme/ui"}),
        },
    )
    first = read_repository(root).components

    # A manifest appears in one, and the other one moves.
    (root / "svc" / "pyproject.toml").write_text('[project]\nname = "billing"\n')
    (root / "packages").mkdir()
    git(root, "mv", "ui", "packages/ui")
    git(root, "add", "-A")
    second, missing = keep_ids(first, read_repository(root).components)
    assert {c.path: c.id for c in second} == {
        "packages/ui": "pkg:npm/@acme/ui", "svc": "dir:svc",
    }  # fmt: skip
    assert missing == []

    # Now the described one moves too, and is recognized by the package name it gained.
    git(root, "mv", "svc", "billing")
    third, missing = keep_ids(second, read_repository(root).components)
    assert {c.path: c.id for c in third} == {
        "billing": "dir:svc", "packages/ui": "pkg:npm/@acme/ui",
    }  # fmt: skip
    assert missing == []


def _component(path: str, package: str | None = None, stated: str | None = None) -> Component:
    packages = [Package(ecosystem="npm", name=package)] if package else []
    identity = stated or (f"pkg:npm/{package}" if package else f"dir:{path}")
    return Component(
        id=identity, path=path, name=path, kind="app", found_by=[], packages=packages,
        stated_id=stated,
    )  # fmt: skip


def test_ids_never_collide_or_pass_to_the_wrong_component() -> None:
    known = [_component("a", "app"), _component("gone", "gone")]

    # A copy beside the original does not take its id.
    kept, missing = keep_ids(known, [_component("a", "app"), _component("b", "app")])
    assert [(c.path, c.id) for c in kept] == [("a", "pkg:npm/app"), ("b", "dir:b")]
    assert [c.id for c in missing] == ["pkg:npm/gone"]

    # Two copies and no original: neither is chosen.
    kept, missing = keep_ids(known, [_component("x", "app"), _component("y", "app")])
    assert {c.id for c in kept}.isdisjoint(c.id for c in known)
    assert len({c.id for c in kept}) == 2
    assert len(missing) == 2

    # A stated id wins over the folder.
    known = [_component("a", stated="billing"), _component("b")]
    kept, _ = keep_ids(known, [_component("a"), _component("b", stated="billing")])
    assert {c.path: c.id for c in kept}["b"] == "billing"
