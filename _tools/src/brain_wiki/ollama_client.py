"""On-demand Ollama HTTP client with VRAM keep-alive control and graceful offline fallback."""

from __future__ import annotations

from typing import Literal

import httpx

_HEALTH_CHECK_TIMEOUT_S = 2.5


class OllamaClient:
    """Thin resilient client around a local or configured Ollama HTTP API."""

    def __init__(
        self,
        host: str,
        model: str,
        keep_alive: str = "5m",
        timeout: float = 60.0,
    ) -> None:
        self.provider: str = "ollama"
        self.host = host.rstrip("/")
        self.model = model
        self.keep_alive = keep_alive
        self.timeout = timeout

    def _fetch_tags(self) -> dict[str, object] | None:
        try:
            response = httpx.get(
                f"{self.host}/api/tags",
                timeout=_HEALTH_CHECK_TIMEOUT_S,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError, OSError):
            return None
        return payload if isinstance(payload, dict) else None

    def is_available(self) -> bool:
        """Return True if the Ollama server responds cleanly to ``GET /api/tags``."""
        return self._fetch_tags() is not None

    def model_installed(self) -> bool:
        """Return True if ``self.model`` (or ``<model>:latest``) is installed in Ollama."""
        payload = self._fetch_tags()
        if payload is None:
            return False
        models = payload.get("models")
        if not isinstance(models, list):
            return False

        candidates = {self.model, f"{self.model}:latest"}
        for entry in models:
            if not isinstance(entry, dict):
                continue
            for key in ("name", "model"):
                value = entry.get(key)
                if isinstance(value, str) and value in candidates:
                    return True
        return False

    def generate(
        self,
        prompt: str,
        system: str | None = None,
        json_mode: bool = False,
        think: bool | None = None,
    ) -> str | None:
        """Call ``POST /api/generate`` with ``keep_alive`` set; return None on any error.

        When ``json_mode=True`` and ``think is None``, sends ``"think": False`` so thinking
        models return structured JSON promptly. Retries once without ``"think"`` if an older
        Ollama server responds with HTTP 400.
        """
        payload: dict[str, object] = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": self.keep_alive,
        }
        if system is not None:
            payload["system"] = system
        if json_mode:
            payload["format"] = "json"
        effective_think = False if (json_mode and think is None) else think
        if effective_think is not None:
            payload["think"] = effective_think

        try:
            response = httpx.post(
                f"{self.host}/api/generate",
                json=payload,
                timeout=self.timeout,
            )
            if response.status_code == 400 and "think" in payload:
                retry_payload = {k: v for k, v in payload.items() if k != "think"}
                response = httpx.post(
                    f"{self.host}/api/generate",
                    json=retry_payload,
                    timeout=self.timeout,
                )
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError, OSError):
            return None

        if not isinstance(data, dict):
            return None
        text = data.get("response")
        return text if isinstance(text, str) else None

    def status_summary(self) -> tuple[Literal["PASS", "WARN"], str]:
        """Return a secret-free ``(level, detail)`` summary of Ollama readiness."""
        if self.is_available():
            if self.model_installed():
                return ("PASS", f"{self.host} ({self.model} installed)")
            return ("WARN", f"{self.host} reachable, model {self.model} missing")
        return ("WARN", f"{self.host} offline (Tier 1 & raw-fallback active)")
