"""Tier 1 deterministic Markdown index generator and SQLite FTS5/wikilink search."""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from brain_wiki.locking import vault_lock
from brain_wiki.models import NoteRecord, NoteType, SearchHit
from brain_wiki.redaction import redact_secrets
from brain_wiki.vault import VaultStore, _project_slug, _replace_with_retry, _unique_temp_path

_RECENT_TASKS_LIMIT = 30
_MAX_QUERY_TOKENS = 64
_SUPERSEDED_PENALTY = 0.25
_SNIPPET_MAX_CHARS = 200

_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_WHITESPACE_RE = re.compile(r"\s+")

_SCHEMA_SQL = (
    "CREATE VIRTUAL TABLE notes_fts USING fts5("
    "note_id, rel_path, note_type UNINDEXED, status UNINDEXED, project, tags, title, body"
    ")",
    "CREATE TABLE links ("
    "source_id TEXT NOT NULL, "
    "target_slug TEXT NOT NULL, "
    "PRIMARY KEY (source_id, target_slug)"
    ")",
    "CREATE INDEX idx_links_target ON links(target_slug)",
)


def _format_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _remove_sqlite_sidecars(db_path: Path) -> None:
    for ext in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_path}{ext}")
        sidecar.unlink(missing_ok=True)


def _atomic_write_text(target: Path, content: str) -> None:
    redacted, _ = redact_secrets(content)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _unique_temp_path(target)
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(redacted)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _strip_code_spans(text: str) -> str:
    without_fences = _FENCED_CODE_RE.sub("", text)
    return _INLINE_CODE_RE.sub("", without_fences)


def _normalize_link_slug(raw_target: str) -> str:
    cleaned = raw_target.strip().replace("\\", "/").strip("/")
    if not cleaned:
        return ""
    if cleaned.lower().endswith(".md"):
        cleaned = cleaned[:-3]
    slug = cleaned.rsplit("/", 1)[-1].strip().lower()
    if not slug or slug == "...":
        return ""
    return slug


def _extract_links(note: NoteRecord) -> list[str]:
    self_keys = {note.frontmatter.id.lower(), note.path.stem.lower()}
    sources = [_strip_code_spans(note.body)]
    if note.frontmatter.project:
        sources.append(note.frontmatter.project)

    targets: set[str] = set()
    for text in sources:
        for match in _WIKILINK_RE.finditer(text):
            slug = _normalize_link_slug(match.group(1))
            if slug and slug not in self_keys:
                targets.add(slug)
    return sorted(targets)


def _sanitize_fts_query(query: str) -> tuple[str, list[str]]:
    seen: set[str] = set()
    tokens: list[str] = []
    for raw_tok in _TOKEN_RE.findall(query):
        low = raw_tok.lower()
        if low in seen:
            continue
        seen.add(low)
        tokens.append(raw_tok)
        if len(tokens) >= _MAX_QUERY_TOKENS:
            break
    if not tokens:
        return "", []
    fts_query = " OR ".join(f'"{tok}"' for tok in tokens)
    return fts_query, [tok.lower() for tok in tokens]


def _token_overlap_ratio(text: str, query_tokens: list[str]) -> float:
    if not text or not query_tokens:
        return 0.0
    present = {tok.lower() for tok in _TOKEN_RE.findall(text)}
    matched = sum(1 for tok in query_tokens if tok in present)
    return matched / len(query_tokens)


def _clean_snippet(text: str, max_chars: int = _SNIPPET_MAX_CHARS) -> str:
    collapsed = _WHITESPACE_RE.sub(" ", text).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    cutoff = collapsed[: max_chars - 3].rstrip()
    return f"{cutoff}..."


class Tier1Indexer:
    """Deterministic Markdown index generator and ephemeral FTS5/wikilink search engine."""

    def __init__(self, vault: VaultStore) -> None:
        self.vault = vault
        self.cache_path: Path = vault.vault_path / "_index" / ".cache" / "tier1.db"

    def rebuild_markdown_indexes(self) -> None:
        """Atomically regenerate ``_index/ACTIVE.md``, ``RECENT_TASKS.md``, and ``PROJECTS.md``."""
        with vault_lock(self.vault.vault_path):
            index_dir = self.vault.vault_path / "_index"
            active_notes = self.vault.list_active()
            all_notes = self.vault.iter_notes(include_raw=False)

            _atomic_write_text(index_dir / "ACTIVE.md", self._render_active_index(active_notes))
            _atomic_write_text(index_dir / "RECENT_TASKS.md", self._render_recent_tasks_index(all_notes))
            _atomic_write_text(index_dir / "PROJECTS.md", self._render_projects_index(all_notes, active_notes))

    def _render_active_index(self, active_notes: list[NoteRecord]) -> str:
        lines = ["# Active Tasks", ""]
        if not active_notes:
            lines.append("_No active tasks yet._")
            return "\n".join(lines) + "\n"

        for note in active_notes:
            fm = note.frontmatter
            parts = [f"status: {fm.status}", f"updated: {_format_ts(fm.updated)}"]
            if fm.project:
                parts.append(f"project: {fm.project}")
            if fm.tags:
                parts.append(f"tags: {', '.join(fm.tags)}")
            lines.append(f"- [[{fm.id}]] — {fm.title} ({' | '.join(parts)})")
        return "\n".join(lines) + "\n"

    def _render_recent_tasks_index(self, all_notes: list[NoteRecord]) -> str:
        completed = [
            note
            for note in all_notes
            if note.frontmatter.type == "task" and note.frontmatter.status == "completed"
        ]
        completed.sort(key=lambda n: (n.frontmatter.updated, n.frontmatter.id), reverse=True)
        recent = completed[:_RECENT_TASKS_LIMIT]

        lines = ["# Recent Completed Tasks", ""]
        if not recent:
            lines.append("_No completed tasks yet._")
            return "\n".join(lines) + "\n"

        for note in recent:
            fm = note.frontmatter
            parts = [f"completed: {fm.updated.strftime('%Y-%m-%d')}"]
            if fm.project:
                parts.append(f"project: {fm.project}")
            lines.append(f"- [[{fm.id}]] — {fm.title} ({' | '.join(parts)})")
        return "\n".join(lines) + "\n"

    def _render_projects_index(
        self,
        all_notes: list[NoteRecord],
        active_notes: list[NoteRecord],
    ) -> str:
        projects = [note for note in all_notes if note.frontmatter.type == "project"]
        projects.sort(key=lambda n: (n.frontmatter.title.lower(), n.frontmatter.id))

        active_counts: dict[str, int] = {}
        for task in active_notes:
            slug = _project_slug(task.frontmatter.project)
            if slug:
                active_counts[slug] = active_counts.get(slug, 0) + 1

        lines = ["# Projects", ""]
        if not projects:
            lines.append("_No projects yet._")
            return "\n".join(lines) + "\n"

        for note in projects:
            fm = note.frontmatter
            slug = fm.id.lower()
            parts = [
                f"status: {fm.status}",
                f"active: {active_counts.get(slug, 0)}",
                f"updated: {fm.updated.strftime('%Y-%m-%d')}",
            ]
            if fm.repo_path:
                parts.append(f"repo: `{fm.repo_path}`")
            lines.append(f"- [[{fm.id}]] — {fm.title} ({' | '.join(parts)})")
        return "\n".join(lines) + "\n"

    def sync_cache(self) -> int:
        """Rebuild ``_index/.cache/tier1.db`` atomically from Markdown source-of-truth notes."""
        with vault_lock(self.vault.vault_path):
            notes = self.vault.iter_notes(include_raw=True)
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_db = _unique_temp_path(self.cache_path)

            try:
                with contextlib.closing(sqlite3.connect(str(tmp_db))) as conn:
                    for stmt in _SCHEMA_SQL:
                        conn.execute(stmt)

                    fts_rows = [
                        (
                            note.frontmatter.id,
                            note.rel_path,
                            note.frontmatter.type,
                            note.frontmatter.status,
                            note.frontmatter.project or "",
                            " ".join(note.frontmatter.tags),
                            note.frontmatter.title,
                            note.body,
                        )
                        for note in notes
                    ]
                    conn.executemany(
                        "INSERT INTO notes_fts "
                        "(note_id, rel_path, note_type, status, project, tags, title, body) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        fts_rows,
                    )

                    link_rows: list[tuple[str, str]] = []
                    for note in notes:
                        for target_slug in _extract_links(note):
                            link_rows.append((note.frontmatter.id, target_slug))
                    if link_rows:
                        conn.executemany(
                            "INSERT OR IGNORE INTO links (source_id, target_slug) VALUES (?, ?)",
                            link_rows,
                        )
                    conn.commit()

                _replace_with_retry(tmp_db, self.cache_path)
                _remove_sqlite_sidecars(self.cache_path)
            except Exception:
                tmp_db.unlink(missing_ok=True)
                _remove_sqlite_sidecars(tmp_db)
                raise

            return len(notes)

    def search(self, query: str, scope: str | None = None, limit: int = 8) -> list[SearchHit]:
        """Run sanitized FTS5 BM25 search with boosts, superseded penalty, and 1-hop links."""
        if limit <= 0:
            return []
        fts_query, query_tokens = _sanitize_fts_query(query)
        if not fts_query:
            return []

        scope_clean = scope.strip() if scope and scope.strip() else None
        if not self.cache_path.is_file():
            self.sync_cache()

        try:
            return self._query_cache(fts_query, query_tokens, scope_clean, limit)
        except sqlite3.DatabaseError:
            self.sync_cache()
            return self._query_cache(fts_query, query_tokens, scope_clean, limit)

    def _query_cache(
        self,
        fts_query: str,
        query_tokens: list[str],
        scope: str | None,
        limit: int,
    ) -> list[SearchHit]:
        candidate_limit = max(limit * 5, 50)
        sql = (
            "SELECT note_id, rel_path, note_type, status, project, tags, title, body, "
            "bm25(notes_fts, 0.5, 0.25, 0.0, 0.0, 1.0, 1.5, 2.5, 1.0) AS raw_bm25, "
            "snippet(notes_fts, 7, '', '', '...', 24) AS match_snippet "
            "FROM notes_fts "
            "WHERE notes_fts MATCH ?"
        )
        params: list[object] = [fts_query]
        if scope is not None:
            sql += " AND note_type = ?"
            params.append(scope)
        sql += " ORDER BY raw_bm25 ASC LIMIT ?"
        params.append(candidate_limit)

        hits: list[SearchHit] = []
        with contextlib.closing(sqlite3.connect(str(self.cache_path))) as conn:
            rows = conn.execute(sql, params).fetchall()
            for (
                note_id,
                rel_path,
                note_type,
                status,
                project,
                tags,
                title,
                body,
                raw_bm25,
                match_snippet,
            ) in rows:
                bm25_score = max(-float(raw_bm25), 0.0)
                score = (
                    bm25_score
                    + 0.25 * _token_overlap_ratio(title, query_tokens)
                    + 0.20 * _token_overlap_ratio(tags, query_tokens)
                    + 0.15 * _token_overlap_ratio(project, query_tokens)
                    + 0.10 * _token_overlap_ratio(body, query_tokens)
                )
                score = max(score, 0.05)

                snippet = _clean_snippet(match_snippet) or _clean_snippet(body) or title
                if status == "superseded":
                    score *= _SUPERSEDED_PENALTY
                    if not snippet.lower().startswith("[superseded]"):
                        snippet = f"[superseded] {snippet}"

                links = self._fetch_neighbor_links(conn, note_id, rel_path)
                hits.append(
                    SearchHit(
                        note_id=note_id,
                        rel_path=rel_path,
                        title=title,
                        note_type=cast(NoteType, note_type),
                        status=status,
                        score=round(score, 6),
                        snippet=snippet,
                        source="tier1",
                        links=links,
                    )
                )

        hits.sort(key=lambda h: (-h.score, h.note_id))
        return hits[:limit]

    @staticmethod
    def _fetch_neighbor_links(
        conn: sqlite3.Connection,
        note_id: str,
        rel_path: str,
    ) -> list[str]:
        outgoing_rows = conn.execute(
            "SELECT target_slug FROM links WHERE source_id = ?",
            (note_id,),
        ).fetchall()

        incoming_keys = sorted({note_id.lower(), Path(rel_path).stem.lower()})
        placeholders = ", ".join("?" for _ in incoming_keys)
        incoming_rows = conn.execute(
            f"SELECT source_id FROM links WHERE target_slug IN ({placeholders})",
            incoming_keys,
        ).fetchall()

        self_id = note_id.lower()
        neighbors: set[str] = set()
        for (target_slug,) in outgoing_rows:
            if target_slug.lower() != self_id:
                neighbors.add(target_slug)
        for (source_id,) in incoming_rows:
            if source_id.lower() != self_id:
                neighbors.add(source_id)
        return sorted(neighbors)
