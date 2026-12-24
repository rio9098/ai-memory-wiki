"""Shared models, protocol, and safe parsing helpers for session rescue adapters."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel

_TRUNCATION_SUFFIX = "..."


class RawSessionExtract(BaseModel):
    """Normalized conversation turns extracted read-only from an agent session."""

    agent: str
    session_id: str
    updated_at: datetime
    project_hint: str | None = None
    turns: list[str]
    source_path: Path


class RescueAdapter(Protocol):
    """Read-only adapter locating and extracting the latest session for an agent."""

    agent_name: str

    def find_latest(
        self,
        project_filter: str | None = None,
        transcript_path: Path | None = None,
    ) -> RawSessionExtract | None: ...


def _clip_turn(text: str, max_turn_chars: int) -> str:
    if len(text) <= max_turn_chars:
        return text
    if max_turn_chars <= len(_TRUNCATION_SUFFIX):
        return text[:max_turn_chars]
    return text[: max_turn_chars - len(_TRUNCATION_SUFFIX)].rstrip() + _TRUNCATION_SUFFIX


def trim_turns(
    turns: list[str],
    max_chars: int = 8000,
    max_turn_chars: int = 600,
) -> list[str]:
    """Keep the most recent turns within ``max_chars``, capping each turn length."""
    if max_chars <= 0 or max_turn_chars <= 0 or not turns:
        return []

    cleaned = [turn.strip() for turn in turns if turn and turn.strip()]
    if not cleaned:
        return []

    selected: list[str] = []
    used_chars = 0
    for turn in reversed(cleaned):
        clipped = _clip_turn(turn, max_turn_chars)
        sep_cost = 1 if selected else 0
        if used_chars + sep_cost + len(clipped) > max_chars:
            if not selected:
                selected.append(_clip_turn(clipped, max_chars))
            break
        selected.append(clipped)
        used_chars += sep_cost + len(clipped)

    selected.reverse()
    return selected


def mtime_utc(path: Path) -> datetime:
    """Return a file's mtime as a timezone-aware UTC datetime."""
    try:
        ts = path.stat().st_mtime
    except OSError:
        return datetime.now(timezone.utc).replace(microsecond=0)
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0)


def parse_iso_timestamp(value: object, fallback: datetime) -> datetime:
    """Parse an ISO-8601 timestamp string into UTC, returning ``fallback`` on failure."""
    if not isinstance(value, str):
        return fallback
    raw = value.strip()
    if not raw:
        return fallback
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return fallback
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def safe_iter_jsonl(path: Path) -> Iterator[dict[str, object]]:
    """Stream a JSONL file line-by-line, cleanly skipping truncated or malformed lines."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    yield parsed
    except OSError:
        return


def matches_project_filter(project_filter: str | None, *candidates: str | None) -> bool:
    """Return True when ``project_filter`` is unset or matches any candidate case-insensitively."""
    if not project_filter or not project_filter.strip():
        return True
    needle = project_filter.strip().lower()
    for candidate in candidates:
        if candidate and needle in candidate.lower():
            return True
    return False
