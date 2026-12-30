"""Unit tests for BrainConfig."""

from __future__ import annotations

from pathlib import Path

import pytest

from brain_wiki.config import BrainConfig

CONFIG_ENV_KEYS = (
    "BRAIN_LLM_TOKEN_BUDGET",
    "BRAIN_VAULT_PATH",
    "OLLAMA_HOST",
    "BRAIN_OLLAMA_MODEL",
    "BRAIN_OLLAMA_KEEP_ALIVE",
    "BRAIN_HTTP_PORT",
    "BRAIN_HTTP_TOKEN",
)


def _clear_brain_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in CONFIG_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_config_defaults_and_dynamic_vault_path(tmp_vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_brain_env(monkeypatch)
    cfg = BrainConfig.from_env(vault_override=tmp_vault)

    assert cfg.vault_path == tmp_vault.resolve()
    assert cfg.ollama_host == "http://127.0.0.1:11434"
    assert cfg.ollama_model == "qwen3:8b"
    assert cfg.ollama_keep_alive == "5m"
    assert cfg.http_port == 8765
    assert cfg.http_token is None


def test_default_vault_path_resolves_dynamically_to_repo_root(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_brain_env(monkeypatch)
    expected_root = Path(__file__).resolve().parents[2]
    cfg = BrainConfig.from_env()

    assert cfg.vault_path == expected_root


def test_dotenv_loading_and_os_env_precedence(tmp_vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_brain_env(monkeypatch)
    env_file = tmp_vault / ".env"
    env_file.write_text(
        "\n".join(
            [
                "# comment line",
                "",
                "OLLAMA_HOST=http://127.0.0.1:22434",
                'BRAIN_OLLAMA_MODEL="qwen2.5:7b"',
                "BRAIN_OLLAMA_KEEP_ALIVE='10m'",
                "BRAIN_HTTP_PORT=9999",
                "BRAIN_HTTP_TOKEN=dotenv-secret-token",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Explicit OS env var must win over .env
    monkeypatch.setenv("BRAIN_OLLAMA_MODEL", "llama3.1:8b")
    monkeypatch.setenv("BRAIN_HTTP_PORT", "8888")

    cfg = BrainConfig.from_env(vault_override=tmp_vault)

    assert cfg.ollama_host == "http://127.0.0.1:22434"
    assert cfg.ollama_model == "llama3.1:8b"
    assert cfg.ollama_keep_alive == "10m"
    assert cfg.http_port == 8888
    assert cfg.http_token == "dotenv-secret-token"


def test_brain_vault_path_env_override(tmp_vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_brain_env(monkeypatch)
    monkeypatch.setenv("BRAIN_VAULT_PATH", str(tmp_vault))

    cfg = BrainConfig.from_env()

    assert cfg.vault_path == tmp_vault.resolve()


def test_blank_http_token_in_dotenv_becomes_none(tmp_vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_brain_env(monkeypatch)
    (tmp_vault / ".env").write_text("BRAIN_HTTP_TOKEN=\n", encoding="utf-8")

    cfg = BrainConfig.from_env(vault_override=tmp_vault)

    assert cfg.http_token is None


def test_dotenv_in_vault_cannot_break_vault_override_priority(
    tmp_path: Path, tmp_vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_brain_env(monkeypatch)
    other_vault = tmp_path / "other"
    other_vault.mkdir()
    (tmp_vault / ".env").write_text(f"BRAIN_VAULT_PATH={other_vault}\n", encoding="utf-8")

    cfg = BrainConfig.from_env(vault_override=tmp_vault)
    assert cfg.vault_path == tmp_vault.resolve()
