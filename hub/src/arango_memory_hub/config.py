"""Hub settings. All start with `HUB_`; connection settings default to the core's own."""

from __future__ import annotations

from arango_memory.config import Settings as CoreSettings
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class HubSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HUB_", env_file=".env", env_ignore_empty=True, extra="ignore"
    )

    host: str = "127.0.0.1"
    port: int = Field(default=8090, ge=1, le=65535)
    # Where the `hub_*` collections live. Unset: the core's database.
    database: str | None = None
    # A database login of the hub's own (docs/CODE_GRAPH.md section 2). Unset: the core's login.
    db_user: str | None = None
    db_password: SecretStr | None = None
    # How long changes to the map and finished runs are kept.
    history_days: int = Field(default=365, ge=1)

    @model_validator(mode="after")
    def _login_is_complete(self) -> HubSettings:
        if (self.db_user is None) != (self.db_password is None):
            raise ValueError("set both HUB_DB_USER and HUB_DB_PASSWORD, or neither")
        return self

    def connection(self, core: CoreSettings | None = None) -> CoreSettings:
        """The core's connection settings, pointed at the hub's database and login."""
        changes: dict[str, object] = {}
        if self.database:
            changes["arango_db"] = self.database
        if self.db_user is not None and self.db_password is not None:
            changes["arango_username"] = self.db_user
            changes["arango_password"] = self.db_password.get_secret_value()
            changes["arango_bearer_token"] = None
        return (core or CoreSettings()).model_copy(update=changes)
