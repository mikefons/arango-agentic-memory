from __future__ import annotations

import pytest
from arango.database import StandardDatabase
from arango_memory.config import Settings as CoreSettings
from fastapi.testclient import TestClient

from arango_memory_hub.api.app import create_app
from arango_memory_hub.cli import main
from arango_memory_hub.config import HubSettings
from arango_memory_hub.schema import COLLECTIONS, installed, is_current, migrate


@pytest.fixture
def cli_env(core_settings: CoreSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARANGO_URL", core_settings.arango_url)
    monkeypatch.setenv("ARANGO_DB", core_settings.arango_db)
    monkeypatch.setenv("ARANGO_USERNAME", core_settings.arango_username)
    monkeypatch.setenv("ARANGO_PASSWORD", core_settings.arango_password)


def test_starting_creates_the_schema_and_reports_ready(
    core_settings: CoreSettings, db: StandardDatabase
) -> None:
    with TestClient(create_app(HubSettings(_env_file=None), core_settings)) as api:
        assert api.get("/health").json() == {"status": "ok"}
        assert api.get("/ready").json() == {"status": "ready"}
        assert is_current(db)


def test_not_ready_when_the_database_is_gone(
    core_settings: CoreSettings, db: StandardDatabase, system_db: StandardDatabase
) -> None:
    with TestClient(create_app(HubSettings(_env_file=None), core_settings)) as api:
        system_db.delete_database(core_settings.arango_db)
        response = api.get("/ready")
        assert (response.status_code, response.json()) == (503, {"status": "unavailable"})
        assert api.get("/health").status_code == 200


@pytest.mark.usefixtures("cli_env")
def test_uninstall_asks_first(db: StandardDatabase, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["migrate"]) == 0
    assert main(["uninstall"]) == 1
    assert "nothing was deleted" in capsys.readouterr().out
    assert set(installed(db)) == set(COLLECTIONS)

    assert main(["uninstall", "--yes"]) == 0
    assert installed(db) == {}
    assert main(["uninstall", "--yes"]) == 0


@pytest.mark.usefixtures("cli_env")
def test_a_wrong_password_is_an_error_not_a_traceback(
    db: StandardDatabase, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    migrate(db)
    monkeypatch.setenv("ARANGO_PASSWORD", "wrong")
    assert main(["migrate"]) == 2
    assert capsys.readouterr().err.startswith("error: ")
