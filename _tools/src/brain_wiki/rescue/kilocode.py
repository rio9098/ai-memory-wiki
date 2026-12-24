"""Read-only SQLite session log adapter for Kilo Code (``kilo.db``)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from brain_wiki.rescue.base import RawSessionExtract, matches_project_filter

_EPOCH_MS_THRESHOLD = 1_000_000_000_000


def _default_kilo_db_path() -> Path:
    xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data_home:
        return Path(xdg_data_home) / "kilo" / "kilo.db"
    return Path.home() / ".local" / "share" / "kilo" / "kilo.db"


def _epoch_to_utc(raw_value: object) -> datetime:
    if isinstance(raw_value, (int, float)):
        seconds = raw_value / 1000.0 if raw_value > _EPOCH_MS_THRESHOLD else float(raw_value)
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(microsecond=0)
        except (OSError, OverflowError, ValueError):
            pass
    return datetime.now(timezone.utc).replace(microsecond=0)


def _load_json_dict(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _derive_project_hint(
    directory: str | None,
    worktree: str | None,
    project_name: str | None,
    title: str | None,
) -> str | None:
    for path_candidate in (directory, worktree):
        if path_candidate and path_candidate.strip():
            name = Path(path_candidate.strip()).name
            if name:
                return name
    for text_candidate in (project_name, title):
        if text_candidate and text_candidate.strip():
            return text_candidate.strip()
    return None


class KiloCodeAdapter:
    """Extract conversation turns from Kilo Code's WAL SQLite DB strictly read-only."""

    agent_name = "kilocode"

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else _default_kilo_db_path()

    def _extract_session_turns(self, conn: sqlite3.Connection, session_id: str) -> list[str]:
        rows = conn.execute(
            """
            SELECT m.id, m.data, p.data
            FROM message m
            JOIN part p ON p.message_id = m.id
            WHERE m.session_id = ?
            ORDER BY m.time_created ASC, m.id ASC, p.time_created ASC, p.id ASC
            """,
            (session_id,),
        ).fetchall()

        turns: list[str] = []
        current_msg_id: str | None = None
        current_role: str | None = None
        current_parts: list[str] = []

        def _flush() -> None:
            if current_role and current_parts:
                turns.append(f"{current_role.upper()}: " + "\n".join(current_parts))

        for msg_id, msg_data_raw, part_data_raw in rows:
            part_data = _load_json_dict(part_data_raw)
            if part_data is None or part_data.get("type") != "text":
                continue
            text = part_data.get("text")
            if not isinstance(text, str) or not text.strip():
                continue

            msg_data = _load_json_dict(msg_data_raw)
            if msg_data is None:
                continue
            role = msg_data.get("role")
            if not isinstance(role, str) or role not in ("user", "assistant"):
                continue

            if msg_id != current_msg_id:
                _flush()
                current_msg_id = str(msg_id)
                current_role = role
                current_parts = [text.strip()]
            else:
                current_parts.append(text.strip())

        _flush()
        return turns

    def find_latest(
        self,
        project_filter: str | None = None,
        transcript_path: Path | None = None,
    ) -> RawSessionExtract | None:
        """Open ``kilo.db`` with ``mode=ro`` and extract the latest matching session."""
        target = Path(transcript_path) if transcript_path is not None else self.db_path
        if not target.is_file():
            return None

        resolved = target.resolve()
        uri = f"file:{resolved.as_posix()}?mode=ro"
        try:
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
                sessions = conn.execute(
                    """
                    SELECT s.id, s.slug, s.directory, s.title, s.time_updated, p.worktree, p.name
                    FROM session s
                    LEFT JOIN project p ON p.id = s.project_id
                    ORDER BY s.time_updated DESC
                    """
                ).fetchall()

                for session_id, slug, directory, title, time_updated, worktree, project_name in sessions:
                    if not matches_project_filter(
                        project_filter,
                        directory,
                        worktree,
                        project_name,
                        slug,
                        title,
                    ):
                        continue

                    turns = self._extract_session_turns(conn, str(session_id))
                    if not turns:
                        continue

                    return RawSessionExtract(
                        agent=self.agent_name,
                        session_id=str(session_id),
                        updated_at=_epoch_to_utc(time_updated),
                        project_hint=_derive_project_hint(directory, worktree, project_name, title),
                        turns=turns,
                        source_path=resolved,
                    )
        except (sqlite3.Error, OSError):
            return None

        return None
