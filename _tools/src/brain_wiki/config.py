"""Dynamic, cross-platform runtime configuration for ai-memory-wiki."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, Field

LLMProvider = Literal["ollama", "openai", "anthropic", "gemini", "none"]
VALID_LLM_PROVIDERS: tuple[str, ...] = ("ollama", "openai", "anthropic", "gemini", "none")

DEFAULT_LLM_PROVIDER: LLMProvider = "ollama"
DEFAULT_OLLAMA_HOST = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "qwen3:8b"
DEFAULT_OLLAMA_KEEP_ALIVE = "5m"
DEFAULT_OPENAI_MODEL = "gpt-5.4-mini"
DEFAULT_ANTHROPIC_MODEL = "claude-haiku-5-5"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_HTTP_PORT = 8765


def _default_vault_path() -> Path:
    """Resolve the vault root dynamically from this module's location."""
    return Path(__file__).resolve().parents[3]


def _parse_dotenv(env_path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines from a .env file without mutating os.environ."""
    if not env_path.is_file():
        return {}

    values: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        values[key] = val
    return values


class BrainConfig(BaseModel):
    """Runtime configuration resolved from explicit overrides, OS env, and `<vault>/.env`."""

    vault_path: Path = Field(default_factory=_default_vault_path)
    llm_provider: LLMProvider = DEFAULT_LLM_PROVIDER
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: str | None = None
    llm_token_budget: int | None = Field(default=None, gt=0)
    ollama_host: str = DEFAULT_OLLAMA_HOST
    ollama_model: str = DEFAULT_OLLAMA_MODEL
    ollama_keep_alive: str = DEFAULT_OLLAMA_KEEP_ALIVE
    http_port: int = DEFAULT_HTTP_PORT
    http_token: str | None = None

    @property
    def effective_llm_model(self) -> str:
        """Return the effective model name for the configured ``llm_provider``."""
        if self.llm_provider == "ollama":
            return self.llm_model or self.ollama_model
        if self.llm_provider == "openai":
            return self.llm_model or DEFAULT_OPENAI_MODEL
        if self.llm_provider == "anthropic":
            return self.llm_model or DEFAULT_ANTHROPIC_MODEL
        if self.llm_provider == "gemini":
            return self.llm_model or DEFAULT_GEMINI_MODEL
        return ""

    @classmethod
    def from_env(cls, vault_override: Path | None = None) -> BrainConfig:
        """Load configuration from `<vault>/.env` without overriding explicit OS env vars."""
        if vault_override is not None:
            resolved_vault = Path(vault_override).expanduser().resolve()
        else:
            env_vault = os.environ.get("BRAIN_VAULT_PATH", "").strip()
            resolved_vault = Path(env_vault).expanduser().resolve() if env_vault else _default_vault_path()

        dotenv_values = _parse_dotenv(resolved_vault / ".env")

        def _get(key: str, default: str = "") -> str:
            os_val = os.environ.get(key)
            if os_val is not None:
                return os_val
            return dotenv_values.get(key, default)

        raw_provider = _get("BRAIN_LLM_PROVIDER", DEFAULT_LLM_PROVIDER).strip().lower()
        if not raw_provider:
            raw_provider = DEFAULT_LLM_PROVIDER
        if raw_provider not in VALID_LLM_PROVIDERS:
            allowed = ", ".join(VALID_LLM_PROVIDERS)
            raise ValueError(f"Unknown BRAIN_LLM_PROVIDER {raw_provider!r}. Expected one of: {allowed}")
        llm_provider = cast(LLMProvider, raw_provider)

        raw_base_url = _get("BRAIN_LLM_BASE_URL", "").strip()
        if not raw_base_url and llm_provider == "openai":
            raw_base_url = _get("OPENAI_BASE_URL", "").strip()
        llm_base_url = raw_base_url or None

        raw_llm_model = _get("BRAIN_LLM_MODEL", "").strip()
        if not raw_llm_model and llm_provider == "openai":
            raw_llm_model = _get("OPENAI_MODEL", "").strip()
        llm_model = raw_llm_model or None

        raw_api_key = _get("BRAIN_LLM_API_KEY", "").strip()
        if not raw_api_key:
            if llm_provider == "openai":
                raw_api_key = _get("OPENAI_API_KEY", "").strip()
            elif llm_provider == "anthropic":
                raw_api_key = _get("ANTHROPIC_API_KEY", "").strip()
            elif llm_provider == "gemini":
                raw_api_key = _get("GEMINI_API_KEY", "").strip() or _get("GOOGLE_API_KEY", "").strip()
        llm_api_key = raw_api_key or None

        raw_budget = _get("BRAIN_LLM_TOKEN_BUDGET", "").strip()
        if raw_budget and not (raw_budget.isdecimal() and int(raw_budget) > 0):
            raise ValueError(f"BRAIN_LLM_TOKEN_BUDGET must be a positive whole number, got {raw_budget!r}")
        llm_token_budget = int(raw_budget) if raw_budget else None

        raw_port = _get("BRAIN_HTTP_PORT", str(DEFAULT_HTTP_PORT)).strip()
        http_port = int(raw_port) if raw_port else DEFAULT_HTTP_PORT

        raw_token = _get("BRAIN_HTTP_TOKEN", "").strip()
        http_token = raw_token or None

        return cls(
            vault_path=resolved_vault,
            llm_provider=llm_provider,
            llm_base_url=llm_base_url,
            llm_model=llm_model,
            llm_api_key=llm_api_key,
            llm_token_budget=llm_token_budget,
            ollama_host=_get("OLLAMA_HOST", DEFAULT_OLLAMA_HOST).strip() or DEFAULT_OLLAMA_HOST,
            ollama_model=_get("BRAIN_OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL).strip() or DEFAULT_OLLAMA_MODEL,
            ollama_keep_alive=_get("BRAIN_OLLAMA_KEEP_ALIVE", DEFAULT_OLLAMA_KEEP_ALIVE).strip()
            or DEFAULT_OLLAMA_KEEP_ALIVE,
            http_port=http_port,
            http_token=http_token,
        )
