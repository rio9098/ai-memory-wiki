"""Chunk size passed to Graphify: small for local servers, configurable for any."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from brain_wiki.config import BrainConfig
from brain_wiki.graphify_bridge import GraphifyBridge
from brain_wiki.llm_client import create_llm_client


def _budget_for(vault: Path, monkeypatch, **settings: Any) -> str | None:
    """Run reindex with a fake Graphify and return the ``--token-budget`` it was given."""
    note = vault / "knowledge" / "note.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Note\n", encoding="utf-8")
    config = BrainConfig(vault_path=vault, **settings)
    client = create_llm_client(config)
    monkeypatch.setattr(client, "is_available", lambda: True)
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="stop here")

    monkeypatch.setattr(subprocess, "run", fake_run)
    GraphifyBridge(config, client).reindex()
    cmd = commands[0]
    return cmd[cmd.index("--token-budget") + 1] if "--token-budget" in cmd else None


@pytest.mark.parametrize("url", ["http://127.0.0.1:1234/v1", "http://localhost:8000/v1", "http://[::1]:8080/v1"])
def test_openai_server_on_this_computer_gets_small_chunks(tmp_vault: Path, monkeypatch, url: str) -> None:
    assert _budget_for(tmp_vault, monkeypatch, llm_provider="openai", llm_base_url=url) == "6000"


@pytest.mark.parametrize(
    "settings",
    [
        {"llm_provider": "openai"},
        {"llm_provider": "openai", "llm_base_url": "https://openrouter.ai/api/v1"},
        {"llm_provider": "openai", "llm_base_url": "http://192.168.1.20:1234/v1"},
        {"llm_provider": "anthropic"},
        {"llm_provider": "gemini"},
    ],
)
def test_other_servers_keep_graphify_default_chunks(tmp_vault: Path, monkeypatch, settings: dict[str, str]) -> None:
    assert _budget_for(tmp_vault, monkeypatch, llm_api_key="k", **settings) is None


@pytest.mark.parametrize("provider", ["ollama", "openai", "anthropic", "gemini"])
def test_the_token_budget_setting_applies_to_every_provider(tmp_vault: Path, monkeypatch, provider: str) -> None:
    budget = _budget_for(tmp_vault, monkeypatch, llm_provider=provider, llm_api_key="k", llm_token_budget=3000)

    assert budget == "3000"


def test_token_budget_is_read_from_the_vault_env_file(tmp_vault: Path, monkeypatch) -> None:
    monkeypatch.delenv("BRAIN_LLM_TOKEN_BUDGET", raising=False)
    (tmp_vault / ".env").write_text("BRAIN_LLM_TOKEN_BUDGET=12000\n", encoding="utf-8")

    assert BrainConfig.from_env(tmp_vault).llm_token_budget == 12000


def test_token_budget_is_unset_by_default(tmp_vault: Path, monkeypatch) -> None:
    monkeypatch.delenv("BRAIN_LLM_TOKEN_BUDGET", raising=False)

    assert BrainConfig.from_env(tmp_vault).llm_token_budget is None


@pytest.mark.parametrize("value", ["0", "-5", "lots"])
def test_token_budget_must_be_a_positive_number(tmp_vault: Path, monkeypatch, value: str) -> None:
    monkeypatch.setenv("BRAIN_LLM_TOKEN_BUDGET", value)

    with pytest.raises(ValueError, match="BRAIN_LLM_TOKEN_BUDGET"):
        BrainConfig.from_env(tmp_vault)
