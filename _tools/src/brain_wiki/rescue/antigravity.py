"""Read-only session log adapter for Antigravity JSONL transcripts."""

from __future__ import annotations

from pathlib import Path

from brain_wiki.rescue.base import (
    RawSessionExtract,
    matches_project_filter,
    mtime_utc,
    parse_iso_timestamp,
    safe_iter_jsonl,
)

_EVENT_ROLE_MAP: dict[str, str] = {
    "user_input": "USER",
    "planner_response": "ASSISTANT",
}
_DIRECT_ROLE_MAP: dict[str, str] = {
    "user": "USER",
    "assistant": "ASSISTANT",
}


def _infer_session_id(path: Path) -> str:
    if path.parent.name == "logs" and len(path.parents) >= 3:
        return path.parents[2].name
    return path.stem


class AntigravityAdapter:
    """Extract conversation turns read-only from Antigravity ``transcript.jsonl`` logs."""

    agent_name = "antigravity"

    def __init__(self, base_dir: Path | None = None) -> None:
        if base_dir is not None:
            self.base_dir = Path(base_dir)
        else:
            self.base_dir = Path.home() / ".gemini" / "antigravity" / "brain"

    def _parse_transcript(
        self,
        path: Path,
        project_filter: str | None,
    ) -> RawSessionExtract | None:
        if not path.is_file():
            return None

        resolved = path.resolve()
        updated_at = mtime_utc(resolved)
        session_id = _infer_session_id(resolved)
        turns: list[str] = []

        for entry in safe_iter_jsonl(resolved):
            raw_ts = entry.get("created_at") if "created_at" in entry else entry.get("timestamp")
            updated_at = parse_iso_timestamp(raw_ts, updated_at)

            raw_content = entry.get("content")
            if not isinstance(raw_content, str):
                continue
            text = raw_content.strip()
            if not text:
                continue

            entry_type = entry.get("type")
            role: str | None = None
            if isinstance(entry_type, str):
                lowered = entry_type.lower()
                role = _EVENT_ROLE_MAP.get(lowered) or _DIRECT_ROLE_MAP.get(lowered)
            if role is None:
                raw_role = entry.get("role")
                if isinstance(raw_role, str):
                    role = _DIRECT_ROLE_MAP.get(raw_role.lower())

            if role is None:
                continue
            turns.append(f"{role}: {text}")

        if not turns:
            return None

        if not matches_project_filter(
            project_filter,
            session_id,
            resolved.as_posix(),
            "\n".join(turns),
        ):
            return None

        return RawSessionExtract(
            agent=self.agent_name,
            session_id=session_id,
            updated_at=updated_at,
            project_hint=None,
            turns=turns,
            source_path=resolved,
        )

    def find_latest(
        self,
        project_filter: str | None = None,
        transcript_path: Path | None = None,
    ) -> RawSessionExtract | None:
        """Locate and parse the most recent matching Antigravity transcript."""
        if transcript_path is not None:
            return self._parse_transcript(Path(transcript_path), project_filter)

        if not self.base_dir.is_dir():
            return None

        candidates: list[tuple[float, Path]] = []
        for path in self.base_dir.glob("*/.system_generated/logs/transcript.jsonl"):
            try:
                if path.is_file():
                    candidates.append((path.stat().st_mtime, path))
            except OSError:
                continue
        candidates.sort(key=lambda item: item[0], reverse=True)

        for _, path in candidates:
            extracted = self._parse_transcript(path, project_filter)
            if extracted is not None:
                return extracted
        return None
