"""Pluggable pure-httpx LLM provider clients and factory for ai-memory-wiki."""

from __future__ import annotations

import ipaddress
import re
from typing import Literal, Protocol
from urllib.parse import urlparse

import httpx

from brain_wiki.config import (
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_OPENAI_MODEL,
    BrainConfig,
)
from brain_wiki.ollama_client import OllamaClient

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_ANTHROPIC_VERSION = "2023-06-01"
_HEALTH_CHECK_TIMEOUT_S = 2.5

_JSON_FENCE_RE = re.compile(
    r"^\s*```(?:json)?\s*\r?\n?(.*?)\r?\n?```\s*$",
    re.DOTALL | re.IGNORECASE,
)


class LLMClient(Protocol):
    """Protocol implemented by local Ollama, cloud HTTP, and null LLM clients."""

    provider: str
    model: str

    def is_available(self) -> bool: ...

    def model_installed(self) -> bool: ...

    def generate(
        self,
        prompt: str,
        system: str | None = None,
        json_mode: bool = False,
    ) -> str | None: ...

    def status_summary(self) -> tuple[Literal["PASS", "WARN"], str]: ...


def _strip_json_fences(text: str) -> str:
    """Strip an outer Markdown ```json ... ``` fence when present."""
    match = _JSON_FENCE_RE.match(text)
    return match.group(1).strip() if match else text


def _is_loopback_url(url: str) -> bool:
    """Return True if ``url`` targets a loopback host (127.0.0.1, localhost, or ::1)."""
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except ValueError:
        return False
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


def _is_insecure_remote_http(url: str) -> bool:
    """Return True when ``url`` uses cleartext ``http://`` for a non-loopback host."""
    try:
        scheme = (urlparse(url).scheme or "").strip().lower()
    except ValueError:
        return False
    return scheme == "http" and not _is_loopback_url(url)


def _safe_url_label(url: str) -> str:
    """Format a URL for display without userinfo, query strings, or fragments."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return "<invalid-url>"
    if not parsed.scheme or not parsed.netloc:
        return "<invalid-url>"
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    return f"{parsed.scheme}://{netloc}{parsed.path}".rstrip("/")


class OpenAICompatibleClient:
    """Pure-httpx client for OpenAI and OpenAI-compatible chat-completions endpoints."""

    def __init__(
        self,
        base_url: str = DEFAULT_OPENAI_BASE_URL,
        model: str = DEFAULT_OPENAI_MODEL,
        api_key: str | None = None,
        timeout: float = 60.0,
    ) -> None:
        self.provider: str = "openai"
        self.base_url = (base_url.strip() or DEFAULT_OPENAI_BASE_URL).rstrip("/")
        self.model = model
        self.api_key = api_key.strip() if api_key else None
        self.timeout = timeout

    def _auth_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def is_available(self) -> bool:
        """Probe loopback ``/models``; for remote URLs require HTTPS + API key without network calls."""
        if _is_loopback_url(self.base_url):
            headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
            try:
                response = httpx.get(
                    f"{self.base_url}/models",
                    headers=headers,
                    timeout=_HEALTH_CHECK_TIMEOUT_S,
                )
                response.raise_for_status()
            except (httpx.HTTPError, ValueError, OSError):
                return False
            return True
        if _is_insecure_remote_http(self.base_url):
            return False
        return bool(self.api_key)

    def model_installed(self) -> bool:
        """Return availability status without issuing extra remote model-listing requests."""
        return self.is_available()

    def status_summary(self) -> tuple[Literal["PASS", "WARN"], str]:
        """Return a secret-free ``(level, detail)`` summary for doctor/status output."""
        label = _safe_url_label(self.base_url)
        if _is_loopback_url(self.base_url):
            if self.is_available():
                return ("PASS", f"openai ({self.model} @ {label})")
            return ("WARN", f"openai local server offline at {label} (Tier 1 & raw-fallback active)")
        if _is_insecure_remote_http(self.base_url):
            return (
                "WARN",
                f"openai refusing cleartext http:// remote URL ({label}); use https:// or a loopback host",
            )
        if self.api_key:
            return ("PASS", f"openai ({self.model} @ {label}, API key configured)")
        return (
            "WARN",
            f"openai API key missing for {label} "
            "(set BRAIN_LLM_API_KEY or OPENAI_API_KEY; Tier 1 & raw-fallback active)",
        )

    def generate(
        self,
        prompt: str,
        system: str | None = None,
        json_mode: bool = False,
    ) -> str | None:
        """Call ``POST {base_url}/chat/completions`` with a single 400 fallback for ``response_format``."""
        if self.api_key and _is_insecure_remote_http(self.base_url):
            return None
        messages: list[dict[str, str]] = []
        if system is not None:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        payload: dict[str, object] = {
            "model": self.model,
            "messages": messages,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        endpoint = f"{self.base_url}/chat/completions"
        headers = self._auth_headers()
        try:
            response = httpx.post(
                endpoint,
                json=payload,
                headers=headers,
                timeout=self.timeout,
            )
            if json_mode and response.status_code == 400:
                fallback_payload = {k: v for k, v in payload.items() if k != "response_format"}
                response = httpx.post(
                    endpoint,
                    json=fallback_payload,
                    headers=headers,
                    timeout=self.timeout,
                )
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError, OSError):
            return None

        if not isinstance(data, dict):
            return None
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return None
        first = choices[0]
        if not isinstance(first, dict):
            return None
        message = first.get("message")
        if not isinstance(message, dict):
            return None
        content = message.get("content")
        if not isinstance(content, str):
            return None
        return _strip_json_fences(content) if json_mode else content


class AnthropicClient:
    """Pure-httpx client for the Anthropic Messages API."""

    def __init__(
        self,
        model: str = DEFAULT_ANTHROPIC_MODEL,
        api_key: str | None = None,
        base_url: str = DEFAULT_ANTHROPIC_BASE_URL,
        timeout: float = 60.0,
    ) -> None:
        self.provider: str = "anthropic"
        self.base_url = (base_url.strip() or DEFAULT_ANTHROPIC_BASE_URL).rstrip("/")
        self.model = model
        self.api_key = api_key.strip() if api_key else None
        self.timeout = timeout

    def is_available(self) -> bool:
        """Return True when an Anthropic API key is configured over a safe URL (no network call)."""
        if _is_insecure_remote_http(self.base_url):
            return False
        return bool(self.api_key)

    def model_installed(self) -> bool:
        """Return True when an Anthropic API key is configured."""
        return self.is_available()

    def status_summary(self) -> tuple[Literal["PASS", "WARN"], str]:
        """Return a secret-free ``(level, detail)`` summary for doctor/status output."""
        label = _safe_url_label(self.base_url)
        if _is_insecure_remote_http(self.base_url):
            return (
                "WARN",
                f"anthropic refusing cleartext http:// remote URL ({label}); use https:// or a loopback host",
            )
        if self.api_key:
            return ("PASS", f"anthropic ({self.model} @ {label}, API key configured)")
        return (
            "WARN",
            "anthropic API key missing "
            "(set BRAIN_LLM_API_KEY or ANTHROPIC_API_KEY; Tier 1 & raw-fallback active)",
        )

    def generate(
        self,
        prompt: str,
        system: str | None = None,
        json_mode: bool = False,
    ) -> str | None:
        """Call ``POST {base_url}/v1/messages`` and return joined text blocks."""
        if not self.api_key or _is_insecure_remote_http(self.base_url):
            return None

        payload: dict[str, object] = {
            "model": self.model,
            "max_tokens": 2048,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system is not None:
            payload["system"] = system

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "Content-Type": "application/json",
        }
        endpoint = (
            f"{self.base_url}/messages"
            if self.base_url.endswith("/v1")
            else f"{self.base_url}/v1/messages"
        )
        try:
            response = httpx.post(
                endpoint,
                json=payload,
                headers=headers,
                timeout=self.timeout,
            )
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError, OSError):
            return None

        if not isinstance(data, dict):
            return None
        blocks = data.get("content")
        if not isinstance(blocks, list):
            return None
        parts = [
            block["text"]
            for block in blocks
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        if not parts:
            return None
        text = "".join(parts)
        return _strip_json_fences(text) if json_mode else text


class GeminiClient:
    """Pure-httpx client for the Google Gemini ``generateContent`` REST API."""

    def __init__(
        self,
        model: str = DEFAULT_GEMINI_MODEL,
        api_key: str | None = None,
        base_url: str = DEFAULT_GEMINI_BASE_URL,
        timeout: float = 60.0,
    ) -> None:
        self.provider: str = "gemini"
        self.base_url = (base_url.strip() or DEFAULT_GEMINI_BASE_URL).rstrip("/")
        self.model = model
        self.api_key = api_key.strip() if api_key else None
        self.timeout = timeout

    def is_available(self) -> bool:
        """Return True when a Gemini API key is configured over a safe URL (no network call)."""
        if _is_insecure_remote_http(self.base_url):
            return False
        return bool(self.api_key)

    def model_installed(self) -> bool:
        """Return True when a Gemini API key is configured."""
        return self.is_available()

    def status_summary(self) -> tuple[Literal["PASS", "WARN"], str]:
        """Return a secret-free ``(level, detail)`` summary for doctor/status output."""
        label = _safe_url_label(self.base_url)
        if _is_insecure_remote_http(self.base_url):
            return (
                "WARN",
                f"gemini refusing cleartext http:// remote URL ({label}); use https:// or a loopback host",
            )
        if self.api_key:
            return ("PASS", f"gemini ({self.model} @ {label}, API key configured)")
        return (
            "WARN",
            "gemini API key missing "
            "(set BRAIN_LLM_API_KEY, GEMINI_API_KEY, or GOOGLE_API_KEY; Tier 1 & raw-fallback active)",
        )

    def generate(
        self,
        prompt: str,
        system: str | None = None,
        json_mode: bool = False,
    ) -> str | None:
        """Call ``POST {base_url}/models/{model}:generateContent`` with API key in header."""
        if not self.api_key or _is_insecure_remote_http(self.base_url):
            return None

        payload: dict[str, object] = {
            "contents": [{"parts": [{"text": prompt}]}],
        }
        if system is not None:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        if json_mode:
            payload["generationConfig"] = {"responseMimeType": "application/json"}

        model_name = self.model.removeprefix("models/")
        endpoint = f"{self.base_url}/models/{model_name}:generateContent"
        headers = {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }
        try:
            response = httpx.post(
                endpoint,
                json=payload,
                headers=headers,
                timeout=self.timeout,
            )
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError, OSError):
            return None

        if not isinstance(data, dict):
            return None
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            return None
        first = candidates[0]
        if not isinstance(first, dict):
            return None
        content = first.get("content")
        if not isinstance(content, dict):
            return None
        parts = content.get("parts")
        if not isinstance(parts, list):
            return None
        texts = [
            part["text"]
            for part in parts
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        if not texts:
            return None
        text = "".join(texts)
        return _strip_json_fences(text) if json_mode else text


class NullLLMClient:
    """No-op client used when ``BRAIN_LLM_PROVIDER=none`` (Tier 1 FTS5 & raw fallback only)."""

    def __init__(self) -> None:
        self.provider: str = "none"
        self.model: str = ""

    def is_available(self) -> bool:
        return False

    def model_installed(self) -> bool:
        return False

    def generate(
        self,
        prompt: str,
        system: str | None = None,
        json_mode: bool = False,
    ) -> str | None:
        return None

    def status_summary(self) -> tuple[Literal["PASS", "WARN"], str]:
        return ("PASS", "disabled (BRAIN_LLM_PROVIDER=none; Tier 1 FTS5 & raw-fallback active)")


def create_llm_client(config: BrainConfig) -> LLMClient:
    """Instantiate the configured ``LLMClient`` from ``config``."""
    provider = config.llm_provider
    if provider == "ollama":
        return OllamaClient(
            host=config.ollama_host,
            model=config.effective_llm_model,
            keep_alive=config.ollama_keep_alive,
        )
    if provider == "openai":
        return OpenAICompatibleClient(
            base_url=config.llm_base_url or DEFAULT_OPENAI_BASE_URL,
            model=config.effective_llm_model,
            api_key=config.llm_api_key,
        )
    if provider == "anthropic":
        return AnthropicClient(
            model=config.effective_llm_model,
            api_key=config.llm_api_key,
            base_url=config.llm_base_url or DEFAULT_ANTHROPIC_BASE_URL,
        )
    if provider == "gemini":
        return GeminiClient(
            model=config.effective_llm_model,
            api_key=config.llm_api_key,
            base_url=config.llm_base_url or DEFAULT_GEMINI_BASE_URL,
        )
    if provider == "none":
        return NullLLMClient()
    raise ValueError(f"Unknown LLM provider: {provider!r}")
