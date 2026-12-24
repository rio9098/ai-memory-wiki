"""Read-only session log adapter for Claude Code JSONL transcripts."""

from __future__ import annotations

from pathlib import Path

from brain_wiki.rescue.base import (
    RawSessionExtract,
    matches_project_filter,
    mtime_utc,
    parse_iso_timestamp,
    safe_iter_jsonl,
)


def _extract_content_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "text":
                continue
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        return "\n".join(parts)
    return ""


class ClaudeCodeAdapter:
    """Extract conversation turns read-only from ``~/.claude/projects/**/*.jsonl``."""

    agent_name = "claude-code"

    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else Path.home() / ".claude" / "projects"

    def _parse_transcript(
        self,
        path: Path,
        project_filter: str | None,
        *,
        from_scan: bool,
    ) -> RawSessionExtract | None:
        if not path.is_file():
            return None

        resolved = path.resolve()
        updated_at = mtime_utc(resolved)
        session_id = resolved.stem
        cwd: str | None = None
        turns: list[str] = []

        for entry in safe_iter_jsonl(resolved):
            raw_sid = entry.get("sessionId")
            if isinstance(raw_sid, str) and raw_sid.strip():
                session_id = raw_sid.strip()

            raw_cwd = entry.get("cwd")
            if isinstance(raw_cwd, str) and raw_cwd.strip():
                cwd = raw_cwd.strip()

            updated_at = parse_iso_timestamp(entry.get("timestamp"), updated_at)

            entry_type = entry.get("type")
            message = entry.get("message")
            role: str | None = None
            content: object = None

            if isinstance(entry_type, str) and entry_type in ("user", "assistant"):
                role = entry_type
            if isinstance(message, dict):
                msg_role = message.get("role")
                if role is None and isinstance(msg_role, str) and msg_role in ("user", "assistant"):
                    role = msg_role
                content = message.get("content")
            else:
                content = entry.get("content")

            if role is None:
                continue
            text = _extract_content_text(content)
            if text:
                turns.append(f"{role.upper()}: {text}")

        if not turns:
            return None

        project_hint: str | None = None
        if cwd:
            project_hint = Path(cwd).name or cwd
        elif from_scan and resolved.parent != self.base_dir.resolve():
            project_hint = resolved.parent.name

        if not matches_project_filter(
            project_filter,
            cwd,
            project_hint,
            resolved.parent.name,
            resolved.as_posix(),
        ):
            return None

        return RawSessionExtract(
            agent=self.agent_name,
            session_id=session_id,
            updated_at=updated_at,
            project_hint=project_hint,
            turns=turns,
            source_path=resolved,
        )

    def find_latest(
        self,
        project_filter: str | None = None,
        transcript_path: Path | None = None,
    ) -> RawSessionExtract | None:
        """Locate and parse the most recent matching Claude Code transcript."""
        if transcript_path is not None:
            return self._parse_transcript(Path(transcript_path), project_filter, from_scan=False)

        if not self.base_dir.is_dir():
            return None

        candidates: list[tuple[float, Path]] = []
        for path in self.base_dir.rglob("*.jsonl"):
            try:
                if path.is_file():
                    candidates.append((path.stat().st_mtime, path))
            except OSError:
                continue
        candidates.sort(key=lambda item: item[0], reverse=True)

        for _, path in candidates:
            extracted = self._parse_transcript(path, project_filter, from_scan=True)
            if extracted is not None:
                return extracted
        return None
