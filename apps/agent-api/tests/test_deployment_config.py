from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict

from app.config import settings as configuration
from app.domain.incidents import Blocked
from app.sandbox.runner import sandbox_mount_source


def test_file_secrets_are_loaded_and_dsn_values_are_escaped(monkeypatch, tmp_path):
    monkeypatch.setattr(configuration, "ROOT", tmp_path)
    for name in ("ONCALL_API_TOKEN", "ONCALL_API_TOKEN_FILE", "ONCALL_DSN", "ONCALL_DSN_FILE"):
        monkeypatch.delenv(name, raising=False)
    token = tmp_path / "api_token"
    password = tmp_path / "db_app_password"
    token.write_text("test-only-token-not-for-real-use\n")
    password.write_text("test password with ' and \\ characters\n")
    monkeypatch.setenv("ONCALL_API_TOKEN_FILE", str(token))
    monkeypatch.setenv("ONCALL_DB_PASSWORD_FILE", str(password))
    monkeypatch.setenv("ONCALL_DB_HOST", "pgvector")
    settings = configuration.settings_from_env()
    assert settings.api_token.get_secret_value() == token.read_text().strip()
    assert conninfo_to_dict(settings.dsn.get_secret_value())["password"] == password.read_text().strip()


def test_secret_sources_are_exclusive(monkeypatch, tmp_path):
    monkeypatch.setattr(configuration, "ROOT", tmp_path)
    token = tmp_path / "api_token"
    token.write_text("file-only-fake-token-for-the-test")
    monkeypatch.setenv("ONCALL_API_TOKEN_FILE", str(token))
    monkeypatch.setenv("ONCALL_API_TOKEN", "inline-fake-token-for-the-test")
    with pytest.raises(ValueError, match="Configure either ONCALL_API_TOKEN"):
        configuration.settings_from_env()


def test_remote_sandbox_maps_only_the_worker_snapshot(tmp_path):
    data = tmp_path / "data"
    root = data / "attempts" / "sandbox"
    settings = configuration.Settings(data=data, sandbox_mount_root=Path("/srv/scratch"))
    assert sandbox_mount_source(root, settings) == Path("/srv/scratch/attempts/sandbox")
    with pytest.raises(Blocked, match="outside"):
        sandbox_mount_source(tmp_path / "other", settings)
