import os

import pytest

from app import config
from app.config import APPROVED_MODEL, Settings


FILE_KEY = "sk-or-v1-" + "1" * 64
PROCESS_KEY = "sk-or-v1-" + "2" * 64


@pytest.fixture
def project_root(tmp_path, monkeypatch):
    for name in (
        "OPENROUTER_API_KEY", "LLM_PROVIDER", "OPENROUTER_PRIMARY_MODEL", "OPENROUTER_FALLBACK_MODEL",
        "OPENROUTER_TIMEOUT_SECONDS", "OPENROUTER_MAX_OUTPUT_TOKENS", "TICKETS_PATH", "TICKETS_SHEET",
    ):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.chdir(tmp_path)
    return root


def test_reads_project_dotenv_from_another_directory(project_root, tmp_path):
    (tmp_path / ".env").write_text(f"OPENROUTER_API_KEY={PROCESS_KEY}\n", encoding="utf-8")
    (project_root / ".env").write_text(
        f'OPENROUTER_API_KEY="{FILE_KEY}"\nOPENROUTER_PRIMARY_MODEL={APPROVED_MODEL}\nTICKETS_SHEET=in\n',
        encoding="utf-8-sig",
    )

    settings = Settings.from_env()

    assert settings.api_key is not None and settings.api_key.get_secret_value() == FILE_KEY
    assert settings.model_config_error is None
    assert settings.sheet == "in"
    assert "OPENROUTER_API_KEY" not in os.environ


@pytest.mark.parametrize("process_key", [PROCESS_KEY, ""])
def test_process_environment_wins_even_when_key_is_blank(project_root, monkeypatch, process_key):
    (project_root / ".env").write_text(
        f"OPENROUTER_API_KEY={FILE_KEY}\nOPENROUTER_TIMEOUT_SECONDS=10\nTICKETS_SHEET=in\n", encoding="utf-8",
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", process_key)
    monkeypatch.setenv("OPENROUTER_TIMEOUT_SECONDS", "20")

    settings = Settings.from_env()

    if process_key:
        assert settings.api_key is not None and settings.api_key.get_secret_value() == process_key
    else:
        assert settings.api_key is None
    assert settings.timeout == 20
    assert settings.sheet == "in"


@pytest.mark.parametrize("content", ["TICKETS_SHEET=in\n", "OPENROUTER_API_KEY\n", "OPENROUTER_API_KEY=\n"])
def test_dotenv_without_a_key_configures_offline_mode(project_root, content):
    (project_root / ".env").write_text(content, encoding="utf-8")

    settings = Settings.from_env()

    assert settings.api_key is None
    assert settings.model_config_error is None


def test_missing_dotenv_uses_defaults(project_root):
    assert Settings.from_env() == Settings()


def test_unreadable_dotenv_uses_process_values(project_root, monkeypatch, caplog):
    (project_root / ".env").write_bytes(b"\xff")
    monkeypatch.setenv("TICKETS_SHEET", "in")

    settings = Settings.from_env()

    assert settings.api_key is None
    assert settings.sheet == "in"
    assert "Could not read the project .env file" in caplog.text


def test_explicit_settings_mapping_does_not_read_dotenv(project_root):
    (project_root / ".env").write_text(f"OPENROUTER_API_KEY={FILE_KEY}\n", encoding="utf-8")
    assert Settings.from_env({}) == Settings()
