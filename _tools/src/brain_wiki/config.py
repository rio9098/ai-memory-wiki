"""Dynamic, cross-platform runtime configuration for ai-memory-wiki."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field

DEFAULT_OLLAMA_HOST = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "qwen3:8b"
DEFAULT_OLLAMA_KEEP_ALIVE = "5m"
DEFAULT_HTTP_PORT = 8765


def _default_vault_path() -> Path:
    """Resolve the vault root dynamically from this module's location."""
    return Path(__file__).resolve().parents[3]


def _parse_dotenv(env_path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines from a .env file without mutating os.environ."""
    if not env_path.is_file():
        return {}

    values: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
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
    ollama_host: str = DEFAULT_OLLAMA_HOST
    ollama_model: str = DEFAULT_OLLAMA_MODEL
    ollama_keep_alive: str = DEFAULT_OLLAMA_KEEP_ALIVE
    http_port: int = DEFAULT_HTTP_PORT
    http_token: str | None = None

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

        raw_port = _get("BRAIN_HTTP_PORT", str(DEFAULT_HTTP_PORT)).strip()
        http_port = int(raw_port) if raw_port else DEFAULT_HTTP_PORT

        raw_token = _get("BRAIN_HTTP_TOKEN", "").strip()
        http_token = raw_token or None

        return cls(
            vault_path=resolved_vault,
            ollama_host=_get("OLLAMA_HOST", DEFAULT_OLLAMA_HOST).strip() or DEFAULT_OLLAMA_HOST,
            ollama_model=_get("BRAIN_OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL).strip() or DEFAULT_OLLAMA_MODEL,
            ollama_keep_alive=_get("BRAIN_OLLAMA_KEEP_ALIVE", DEFAULT_OLLAMA_KEEP_ALIVE).strip()
            or DEFAULT_OLLAMA_KEEP_ALIVE,
            http_port=http_port,
            http_token=http_token,
        )
