from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import BaseModel, Field, SecretStr

ROOT = Path(__file__).resolve().parents[4]
BOOKING = ROOT / "apps" / "booking-demo"
MCP_SERVER = ROOT / "mcp-servers" / "incident-context" / "server.py"


class Settings(BaseModel):
    mode: Literal["demo", "connected"] = "demo"
    rag: Literal["local", "pgvector"] = "local"
    store: Literal["auto", "sqlite", "postgres"] = "auto"
    osv_source: Literal["fixtures", "live"] = "fixtures"
    webhook_token: SecretStr | None = None
    grafana_evidence_url: str | None = None
    api_token: SecretStr | None = Field(default=None, min_length=24)
    queue_max_attempts: int = Field(3, ge=1, le=8)
    queue_lease_seconds: int = Field(30, ge=5, le=300)
    queue_retry_seconds: int = Field(5, ge=1, le=60)
    queue_poll_seconds: float = Field(0.5, ge=0.05, le=10)
    embedding_provider: Literal["openai", "fastembed"] = "openai"
    embedding_cache: Path = ROOT / ".oncall" / "embedding-cache"
    embedding_dimensions: Literal[384, 1536] | None = None
    max_active_runs: int = Field(4, ge=1, le=32)
    data: Path = ROOT / ".oncall"
    run_seconds: int = Field(120, ge=5, le=600)
    test_seconds: int = Field(20, ge=1, le=120)
    max_attempts: int = Field(2, ge=1, le=4)
    max_model_calls: int = Field(6, ge=1, le=12)
    max_files: int = Field(2, ge=1, le=2)
    evidence_bytes: int = Field(12000, ge=2048, le=24000)
    sandbox_mount_root: Path | None = None
    sandbox_image: str = Field("on-call-agent-sandbox:local", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_./:@-]{0,180}$")
    model: str = "gpt-4.1-mini"
    embedding_model: str | None = None

    @property
    def embedding_name(self):
        default = "text-embedding-3-small" if self.embedding_provider == "openai" else "BAAI/bge-small-en-v1.5"
        return self.embedding_model or default

    @property
    def embedding_size(self):
        return self.embedding_dimensions or (1536 if self.embedding_provider == "openai" else 384)

    @property
    def store_backend(self):
        return ("postgres" if self.dsn else "sqlite") if self.store == "auto" else self.store
    dsn: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    publish: bool = False
    github_repo: str | None = Field(None, pattern=r"^[\w.-]+/[\w.-]+$")
    github_base: str = Field("main", pattern=r"^[\w][\w./-]{0,100}$")
    github_token: SecretStr | None = None
    labels_high: str | None = None
    labels_medium: str | None = None
    reviewers: str | None = None
    assignees: str | None = None
    notification_channel: Literal["slack", "google_chat", "teams", "discord", "webhook", "email"] | None = None
    notification_webhook_url: SecretStr | None = None
    notification_email_key: SecretStr | None = None
    notification_email_from: str | None = None
    notification_email_to: str | None = None


def _read_secret(path: str, name: str) -> str:
    try:
        with Path(path).open(encoding="utf-8") as file:
            value = file.read(16385)
    except (OSError, UnicodeError):
        raise ValueError(f"Could not read {name} from its configured secret file.") from None
    value = value.rstrip("\r\n")
    if not value.strip() or len(value) > 16384:
        raise ValueError(f"Invalid secret file content for {name}.")
    return value


def settings_from_env() -> Settings:
    import os

    available = {**dotenv_values(ROOT / ".env"), **os.environ}
    keys = {field: f"ONCALL_{field.upper()}" for field in Settings.model_fields}
    keys.update(openai_api_key="OPENAI_API_KEY", github_token="GITHUB_TOKEN")
    values = {field: available[key] for field, key in keys.items() if available.get(key)}

    for field in ("api_token", "webhook_token", "openai_api_key", "github_token", "dsn",
                  "notification_webhook_url", "notification_email_key"):
        key = keys[field]
        if path := available.get(f"{key}_FILE"):
            if field in values:
                raise ValueError(f"Configure either {key} or {key}_FILE.")
            values[field] = _read_secret(path, key)
    if path := available.get("ONCALL_DB_PASSWORD_FILE"):
        from psycopg.conninfo import make_conninfo

        if "dsn" in values:
            raise ValueError("Configure a DSN or ONCALL_DB_PASSWORD_FILE.")
        values["dsn"] = make_conninfo(
            host=available.get("ONCALL_DB_HOST") or "pgvector",
            port=available.get("ONCALL_DB_PORT") or "5432",
            dbname=available.get("ONCALL_DB_NAME") or "oncall",
            user=available.get("ONCALL_DB_USER") or "oncall",
            password=_read_secret(path, "ONCALL_DB_PASSWORD_FILE"),
        )
    return Settings(**values)
