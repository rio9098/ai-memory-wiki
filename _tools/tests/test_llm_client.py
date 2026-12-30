"""Unit tests for pluggable LLM providers, Graphify dispatch, rescue redaction, linter, and CLI."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from brain_wiki.cli import app
from brain_wiki.config import BrainConfig
from brain_wiki.graphify_bridge import GraphifyBridge
from brain_wiki.indexer import Tier1Indexer
from brain_wiki.linter import VaultLinter
from brain_wiki.llm_client import (
    AnthropicClient,
    GeminiClient,
    NullLLMClient,
    OpenAICompatibleClient,
    create_llm_client,
)
from brain_wiki.ollama_client import OllamaClient
from brain_wiki.redaction import REDACTED_MARKER
from brain_wiki.rescue import ClaudeCodeAdapter, RescuePipeline
from brain_wiki.vault import VaultStore

runner = CliRunner()

_LLM_ENV_KEYS = (
    "BRAIN_LLM_TOKEN_BUDGET",
    "BRAIN_VAULT_PATH",
    "BRAIN_LLM_PROVIDER",
    "BRAIN_LLM_BASE_URL",
    "BRAIN_LLM_MODEL",
    "BRAIN_LLM_API_KEY",
    "OLLAMA_HOST",
    "BRAIN_OLLAMA_MODEL",
    "BRAIN_OLLAMA_KEEP_ALIVE",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_MODEL",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _LLM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any], url: str = "https://example.test/api") -> None:
        self.status_code = status_code
        self._payload = payload
        self._url = url

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            req = httpx.Request("POST", self._url)
            resp = httpx.Response(self.status_code, request=req)
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=resp)

    def json(self) -> dict[str, Any]:
        return self._payload


def test_config_provider_resolution_fallbacks_and_bom(tmp_vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    cfg_default = BrainConfig.from_env(vault_override=tmp_vault)
    assert cfg_default.llm_provider == "ollama"
    assert cfg_default.llm_base_url is None
    assert cfg_default.llm_model is None
    assert cfg_default.llm_api_key is None
    assert cfg_default.effective_llm_model == "qwen3:8b"

    # Windows UTF-8 BOM in .env must not corrupt the first key.
    (tmp_vault / ".env").write_bytes(
        "\ufeffBRAIN_LLM_PROVIDER=Gemini\nGOOGLE_API_KEY=g-fallback-key\n".encode("utf-8")
    )
    cfg_gemini = BrainConfig.from_env(vault_override=tmp_vault)
    assert cfg_gemini.llm_provider == "gemini"
    assert cfg_gemini.llm_api_key == "g-fallback-key"
    assert cfg_gemini.effective_llm_model == "gemini-3.8-flash"

    # GEMINI_API_KEY takes precedence over GOOGLE_API_KEY; BRAIN_LLM_API_KEY beats both.
    monkeypatch.setenv("GEMINI_API_KEY", "g-primary-key")
    assert BrainConfig.from_env(vault_override=tmp_vault).llm_api_key == "g-primary-key"
    monkeypatch.setenv("BRAIN_LLM_API_KEY", "brain-key")
    assert BrainConfig.from_env(vault_override=tmp_vault).llm_api_key == "brain-key"

    # OpenAI standard fallbacks and BRAIN_LLM_* precedence.
    _clear_env(monkeypatch)
    (tmp_vault / ".env").write_text(
        "\n".join(
            [
                "BRAIN_LLM_PROVIDER=openai",
                "OPENAI_BASE_URL=https://openrouter.ai/api/v1",
                "OPENAI_MODEL=openai/gpt-5.4-mini",
                "OPENAI_API_KEY=sk-openai-fallback",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    cfg_oa = BrainConfig.from_env(vault_override=tmp_vault)
    assert cfg_oa.llm_provider == "openai"
    assert cfg_oa.llm_base_url == "https://openrouter.ai/api/v1"
    assert cfg_oa.effective_llm_model == "openai/gpt-5.4-mini"
    assert cfg_oa.llm_api_key == "sk-openai-fallback"

    monkeypatch.setenv("BRAIN_LLM_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setenv("BRAIN_LLM_MODEL", "llama-3.3-70b-versatile")
    monkeypatch.setenv("BRAIN_LLM_API_KEY", "gsk-override")
    cfg_oa_override = BrainConfig.from_env(vault_override=tmp_vault)
    assert cfg_oa_override.llm_base_url == "https://api.groq.com/openai/v1"
    assert cfg_oa_override.effective_llm_model == "llama-3.3-70b-versatile"
    assert cfg_oa_override.llm_api_key == "gsk-override"

    # Anthropic fallback & default model.
    _clear_env(monkeypatch)
    (tmp_vault / ".env").write_text("BRAIN_LLM_PROVIDER=anthropic\nANTHROPIC_API_KEY=sk-ant-1\n", encoding="utf-8")
    cfg_ant = BrainConfig.from_env(vault_override=tmp_vault)
    assert cfg_ant.llm_provider == "anthropic"
    assert cfg_ant.llm_api_key == "sk-ant-1"
    assert cfg_ant.effective_llm_model == "claude-haiku-5-5"

    # Zero-LLM mode.
    _clear_env(monkeypatch)
    (tmp_vault / ".env").write_text("BRAIN_LLM_PROVIDER=none\n", encoding="utf-8")
    cfg_none = BrainConfig.from_env(vault_override=tmp_vault)
    assert cfg_none.llm_provider == "none"
    assert cfg_none.effective_llm_model == ""

    # Blank provider defaults to ollama; BRAIN_LLM_MODEL overrides ollama_model in effective_llm_model.
    _clear_env(monkeypatch)
    (tmp_vault / ".env").write_text("BRAIN_LLM_PROVIDER=\nBRAIN_LLM_MODEL=qwen3:4b\n", encoding="utf-8")
    cfg_blank = BrainConfig.from_env(vault_override=tmp_vault)
    assert cfg_blank.llm_provider == "ollama"
    assert cfg_blank.effective_llm_model == "qwen3:4b"
    assert cfg_blank.ollama_model == "qwen3:8b"

    # Unknown provider fails fast with ValueError.
    _clear_env(monkeypatch)
    monkeypatch.setenv("BRAIN_LLM_PROVIDER", "bogus-llm")
    with pytest.raises(ValueError, match="Unknown BRAIN_LLM_PROVIDER"):
        BrainConfig.from_env(vault_override=tmp_vault)


def test_openai_compatible_client_availability_400_fallback_and_fences(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_key = "sk-test-openai-super-secret-999"
    get_calls: list[dict[str, Any]] = []
    post_calls: list[dict[str, Any]] = []

    def fake_get(url: str, *, headers: dict[str, str] | None = None, timeout: float = 0) -> _FakeResponse:
        get_calls.append({"url": url, "headers": headers or {}, "timeout": timeout})
        return _FakeResponse(200, {"data": []})

    monkeypatch.setattr(httpx, "get", fake_get)

    # Remote endpoint checks bool(api_key) with zero network requests.
    remote_no_key = OpenAICompatibleClient(base_url="https://openrouter.ai/api/v1", model="openai/gpt-5.4-mini")
    assert remote_no_key.is_available() is False
    assert get_calls == []
    level, detail = remote_no_key.status_summary()
    assert level == "WARN"
    assert "api key missing" in detail.lower()

    remote = OpenAICompatibleClient(
        base_url="https://openrouter.ai/api/v1/",
        model="openai/gpt-5.4-mini",
        api_key=secret_key,
    )
    assert remote.is_available() is True
    assert get_calls == []
    level, detail = remote.status_summary()
    assert level == "PASS"
    assert secret_key not in detail
    assert "openrouter.ai/api/v1" in detail

    # Loopback endpoint probes GET /models and omits Authorization when no key is set.
    local = OpenAICompatibleClient(base_url="http://127.0.0.1:1234/v1", model="local-model")
    assert local.is_available() is True
    assert len(get_calls) == 1
    assert get_calls[0]["url"] == "http://127.0.0.1:1234/v1/models"
    assert get_calls[0]["timeout"] <= 3.0
    assert "Authorization" not in get_calls[0]["headers"]

    # First call in json_mode returns 400 -> fallback once without response_format + strip fences.
    def fake_post(
        url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float
    ) -> _FakeResponse:
        post_calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        if len(post_calls) == 1:
            return _FakeResponse(400, {"error": "response_format unsupported"})
        return _FakeResponse(
            200,
            {"choices": [{"message": {"content": '```json\n{"title": "Recovered"}\n```'}}]},
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    result = remote.generate("Summarize", system="Return JSON", json_mode=True)
    assert result == '{"title": "Recovered"}'
    assert len(post_calls) == 2
    assert post_calls[0]["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert post_calls[0]["headers"]["Authorization"] == f"Bearer {secret_key}"
    assert post_calls[0]["json"]["response_format"] == {"type": "json_object"}
    assert post_calls[0]["json"]["messages"][0] == {"role": "system", "content": "Return JSON"}
    assert "response_format" not in post_calls[1]["json"]

    # Local no-key generate omits Authorization header.
    post_calls.clear()
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, *, json, headers, timeout: (
            post_calls.append({"headers": headers, "json": json})
            or _FakeResponse(200, {"choices": [{"message": {"content": "hello"}}]})
        ),
    )
    assert local.generate("Hi") == "hello"
    assert "Authorization" not in post_calls[0]["headers"]

    # Transport errors degrade gracefully to None.
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: (_ for _ in ()).throw(httpx.ConnectError("down")))
    assert remote.generate("Hi") is None


def test_anthropic_client_headers_blocks_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_key = "sk-ant-secret-value-123"
    captured: list[dict[str, Any]] = []

    no_key = AnthropicClient(model="claude-haiku-5-5")
    assert no_key.is_available() is False
    assert no_key.generate("Hi") is None
    assert no_key.status_summary()[0] == "WARN"

    client = AnthropicClient(model="claude-haiku-5-5", api_key=secret_key)
    assert client.is_available() is True
    level, detail = client.status_summary()
    assert level == "PASS"
    assert secret_key not in detail

    def fake_post(url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> _FakeResponse:
        captured.append({"url": url, "json": json, "headers": headers})
        return _FakeResponse(
            200,
            {
                "content": [
                    {"type": "text", "text": "```json\n"},
                    {"type": "text", "text": '{"ok": true}\n```'},
                ]
            },
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    out = client.generate("Check", system="Strict JSON", json_mode=True)
    assert out == '{"ok": true}'
    assert captured[0]["url"] == "https://api.anthropic.com/v1/messages"
    assert captured[0]["headers"]["x-api-key"] == secret_key
    assert captured[0]["headers"]["anthropic-version"] == "2023-06-01"
    assert captured[0]["json"]["max_tokens"] == 2048
    assert captured[0]["json"]["system"] == "Strict JSON"

    # Base URL already ending in /v1 does not duplicate /v1/v1.
    v1_client = AnthropicClient(
        model="claude-haiku-5-5",
        api_key=secret_key,
        base_url="https://proxy.example.test/v1",
    )
    v1_client.generate("Check")
    assert captured[1]["url"] == "https://proxy.example.test/v1/messages"

    # HTTP 500 returns None.
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _FakeResponse(500, {"error": "oops"}))
    assert client.generate("Check") is None


def test_gemini_client_sends_key_in_header_not_url(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_key = "AIzaTestSecretHeaderOnly999"
    captured: list[dict[str, Any]] = []

    no_key = GeminiClient(model="gemini-3.8-flash")
    assert no_key.is_available() is False
    assert no_key.generate("Hi") is None
    assert no_key.status_summary()[0] == "WARN"

    client = GeminiClient(model="gemini-3.8-flash", api_key=secret_key)
    assert client.is_available() is True
    level, detail = client.status_summary()
    assert level == "PASS"
    assert secret_key not in detail

    def fake_post(url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> _FakeResponse:
        captured.append({"url": url, "json": json, "headers": headers})
        return _FakeResponse(
            200,
            {
                "candidates": [
                    {"content": {"parts": [{"text": '```json\n{"goal": "ship"}\n```'}]}}
                ]
            },
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    out = client.generate("Plan", system="Return JSON", json_mode=True)
    assert out == '{"goal": "ship"}'
    url = captured[0]["url"]
    assert url == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent"
    assert secret_key not in url
    assert "key=" not in url
    assert captured[0]["headers"]["x-goog-api-key"] == secret_key
    assert captured[0]["json"]["systemInstruction"] == {"parts": [{"text": "Return JSON"}]}
    assert captured[0]["json"]["generationConfig"] == {"responseMimeType": "application/json"}

    monkeypatch.setattr(httpx, "post", lambda *a, **kw: (_ for _ in ()).throw(httpx.ReadTimeout("timeout")))
    assert client.generate("Plan") is None


def test_null_client_and_factory(tmp_vault: Path) -> None:
    null_client = NullLLMClient()
    assert null_client.provider == "none"
    assert null_client.model == ""
    assert null_client.is_available() is False
    assert null_client.model_installed() is False
    assert null_client.generate("Hi") is None
    level, detail = null_client.status_summary()
    assert level == "PASS"
    assert "BRAIN_LLM_PROVIDER=none" in detail

    assert isinstance(create_llm_client(BrainConfig(vault_path=tmp_vault, llm_provider="ollama")), OllamaClient)
    assert isinstance(
        create_llm_client(BrainConfig(vault_path=tmp_vault, llm_provider="openai", llm_api_key="k")),
        OpenAICompatibleClient,
    )
    assert isinstance(
        create_llm_client(BrainConfig(vault_path=tmp_vault, llm_provider="anthropic", llm_api_key="k")),
        AnthropicClient,
    )
    assert isinstance(
        create_llm_client(BrainConfig(vault_path=tmp_vault, llm_provider="gemini", llm_api_key="k")),
        GeminiClient,
    )
    assert isinstance(create_llm_client(BrainConfig(vault_path=tmp_vault, llm_provider="none")), NullLLMClient)


def test_graphify_bridge_dispatches_cloud_and_none_providers(
    tmp_vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = VaultStore(tmp_vault)
    note = store.save_knowledge("Cloud Graph", "arch", "Graphify dispatch test.", agent="claude")

    called = False

    def fail_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        raise AssertionError("subprocess.run must not be called")

    monkeypatch.setattr(subprocess, "run", fail_run)

    # none -> llm_disabled
    none_cfg = BrainConfig(vault_path=tmp_vault, llm_provider="none")
    none_res = GraphifyBridge(none_cfg, create_llm_client(none_cfg)).reindex()
    assert none_res["status"] == "skipped"
    assert none_res["reason"] == "llm_disabled"

    # cloud providers without API key -> llm_unconfigured
    for prov in ("openai", "anthropic", "gemini"):
        cfg = BrainConfig(vault_path=tmp_vault, llm_provider=prov)  # type: ignore[arg-type]
        res = GraphifyBridge(cfg, create_llm_client(cfg)).reindex()
        assert res["status"] == "skipped"
        assert res["reason"] == "llm_unconfigured"
    assert called is False

    # Configured cloud providers invoke expected --backend and env vars.
    observed: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "extract":
            observed["cmd"] = cmd
            observed["env"] = kwargs["env"]
            out_dir = Path(cmd[cmd.index("--out") + 1])
            graph_out = out_dir / "graphify-out" / "graph.json"
            graph_out.parent.mkdir(parents=True, exist_ok=True)
            graph_out.write_text(
                json.dumps({"nodes": [{"id": "n1", "label": "N1", "source_file": note.rel_path}], "links": []}),
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    # OpenAI-compatible with custom base URL
    oa_cfg = BrainConfig(
        vault_path=tmp_vault,
        llm_provider="openai",
        llm_base_url="https://openrouter.ai/api/v1",
        llm_model="openai/gpt-5.4-mini",
        llm_api_key="sk-or-test",
    )
    assert GraphifyBridge(oa_cfg, create_llm_client(oa_cfg)).reindex()["status"] == "ok"
    assert observed["cmd"][observed["cmd"].index("--backend") + 1] == "openai"
    assert observed["cmd"][observed["cmd"].index("--model") + 1] == "openai/gpt-5.4-mini"
    assert "--max-concurrency" not in observed["cmd"]
    assert observed["env"]["OPENAI_API_KEY"] == "sk-or-test"
    assert observed["env"]["OPENAI_MODEL"] == "openai/gpt-5.4-mini"
    assert observed["env"]["OPENAI_BASE_URL"] == "https://openrouter.ai/api/v1"

    # Default OpenAI omits OPENAI_BASE_URL when llm_base_url is None.
    oa_default_cfg = BrainConfig(
        vault_path=tmp_vault,
        llm_provider="openai",
        llm_api_key="sk-default-oa",
    )
    assert GraphifyBridge(oa_default_cfg, create_llm_client(oa_default_cfg)).reindex()["status"] == "ok"
    assert "OPENAI_BASE_URL" not in observed["env"]

    # Anthropic -> --backend claude
    ant_cfg = BrainConfig(
        vault_path=tmp_vault,
        llm_provider="anthropic",
        llm_model="claude-haiku-5-5",
        llm_api_key="sk-ant-test",
    )
    assert GraphifyBridge(ant_cfg, create_llm_client(ant_cfg)).reindex()["status"] == "ok"
    assert observed["cmd"][observed["cmd"].index("--backend") + 1] == "claude"
    assert observed["env"]["ANTHROPIC_API_KEY"] == "sk-ant-test"

    # Gemini -> --backend gemini + both GEMINI_API_KEY & GOOGLE_API_KEY + GEMINI_BASE_URL when set
    gem_cfg = BrainConfig(
        vault_path=tmp_vault,
        llm_provider="gemini",
        llm_base_url="https://gemini-proxy.example.test/v1beta/openai/",
        llm_model="gemini-3.8-flash",
        llm_api_key="AIza-test-key",
    )
    assert GraphifyBridge(gem_cfg, create_llm_client(gem_cfg)).reindex()["status"] == "ok"
    assert observed["cmd"][observed["cmd"].index("--backend") + 1] == "gemini"
    assert observed["env"]["GEMINI_API_KEY"] == "AIza-test-key"
    assert observed["env"]["GOOGLE_API_KEY"] == "AIza-test-key"
    assert observed["env"]["GEMINI_BASE_URL"] == "https://gemini-proxy.example.test/v1beta/openai"

    # Loopback no-key OpenAI-compatible server sets OPENAI_API_KEY="local" for Graphify.
    local_cfg = BrainConfig(
        vault_path=tmp_vault,
        llm_provider="openai",
        llm_base_url="http://127.0.0.1:1234/v1",
        llm_model="local-qwen",
        llm_api_key=None,
    )
    local_client = create_llm_client(local_cfg)
    monkeypatch.setattr(local_client, "is_available", lambda: True)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert GraphifyBridge(local_cfg, local_client).reindex()["status"] == "ok"
    assert observed["cmd"][observed["cmd"].index("--backend") + 1] == "openai"
    assert observed["env"]["OPENAI_BASE_URL"] == "http://127.0.0.1:1234/v1"
    assert observed["env"]["OPENAI_MODEL"] == "local-qwen"
    assert observed["env"]["OPENAI_API_KEY"] == "local"

    # Also overrides blank OPENAI_API_KEY="" on loopback servers.
    monkeypatch.setenv("OPENAI_API_KEY", "")
    assert GraphifyBridge(local_cfg, local_client).reindex()["status"] == "ok"
    assert observed["env"]["OPENAI_API_KEY"] == "local"


def test_rescue_redacts_secrets_before_sending_to_cloud_provider(
    tmp_vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    claude_dir = tmp_path / "claude" / "demo"
    claude_dir.mkdir(parents=True)
    transcript = claude_dir / "sess-cloud.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "sess-cloud",
                "cwd": "/repos/demo",
                "timestamp": "2026-12-23T12:00:00Z",
                "message": {"role": "user", "content": f"Deploy using {secret}"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    outbound_bodies: list[str] = []

    def fake_post(url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> _FakeResponse:
        serialized = __import__("json").dumps(json)
        outbound_bodies.append(serialized)
        return _FakeResponse(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "content": __import__("json").dumps(
                                {
                                    "title": "Cloud Rescue",
                                    "goal": "Finish deploy",
                                    "current_state": "Stopped before push",
                                    "decisions": ["Rotate token"],
                                    "next_step": "Verify CI",
                                    "blockers": [],
                                }
                            )
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(httpx, "post", fake_post)

    vault = VaultStore(tmp_vault)
    indexer = Tier1Indexer(vault)
    client = OpenAICompatibleClient(
        base_url="https://openrouter.ai/api/v1",
        model="openai/gpt-5.4-mini",
        api_key="sk-or-cloud-test",
    )
    pipeline = RescuePipeline(
        vault=vault,
        indexer=indexer,
        ollama=client,
        adapters=[ClaudeCodeAdapter(base_dir=tmp_path / "claude")],
    )
    result = pipeline.rescue(agent="claude", transcript_path=transcript)
    assert result["status"] == "ok"
    assert result["mode"] == "openai"
    assert len(outbound_bodies) == 1
    assert secret not in outbound_bodies[0]
    assert REDACTED_MARKER in outbound_bodies[0]

    # NullLLMClient cleanly falls back to raw-fallback mode.
    fallback_res = RescuePipeline(
        vault=vault,
        indexer=indexer,
        ollama=NullLLMClient(),
        adapters=[ClaudeCodeAdapter(base_dir=tmp_path / "claude")],
    ).rescue(agent="claude", transcript_path=transcript)
    assert fallback_res["status"] == "ok"
    assert fallback_res["mode"] == "raw-fallback"


def test_linter_semantic_handles_null_and_cloud_providers(
    tmp_vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = VaultStore(tmp_vault)
    store.save_knowledge("Rule A", "api", "Use REST.", agent="claude", project="API")
    store.save_knowledge("Rule B", "api", "Use GraphQL.", agent="claude", project="API")

    null_report = VaultLinter(store, ollama=NullLLMClient()).lint(semantic=True)
    assert null_report.semantic_checked is False
    assert any(i.code == "LLM_UNAVAILABLE" and i.severity == "info" for i in null_report.issues)

    unconf = OpenAICompatibleClient(base_url="https://api.openai.com/v1", model="gpt-5.4-mini", api_key=None)
    unconf_report = VaultLinter(store, ollama=unconf).lint(semantic=True)
    assert unconf_report.semantic_checked is False
    assert any(i.code == "LLM_UNAVAILABLE" and i.severity == "info" for i in unconf_report.issues)

    conf = OpenAICompatibleClient(base_url="https://api.openai.com/v1", model="gpt-5.4-mini", api_key="sk-x")
    monkeypatch.setattr(conf, "generate", lambda prompt, system=None, json_mode=False: "not json")
    parse_report = VaultLinter(store, ollama=conf).lint(semantic=True)
    assert parse_report.semantic_checked is False
    assert any(i.code == "LLM_PARSE_ERROR" and i.severity == "info" for i in parse_report.issues)


def test_cli_doctor_and_status_cloud_and_none_without_leaking_keys(
    tmp_vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("BRAIN_VAULT_PATH", str(tmp_vault))
    secret_key = "sk-super-secret-do-not-print-123456"

    # Zero-LLM mode -> [PASS] llm: disabled
    (tmp_vault / ".env").write_text("BRAIN_LLM_PROVIDER=none\n", encoding="utf-8")
    doc_none = runner.invoke(app, ["doctor"])
    assert doc_none.exit_code == 0, doc_none.output
    assert "[PASS] llm:" in doc_none.output
    assert "none" in doc_none.output
    stat_none = runner.invoke(app, ["status"])
    assert stat_none.exit_code == 0, stat_none.output
    assert "LLM (none):" in stat_none.output

    # Cloud provider with key -> [PASS] llm: and key never printed
    for provider, env_var in (
        ("openai", "OPENAI_API_KEY"),
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("gemini", "GEMINI_API_KEY"),
    ):
        (tmp_vault / ".env").write_text(
            f"BRAIN_LLM_PROVIDER={provider}\n{env_var}={secret_key}\n",
            encoding="utf-8",
        )
        doc_res = runner.invoke(app, ["doctor"])
        assert doc_res.exit_code == 0, doc_res.output
        assert "[PASS] llm:" in doc_res.output
        assert provider in doc_res.output
        assert secret_key not in doc_res.output

        stat_res = runner.invoke(app, ["status"])
        assert stat_res.exit_code == 0, stat_res.output
        assert f"LLM ({provider}):" in stat_res.output
        assert secret_key not in stat_res.output

    # Cloud provider missing key -> [WARN] llm: (non-fatal exit 0)
    (tmp_vault / ".env").write_text("BRAIN_LLM_PROVIDER=openai\n", encoding="utf-8")
    doc_warn = runner.invoke(app, ["doctor"])
    assert doc_warn.exit_code == 0, doc_warn.output
    assert "[WARN] llm:" in doc_warn.output


def test_cloud_clients_refuse_remote_cleartext_http_but_allow_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network_called = False

    def fail_network(*args: Any, **kwargs: Any) -> Any:
        nonlocal network_called
        network_called = True
        raise AssertionError("Must not send API keys over cleartext remote http://")

    monkeypatch.setattr(httpx, "post", fail_network)
    monkeypatch.setattr(httpx, "get", fail_network)

    insecure_clients = [
        OpenAICompatibleClient(
            base_url="http://openrouter.ai/api/v1",
            model="openai/gpt-5.4-mini",
            api_key="sk-secret",
        ),
        AnthropicClient(
            base_url="http://api.anthropic.com",
            model="claude-haiku-5-5",
            api_key="sk-ant-secret",
        ),
        GeminiClient(
            base_url="http://generativelanguage.googleapis.com/v1beta",
            model="gemini-3.8-flash",
            api_key="AIza-secret",
        ),
    ]

    for client in insecure_clients:
        assert client.is_available() is False
        assert client.generate("hello") is None
        level, detail = client.status_summary()
        assert level == "WARN"
        assert "cleartext http://" in detail
        assert "secret" not in detail

    assert network_called is False

    # Loopback http:// with an API key remains allowed.
    seen: list[dict[str, Any]] = []

    def ok_get(url: str, *, headers: dict[str, str] | None = None, timeout: float = 0) -> _FakeResponse:
        seen.append({"method": "GET", "url": url, "headers": headers or {}})
        return _FakeResponse(200, {"data": []})

    def ok_post(
        url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float
    ) -> _FakeResponse:
        seen.append({"method": "POST", "url": url, "headers": headers})
        return _FakeResponse(200, {"choices": [{"message": {"content": "local-ok"}}]})

    monkeypatch.setattr(httpx, "get", ok_get)
    monkeypatch.setattr(httpx, "post", ok_post)

    local_with_key = OpenAICompatibleClient(
        base_url="http://127.0.0.1:1234/v1",
        model="local-model",
        api_key="local-dev-key",
    )
    assert local_with_key.is_available() is True
    assert local_with_key.generate("ping") == "local-ok"
    assert any(call["headers"].get("Authorization") == "Bearer local-dev-key" for call in seen)

