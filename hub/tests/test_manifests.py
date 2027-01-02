from __future__ import annotations

import json
from pathlib import Path

from arango_memory_hub.facts import Dependency, Package
from arango_memory_hub.read.repository import read_repository

from .repo_builder import make_repo


def _read(tmp_path: Path, files: dict[str, str]) -> dict[str, dict[str, Dependency]]:
    facts = read_repository(make_repo(tmp_path / "r", files))
    assert all(f.status == "read" for f in facts.files), facts.files
    return {f.path: {d.name: d for d in f.depends} for f in facts.files}


def test_pyproject_with_uv_sources_and_lock(tmp_path: Path) -> None:
    found = _read(
        tmp_path,
        {
            "svc/pyproject.toml": """
[project]
name = "Acme_Svc"
dependencies = [
    "Acme.Money[fast]>=1.2,<2 ; python_version > '3.10'",
    "tools @ git+https://token@github.com/Acme/Tools.git@v1",
    "httpx",
]
[project.optional-dependencies]
pdf = ["reportlab"]
[dependency-groups]
dev = ["pytest", {include-group = "x"}]
[tool.uv.sources]
acme-money = { path = "../money" }
""",
            "money/pyproject.toml": '[project]\nname = "acme-money"\n',
            "uv.lock": '[[package]]\nname = "httpx"\nversion = "0.28.1"\n'
            '[[package]]\nname = "pytest"\nversion = "8.0"\n'
            '[[package]]\nname = "pytest"\nversion = "9.0"\n',
        },
    )["svc/pyproject.toml"]
    assert found["acme-money"].local == "money"
    assert found["acme-money"].spec == ">=1.2,<2"
    assert found["acme-money"].line == 5
    assert found["tools"].repository == "github.com/acme/tools"
    assert found["httpx"].version == "0.28.1"
    assert (found["reportlab"].group, found["pytest"].group) == ("optional", "dev")
    assert found["pytest"].version is None  # two versions are locked, so neither is claimed
    assert "token" not in str(found)


def test_poetry(tmp_path: Path) -> None:
    found = _read(
        tmp_path,
        {
            "a/pyproject.toml": """
[tool.poetry]
name = "a"
[tool.poetry.dependencies]
python = "^3.11"
requests = "^2.31"
shared = { path = "../shared", develop = true }
extra = { version = "1", optional = true }
[tool.poetry.group.test.dependencies]
pytest = "*"
""",
            "a/poetry.lock": '[[package]]\nname = "requests"\nversion = "2.32.0"\n',
        },
    )["a/pyproject.toml"]
    assert set(found) == {"requests", "shared", "extra", "pytest"}
    assert found["requests"].version == "2.32.0"
    assert found["shared"].local == "shared"
    assert (found["extra"].group, found["pytest"].group) == ("optional", "dev")


def test_requirements_files(tmp_path: Path) -> None:
    facts = read_repository(
        make_repo(
            tmp_path / "r",
            {
                "svc/requirements/base.txt": "--index-url https://user:hunter2@pypi.acme.dev/\n"
                "# a comment\nFlask==3.0 \\\n    --hash=sha256:aa\n-r other.txt\n-e ../../lib\n",
                "svc/requirements-dev.txt": "pytest  # why\n"
                "git+ssh://git@github.com/acme/kit.git@main#egg=acme_kit\n",
                "lib/setup.py": "from setuptools import setup\nimport os\n"
                "setup(name='acme-lib', version=os.environ['V'], install_requires=['six'])\n",
            },
        )
    )
    by_path = {f.path: f for f in facts.files}
    base = by_path["svc/requirements/base.txt"]
    assert base.component == "svc"
    assert [(d.name, d.spec, d.local) for d in base.depends] == [
        ("flask", "==3.0", None),
        ("lib", None, "lib"),
    ]
    dev = by_path["svc/requirements-dev.txt"].depends
    assert [(d.name, d.group, d.repository) for d in dev] == [
        ("pytest", "dev", None),
        ("acme-kit", "dev", "github.com/acme/kit"),
    ]
    assert "hunter2" not in facts.model_dump_json()
    lib = next(c for c in facts.components if c.path == "lib")
    assert lib.packages == [Package(ecosystem="pypi", name="acme-lib")]


def test_a_setup_py_name_kept_elsewhere(tmp_path: Path) -> None:
    facts = read_repository(
        make_repo(
            tmp_path / "r",
            {
                "a/setup.py": "import setuptools, kit\nsetuptools.setup(name=kit.NAME)\n",
                "a/kit/__init__.py": "NAME = 'acme_kit'\n",
                "b/setup.py": "from setuptools import setup\nNAME = 'other'\nsetup(name=NAME)\n",
                "c/setup.py": "from setuptools import setup\nsetup(name=read_name())\n",
                "d/requirements.in": "acme-kit>=1\n",
            },
        )
    )
    names = {c.path: [p.name for p in c.packages] for c in facts.components}
    assert (names["a"], names["b"], names.get("c", [])) == (["acme-kit"], ["other"], [])
    wanted = {f.path: [d.name for d in f.depends] for f in facts.files}
    assert wanted["d/requirements.in"] == ["acme-kit"]


def test_npm_specs_and_hoisted_lock(tmp_path: Path) -> None:
    web = {
        "name": "web",
        "private": True,
        "dependencies": {
            "react": "^19.0.0",
            "@acme/ui": "file:../ui",
            "@acme/api": "workspace:*",
            "old-react": "npm:react@^18",
            "kit": "acme/Kit#v2",
            "tool": "git+https://tok3n@github.com/acme/tool.git",
        },
        "devDependencies": {"vitest": "^4"},
    }
    found = _read(
        tmp_path,
        {
            "package.json": json.dumps({"private": True, "workspaces": ["apps/*"]}),
            "apps/web/package.json": json.dumps(web, indent=1),
            "package-lock.json": json.dumps(
                {
                    "packages": {
                        "node_modules/react": {"version": "18.0.0"},
                        "apps/web/node_modules/react": {"version": "19.1.0"},
                        "node_modules/vitest": {"version": "4.0.1"},
                    }
                }
            ),
        },
    )["apps/web/package.json"]
    assert found["@acme/ui"].local == "apps/ui"
    assert found["kit"].repository == "github.com/acme/kit"
    assert found["tool"].repository == "github.com/acme/tool"
    assert found["vitest"].version == "4.0.1"
    assert found["react"].line is not None
    assert "tok3n" not in str(found)


def test_npm_alias_keeps_the_real_package_name(tmp_path: Path) -> None:
    found = _read(
        tmp_path,
        {"package.json": json.dumps({"dependencies": {"old": "npm:@acme/ui@^1"}})},
    )["package.json"]
    assert found["@acme/ui"].spec == "^1"


def test_pnpm_and_yarn_locks(tmp_path: Path) -> None:
    package = json.dumps({"name": "x", "dependencies": {"react": "^19.0.0", "@a/b": "^1"}})
    found = _read(
        tmp_path,
        {
            "one/apps/web/package.json": package,
            "one/pnpm-lock.yaml": "lockfileVersion: '9.0'\nimporters:\n  apps/web:\n"
            "    dependencies:\n      react:\n        specifier: ^19.0.0\n"
            "        version: 19.1.0(x@1)\n      '@a/b':\n        specifier: ^1\n"
            "        version: link:../b\n",
            "two/package.json": package,
            "two/yarn.lock": '# yarn lockfile v1\n\nreact@^18, react@^19.0.0:\n  version "19.2.0"\n'
            '\n"@a/b@^1":\n  version "1.4.0"\n',
            "three/package.json": package,
            "three/yarn.lock": '"react@npm:^19.0.0":\n  version: 19.3.0\n',
        },
    )
    assert found["one/apps/web/package.json"]["react"].version == "19.1.0"
    assert found["one/apps/web/package.json"]["@a/b"].version is None
    assert found["two/package.json"]["react"].version == "19.2.0"
    assert found["two/package.json"]["@a/b"].version == "1.4.0"
    assert found["three/package.json"]["react"].version == "19.3.0"


def test_go_mod(tmp_path: Path) -> None:
    found = _read(
        tmp_path,
        {
            "svc/go.mod": "module github.com/acme/svc\n\ngo 1.23\n\nrequire (\n"
            "\tgithub.com/acme/money v1.2.0\n\tgolang.org/x/net v0.1.0 // indirect\n)\n"
            "require github.com/acme/kit v0.3.0\n"
            "replace github.com/acme/money => ../money\n",
        },
    )["svc/go.mod"]
    assert set(found) == {"github.com/acme/money", "github.com/acme/kit"}
    assert found["github.com/acme/money"].local == "money"
    assert found["github.com/acme/kit"].version == "v0.3.0"
