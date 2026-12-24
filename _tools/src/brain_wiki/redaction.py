"""Secret redaction utilities applied before any automated vault write."""

from __future__ import annotations

import re

REDACTED_MARKER = "[REDACTED]"

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----|[\s\S]*$)"
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\b(Bearer\s+)(?=[A-Za-z0-9._~+/=-]*[\d_~+/=]|[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)([A-Za-z0-9._~+/=-]{10,})"
)
_BASIC_AUTH_RE = re.compile(
    r"(?i:\b(Basic\s+))(?=[A-Za-z0-9+/]*[\d+/=]|[A-Za-z]*[a-z][A-Z]|[A-Za-z]*[A-Z]{2}[a-z])([A-Za-z0-9+/]{12,}={0,2})"
)
_URL_CRED_RE = re.compile(
    r"(?i)\b([a-z][a-z0-9+.-]*://)([^\s/?#@:]+:[^\s/?#@]+)(@)"
)
_ENV_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])([A-Za-z0-9_-]*(?:api[-_]?key|secret|token|password))(\s*[:=]\s*)"
    r"(?:\"([^\n\"]{6,})\"|'([^\n']{6,})'|([^\s'\"]{6,}))"
)
_BENIGN_ENV_VALUES: frozenset[str] = frozenset(
    {
        "none",
        "null",
        "true",
        "false",
        "unset",
        "empty",
        "missing",
        "disabled",
        "enabled",
        "required",
        "optional",
        "example",
        "placeholder",
        "redacted",
    }
)
_RAW_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bnpm_[A-Za-z0-9]{30,}"),
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bgsk_[A-Za-z0-9]{20,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z-]+"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
)


def _is_already_redacted(value: str) -> bool:
    return value == REDACTED_MARKER


def redact_secrets(text: str) -> tuple[str, int]:
    """Scrub likely secrets, private keys, and tokens from text.

    Returns ``(redacted_text, replacement_count)``. Calling this function
    repeatedly on its own output is idempotent and yields count ``0``.
    """
    if not text:
        return text, 0

    total = 0

    def _replace_pem(_match: re.Match[str]) -> str:
        nonlocal total
        total += 1
        return REDACTED_MARKER

    def _replace_auth_scheme(match: re.Match[str]) -> str:
        nonlocal total
        if _is_already_redacted(match.group(2)):
            return match.group(0)
        total += 1
        return f"{match.group(1)}{REDACTED_MARKER}"

    def _replace_url_cred(match: re.Match[str]) -> str:
        nonlocal total
        if _is_already_redacted(match.group(2)):
            return match.group(0)
        total += 1
        return f"{match.group(1)}{REDACTED_MARKER}{match.group(3)}"

    def _replace_env_secret(match: re.Match[str]) -> str:
        nonlocal total
        key, sep = match.group(1), match.group(2)
        if match.group(3) is not None:
            quote, value = '"', match.group(3)
        elif match.group(4) is not None:
            quote, value = "'", match.group(4)
        else:
            quote, value = "", match.group(5)
        if _is_already_redacted(value) or value.strip().lower() in _BENIGN_ENV_VALUES:
            return match.group(0)
        total += 1
        return f"{key}{sep}{quote}{REDACTED_MARKER}{quote}"

    def _replace_raw(_match: re.Match[str]) -> str:
        nonlocal total
        total += 1
        return REDACTED_MARKER

    redacted = _PEM_PRIVATE_KEY_RE.sub(_replace_pem, text)
    redacted = _BEARER_TOKEN_RE.sub(_replace_auth_scheme, redacted)
    redacted = _BASIC_AUTH_RE.sub(_replace_auth_scheme, redacted)
    redacted = _URL_CRED_RE.sub(_replace_url_cred, redacted)
    redacted = _ENV_SECRET_RE.sub(_replace_env_secret, redacted)
    for pattern in _RAW_TOKEN_PATTERNS:
        redacted = pattern.sub(_replace_raw, redacted)

    return redacted, total
