from __future__ import annotations

from typing import TypeGuard

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    mcp_base_url: str = ""
    secret_key: str = ""

    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8000
    # Comma-separated allowed Host headers for /mcp; empty defaults to the host of MCP_BASE_URL.
    mcp_allowed_hosts: str = ""

    github_pat: str = ""

    database_url: str = ""

    google_client_id: str = ""
    google_client_secret: str = ""
    allowed_email: str = ""
    # Comma-separated hosts an OAuth client may receive its code on; empty allows any https host.
    oauth_allowed_redirect_hosts: str = ""

    claude_usd_per_million_tokens: float = 5.0
    claude_weekly_allowance_tokens: int = 100_000_000
    improvement_share_percent: int = 10
    trial_share_percent: int = 10
    # The Antigravity plan is the author's own: the factory stops routing to a model group
    # once its weekly or five-hour limit has this little left, keeping the rest for them.
    antigravity_weekly_floor_percent: float = 20.0
    antigravity_five_hour_floor_percent: float = 10.0

    sentry_dsn: str = ""

    @property
    def sqlalchemy_database_url(self) -> str:
        # SQLAlchemy picks the driver for a driver-less postgres URL itself, and
        # 2.1 switched that default from psycopg2 to psycopg (v3), which isn't installed.
        for scheme in ("postgresql://", "postgres://"):
            if self.database_url.startswith(scheme):
                return "postgresql+psycopg2://" + self.database_url.removeprefix(scheme)
        return self.database_url

    @property
    def configured_allowed_email(self) -> str:
        """Normalized ALLOWED_EMAIL, or empty string when unconfigured."""
        return self.allowed_email.strip().lower()


settings = Settings()


def email_allowed(email: object) -> TypeGuard[str]:
    """Return True only when ALLOWED_EMAIL is set and *email* matches it."""
    allowed = settings.configured_allowed_email
    return isinstance(email, str) and bool(allowed) and email.strip().lower() == allowed
