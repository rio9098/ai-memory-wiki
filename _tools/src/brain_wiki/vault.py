"""Atomic, secret-redacting Obsidian Markdown vault store."""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, get_args

import yaml

from brain_wiki.locking import vault_lock
from brain_wiki.models import NoteFrontmatter, NoteRecord, NoteType, TaskStatus
from brain_wiki.redaction import redact_secrets

_VALID_NOTE_TYPES: set[str] = set(get_args(NoteType))
_VALID_STATUSES: set[str] = set(get_args(TaskStatus))
_FOLDER_TO_TYPE: dict[str, NoteType] = {
    "active": "active-task",
    "tasks": "task",
    "projects": "project",
    "knowledge": "knowledge",
    "raw": "raw",
}
_CONTENT_DIRS: tuple[str, ...] = ("active", "tasks", "projects", "knowledge")
_PLACEHOLDER_LINES: set[str] = {
    "_none._",
    "_none yet._",
    "_none recorded._",
    "_none recorded yet._",
    "_initial task state._",
    "_define the immediate next action._",
}
_STATUS_PRIORITY: dict[str, int] = {
    "handoff-ready": 0,
    "blocked": 1,
    "in-progress": 2,
    "completed": 3,
    "superseded": 4,
    "abandoned": 5,
}
_STANDARD_FM_ORDER: tuple[str, ...] = (
    "id",
    "title",
    "type",
    "status",
    "project",
    "repo_path",
    "supersedes",
    "superseded_by",
    "rescued_from",
    "session_id",
    "agents",
    "tags",
    "created",
    "updated",
)
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_H2_RE = re.compile(r"^##\s+(.+?)\s*$")
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_BARE_REDACTED_YAML_RE = re.compile(
    r"(?m)^([ \t]*(?:-[ \t]+|[^:\n#]+:[ \t]+))\[REDACTED\]([ \t]*)$"
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _format_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _slugify(text: str) -> str:
    cleaned = _SLUG_RE.sub("-", text.lower()).strip("-")
    return cleaned or "note"


def _project_parts(project: str | None) -> tuple[str | None, str | None, str | None]:
    """Return ``(wikilink, slug, display_title)`` for a project name or wikilink."""
    if not project:
        return None, None, None
    raw = project.strip()
    if not raw:
        return None, None, None
    if raw.startswith("[[") and raw.endswith("]]"):
        raw = raw[2:-2].strip()
    if "|" in raw:
        target, alias = raw.split("|", 1)
        raw_target = target.strip()
        display = alias.strip() or raw_target
    else:
        raw_target = raw
        display = raw
    if raw_target.lower().startswith("projects/"):
        raw_target = raw_target[len("projects/") :]
    if display.lower().startswith("projects/"):
        display = display[len("projects/") :]
    slug = _slugify(raw_target)
    if display == slug:
        display = slug.replace("-", " ").title()
    return f"[[projects/{slug}]]", slug, display


def _project_slug(project: str | None) -> str | None:
    _, slug, _ = _project_parts(project)
    return slug


def _normalize_repo_path(repo_path: str | None) -> str | None:
    if not repo_path:
        return None
    normalized = repo_path.strip().replace("\\", "/").rstrip("/").lower()
    return normalized or None


def _coerce_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if isinstance(value, list):
        return [str(item) for item in value if item is not None]
    return [str(value)]


def _parse_datetime(value: Any, fallback: datetime) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if raw:
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
    return fallback


def _dedupe_append(items: list[str], additions: list[str]) -> list[str]:
    result = list(items)
    for item in additions:
        if item and item not in result:
            result.append(item)
    return result


def _is_temp_file(path: Path) -> bool:
    return ".tmp." in path.name


def _unique_temp_path(target: Path) -> Path:
    suffix = f".tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}"
    return target.with_name(f"{target.name}{suffix}")


def _replace_with_retry(
    src: Path,
    dst: Path,
    *,
    attempts: int = 5,
    base_delay: float = 0.02,
    max_delay: float = 0.2,
) -> None:
    delay = base_delay
    for attempt in range(1, attempts + 1):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts:
                raise
            time.sleep(min(delay, max_delay))
            delay = min(delay * 2, max_delay)


def _redact_yaml_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)[0]
    if isinstance(value, list):
        return [_redact_yaml_value(item) for item in value]
    if isinstance(value, dict):
        return {
            (redact_secrets(k)[0] if isinstance(k, str) else k): _redact_yaml_value(v)
            for k, v in value.items()
        }
    return value


def _quote_bare_redacted_yaml(text: str) -> str:
    """Quote bare ``[REDACTED]`` scalars inside leading YAML frontmatter."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        return text
    end_idx = normalized.find("\n---\n", 4)
    if end_idx == -1:
        if normalized.endswith("\n---"):
            end_idx = len(normalized) - 4
        else:
            return text
    fm_part = normalized[4:end_idx]
    quoted_fm = _BARE_REDACTED_YAML_RE.sub(r"\1'[REDACTED]'\2", fm_part)
    if quoted_fm == fm_part:
        return text
    return normalized[:4] + quoted_fm + normalized[end_idx:]


def _format_bullets(items: list[str], empty_placeholder: str = "- _None._") -> str:
    cleaned = [item.strip() for item in items if item and item.strip()]
    if not cleaned:
        return empty_placeholder
    return "\n".join(f"- {item}" for item in cleaned)


def _merge_bullet_section(existing: str, additions: list[str]) -> str:
    existing_lines = [line.rstrip() for line in existing.splitlines() if line.strip()]
    kept: list[str] = []
    for line in existing_lines:
        normalized = line.strip().lstrip("-").strip().lower()
        if normalized in _PLACEHOLDER_LINES:
            continue
        kept.append(line)

    existing_values = {line.strip() for line in kept}
    for item in additions:
        text = item.strip()
        if not text:
            continue
        bullet = text if text.startswith("- ") else f"- {text}"
        if bullet not in existing_values:
            kept.append(bullet)
            existing_values.add(bullet)
    return "\n".join(kept) if kept else "- _None._"


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized == "---\n---":
        return {}, ""
    if normalized.startswith("---\n---\n"):
        body = normalized[len("---\n---\n") :]
        if body.startswith("\n"):
            body = body[1:]
        return {}, body
    if not normalized.startswith("---\n"):
        return {}, normalized

    end_idx = normalized.find("\n---\n", 4)
    body_start: int
    if end_idx != -1:
        fm_raw = normalized[4:end_idx]
        body_start = end_idx + 5
    elif normalized.endswith("\n---"):
        fm_raw = normalized[4:-4]
        body_start = len(normalized)
    else:
        return {}, normalized

    try:
        loaded = yaml.safe_load(fm_raw)
    except yaml.YAMLError:
        loaded = None
    data = loaded if isinstance(loaded, dict) else {}
    body = normalized[body_start:]
    if body.startswith("\n"):
        body = body[1:]
    return data, body


def _infer_note_type(rel_path: str) -> NoteType:
    top = rel_path.split("/", 1)[0].lower()
    return _FOLDER_TO_TYPE.get(top, "knowledge")


def _extract_h1(body: str) -> str | None:
    match = _H1_RE.search(body)
    return match.group(1).strip() if match else None


def _split_sections(body: str) -> tuple[str, list[tuple[str, str, str]]]:
    """Split markdown body into ``(preamble, [(heading, sep, content), ...])``.

    Ignores ``##`` lines inside fenced code blocks so code comments are never
    treated as Obsidian sections.
    """
    lines = body.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    preamble_lines: list[str] = []
    sections: list[tuple[str, str, str]] = []

    current_heading: str | None = None
    current_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    def _flush() -> None:
        if current_heading is None:
            return
        sep = "\n\n" if current_lines and current_lines[0] == "" else "\n"
        content_lines = current_lines[1:] if sep == "\n\n" else current_lines
        while content_lines and content_lines[-1] == "":
            content_lines.pop()
        sections.append((current_heading, sep, "\n".join(content_lines)))

    for line in lines:
        if fence_char is not None:
            close_re = re.compile(rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$")
            if close_re.match(line):
                fence_char = None
                fence_len = 0
        else:
            open_match = _FENCE_OPEN_RE.match(line)
            if open_match:
                marker, rest = open_match.group(1), open_match.group(2)
                if not (marker[0] == "`" and "`" in rest):
                    fence_char = marker[0]
                    fence_len = len(marker)
            else:
                h2_match = _H2_RE.match(line)
                if h2_match:
                    _flush()
                    current_heading = h2_match.group(1).strip()
                    current_lines = []
                    continue

        if current_heading is None:
            preamble_lines.append(line)
        else:
            current_lines.append(line)

    _flush()
    while preamble_lines and preamble_lines[-1] == "":
        preamble_lines.pop()
    return "\n".join(preamble_lines), sections


def _join_sections(preamble: str, sections: list[tuple[str, str, str]]) -> str:
    parts: list[str] = []
    if preamble.strip():
        parts.append(preamble.rstrip())
    for heading, sep, content in sections:
        if content:
            parts.append(f"## {heading}{sep}{content}")
        else:
            parts.append(f"## {heading}")
    return "\n\n".join(parts)


def _upsert_sections(
    body: str,
    title: str,
    *,
    replace: dict[str, str] | None = None,
    merge_bullets: dict[str, list[str]] | None = None,
) -> str:
    preamble, sections = _split_sections(body)
    if not preamble.strip() and title:
        preamble = f"# {title}"

    index_by_key = {heading.lower(): idx for idx, (heading, _, _) in enumerate(sections)}

    if replace:
        for heading, new_content in replace.items():
            key = heading.lower()
            clean = new_content.strip()
            if key in index_by_key:
                idx = index_by_key[key]
                orig_heading, _, _ = sections[idx]
                sections[idx] = (orig_heading, "\n\n", clean)
            else:
                index_by_key[key] = len(sections)
                sections.append((heading, "\n\n", clean))

    if merge_bullets:
        for heading, additions in merge_bullets.items():
            key = heading.lower()
            if key in index_by_key:
                idx = index_by_key[key]
                orig_heading, _, orig_content = sections[idx]
                merged = _merge_bullet_section(orig_content, additions)
                sections[idx] = (orig_heading, "\n\n", merged)
            else:
                merged = _merge_bullet_section("", additions)
                index_by_key[key] = len(sections)
                sections.append((heading, "\n\n", merged))

    return _join_sections(preamble, sections)


def _render_note(frontmatter: NoteFrontmatter, body: str) -> str:
    dumped = frontmatter.model_dump(mode="python")
    ordered: dict[str, Any] = {}
    for key in _STANDARD_FM_ORDER:
        if key not in dumped:
            continue
        value = dumped[key]
        if key in ("rescued_from", "session_id") and value is None:
            continue
        if isinstance(value, datetime):
            value = _format_ts(value)
        ordered[key] = _redact_yaml_value(value)
    for key, value in dumped.items():
        if key in ordered:
            continue
        if isinstance(value, datetime):
            value = _format_ts(value)
        ordered[key] = _redact_yaml_value(value)

    fm_yaml = yaml.safe_dump(ordered, sort_keys=False, allow_unicode=True).rstrip()
    clean_body = body.replace("\r\n", "\n").strip()
    if clean_body:
        return f"---\n{fm_yaml}\n---\n\n{clean_body}\n"
    return f"---\n{fm_yaml}\n---\n"


def _is_meaningful_section(text: str) -> bool:
    lines = [line.strip().lstrip("-").strip().lower() for line in text.splitlines() if line.strip()]
    return any(line not in _PLACEHOLDER_LINES for line in lines)


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    suffix = "\n...(truncated)"
    if max_chars <= len(suffix):
        return text[:max_chars]
    budget = max_chars - len(suffix)
    cut = text[:budget]
    last_nl = cut.rfind("\n")
    if last_nl > budget // 2:
        cut = cut[:last_nl]
    return cut.rstrip() + suffix


def _format_wikilink(link: str) -> str:
    stripped = link.strip()
    if not stripped:
        return ""
    if stripped.startswith("[[") and stripped.endswith("]]"):
        return stripped
    return f"[[{stripped}]]"


class VaultStore:
    """Safe, atomic read/write layer over an Obsidian Markdown vault."""

    _WRITABLE_CONTENT_DIRS: tuple[str, ...] = ("active", "tasks", "projects", "knowledge")
    _READABLE_CONTENT_DIRS: tuple[str, ...] = ("active", "tasks", "projects", "knowledge", "raw")

    def __init__(self, vault_path: Path) -> None:
        self.vault_path = Path(vault_path).expanduser().resolve()
        self._raw_dir = (self.vault_path / "raw").resolve()
        self._index_dir = (self.vault_path / "_index").resolve()
        self._writable_dirs: tuple[Path, ...] = tuple(
            (self.vault_path / name).resolve() for name in self._WRITABLE_CONTENT_DIRS
        )
        self._readable_dirs: tuple[Path, ...] = tuple(
            (self.vault_path / name).resolve() for name in self._READABLE_CONTENT_DIRS
        )

    def _assert_inside_vault(self, target: Path) -> Path:
        resolved = target.resolve()
        if not resolved.is_relative_to(self.vault_path):
            raise PermissionError(f"Path escapes vault root: {target}")
        return resolved

    def _has_dot_segment(self, resolved: Path) -> bool:
        rel_parts = resolved.relative_to(self.vault_path).parts
        return any(part.startswith(".") for part in rel_parts)

    def _assert_readable_note(self, target: Path) -> Path:
        resolved = self._assert_inside_vault(target)
        if self._has_dot_segment(resolved):
            raise PermissionError(f"Refusing to read dotfile or hidden path: {target}")
        if resolved.suffix.lower() != ".md":
            raise PermissionError(f"Refusing to read non-Markdown file: {target}")
        if not any(resolved.is_relative_to(allowed) for allowed in self._readable_dirs):
            raise PermissionError(
                f"Refusing to read outside vault content directories (active/tasks/projects/knowledge/raw): {target}"
            )
        return resolved

    def _assert_writable(self, target: Path, *, allow_index: bool = False) -> Path:
        resolved = self._assert_inside_vault(target)
        if resolved == self._raw_dir or resolved.is_relative_to(self._raw_dir):
            raise PermissionError(f"Refusing to write inside immutable raw/ directory: {target}")
        if self._has_dot_segment(resolved):
            raise PermissionError(f"Refusing to write dotfile or hidden path: {target}")
        if resolved.suffix.lower() != ".md":
            raise PermissionError(f"Refusing to write non-Markdown file: {target}")
        allowed_dirs = self._writable_dirs + ((self._index_dir,) if allow_index else ())
        if not any(resolved.is_relative_to(allowed) for allowed in allowed_dirs):
            raise PermissionError(
                f"Refusing to write outside writable vault directories (active/tasks/projects/knowledge): {target}"
            )
        return resolved

    def _assert_active_task(self, record: NoteRecord) -> Path:
        resolved = self._assert_writable(record.path)
        active_dir = (self.vault_path / "active").resolve()
        if not resolved.is_relative_to(active_dir) or record.frontmatter.type != "active-task":
            raise ValueError(
                f"Note {record.rel_path!r} (type={record.frontmatter.type!r}) is not an active task in active/."
            )
        return resolved

    def _atomic_write_text(self, target: Path, content: str, *, allow_index: bool = False) -> str:
        resolved = self._assert_writable(target, allow_index=allow_index)
        redacted, _ = redact_secrets(content)
        redacted = _quote_bare_redacted_yaml(redacted)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = _unique_temp_path(resolved)
        try:
            with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(redacted)
                handle.flush()
                os.fsync(handle.fileno())
            _replace_with_retry(tmp_path, resolved)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return redacted

    def _load_note(self, path: Path) -> NoteRecord:
        resolved = self._assert_inside_vault(path)
        rel_path = resolved.relative_to(self.vault_path).as_posix()
        text = resolved.read_text(encoding="utf-8-sig")
        raw_fm, body = _parse_frontmatter(text)

        stat_mtime = datetime.fromtimestamp(resolved.stat().st_mtime, tz=timezone.utc).replace(microsecond=0)
        inferred_type = _infer_note_type(rel_path)

        fm_data: dict[str, Any] = dict(raw_fm)
        raw_id = fm_data.get("id")
        fm_data["id"] = str(raw_id).strip() if raw_id not in (None, "") else resolved.stem

        raw_title = fm_data.get("title")
        if raw_title in (None, ""):
            fm_data["title"] = _extract_h1(body) or resolved.stem.replace("-", " ").title()
        else:
            fm_data["title"] = str(raw_title)

        raw_type = fm_data.get("type")
        fm_data["type"] = raw_type if raw_type in _VALID_NOTE_TYPES else inferred_type

        raw_status = fm_data.get("status")
        if raw_status in _VALID_STATUSES:
            fm_data["status"] = raw_status
        else:
            fm_data["status"] = "completed" if fm_data["type"] == "task" else "in-progress"

        fm_data["agents"] = _coerce_str_list(fm_data.get("agents"))
        fm_data["tags"] = _coerce_str_list(fm_data.get("tags"))
        fm_data["created"] = _parse_datetime(fm_data.get("created"), stat_mtime)
        fm_data["updated"] = _parse_datetime(fm_data.get("updated"), stat_mtime)

        for opt_key in ("project", "repo_path", "supersedes", "superseded_by", "rescued_from", "session_id"):
            if opt_key in fm_data and fm_data[opt_key] is not None:
                fm_data[opt_key] = str(fm_data[opt_key])

        frontmatter = NoteFrontmatter.model_validate(fm_data)
        return NoteRecord(path=resolved, rel_path=rel_path, frontmatter=frontmatter, body=body)

    def _dedup_task_id(self, base_id: str) -> str:
        existing_ids: set[str] = set()
        for folder in ("active", "tasks"):
            root = self.vault_path / folder
            if not root.is_dir():
                continue
            for md_path in root.rglob("*.md"):
                if not _is_temp_file(md_path):
                    existing_ids.add(md_path.stem)

        candidate = base_id
        counter = 2
        while candidate in existing_ids:
            candidate = f"{base_id}-{counter}"
            counter += 1
        return candidate

    def _resolve_knowledge_target(self, category: str, slug: str) -> Path:
        knowledge_dir = (self.vault_path / "knowledge").resolve()
        raw_category = (category or "").strip()
        if raw_category and Path(raw_category).is_absolute():
            candidate = self._assert_writable(Path(raw_category) / f"{slug}.md")
            if not candidate.is_relative_to(knowledge_dir):
                raise PermissionError(f"Knowledge category must stay inside knowledge/: {category!r}")
            return candidate

        parts: list[str] = []
        for segment in raw_category.replace("\\", "/").split("/"):
            seg = segment.strip()
            if not seg or seg == ".":
                continue
            if seg == "..":
                parts.append("..")
            else:
                parts.append(_slugify(seg))

        target_dir = knowledge_dir.joinpath(*parts) if parts else knowledge_dir
        target = self._assert_writable(target_dir / f"{slug}.md")
        if not target.is_relative_to(knowledge_dir):
            raise PermissionError(f"Knowledge category must stay inside knowledge/: {category!r}")
        return target

    def _ensure_project_hub(
        self,
        project: str,
        agent: str,
        repo_path: str | None = None,
        now: datetime | None = None,
    ) -> Path:
        project_link, slug, display_title = _project_parts(project)
        assert slug is not None and display_title is not None
        hub_path = self.vault_path / "projects" / f"{slug}.md"
        if hub_path.exists():
            return hub_path

        ts = now or _utc_now()
        fm = NoteFrontmatter(
            id=slug,
            title=display_title,
            type="project",
            status="in-progress",
            project=project_link,
            repo_path=repo_path,
            agents=[agent],
            tags=["project"],
            created=ts,
            updated=ts,
        )
        repo_line = f"`{repo_path}`" if repo_path else "_Not specified._"
        body = "\n\n".join(
            [
                f"# {display_title}",
                "## Overview\n\n" + f"Project hub for {display_title}.",
                "## Repo & Environment\n\n" + f"- **Repo path:** {repo_line}",
                "## Key Decisions & Architecture\n\n- _Link relevant knowledge notes here._",
                "## Gotchas & Notes\n\n- _None recorded yet._",
                "## Recent Completed Tasks\n\n- _None yet._",
            ]
        )
        self._atomic_write_text(hub_path, _render_note(fm, body))
        return hub_path

    def _append_project_completed_task(
        self,
        project: str | None,
        rel_task_path: str,
        title: str,
        agent: str,
        now: datetime,
    ) -> None:
        _, slug, _ = _project_parts(project)
        if not slug:
            return
        hub_path = self.vault_path / "projects" / f"{slug}.md"
        if not hub_path.exists():
            self._ensure_project_hub(project=slug, agent=agent, now=now)

        hub = self._load_note(hub_path)
        link_target = rel_task_path.removesuffix(".md")
        entry = f"[[{link_target}|{title}]] ({now.strftime('%Y-%m-%d')})"
        updated_body = _upsert_sections(
            hub.body,
            hub.frontmatter.title,
            merge_bullets={"Recent Completed Tasks": [entry]},
        )
        updated_fm = hub.frontmatter.model_copy(
            update={
                "agents": _dedupe_append(hub.frontmatter.agents, [agent]),
                "updated": now,
            }
        )
        self._atomic_write_text(hub_path, _render_note(updated_fm, updated_body))

    def start_task(
        self,
        title: str,
        goal: str,
        agent: str,
        project: str | None = None,
        repo_path: str | None = None,
        tags: list[str] | None = None,
    ) -> NoteRecord:
        """Create a new active task note (and project hub if missing)."""
        with vault_lock(self.vault_path):
            now = _utc_now()
            clean_title, _ = redact_secrets(title.strip())
            clean_goal, _ = redact_secrets(goal.strip())
            clean_agent, _ = redact_secrets(agent.strip())
            clean_repo, _ = redact_secrets(repo_path.strip()) if repo_path else (None, 0)
            clean_tags = _dedupe_append([], [redact_secrets(t.strip())[0] for t in (tags or []) if t.strip()])

            base_id = f"{now.strftime('%Y-%m-%d')}-{_slugify(clean_title)}"
            task_id = self._dedup_task_id(base_id)

            project_link: str | None = None
            if project and project.strip():
                project_link, _, _ = _project_parts(project)
                self._ensure_project_hub(project=project, agent=clean_agent, repo_path=clean_repo, now=now)

            fm = NoteFrontmatter(
                id=task_id,
                title=clean_title,
                type="active-task",
                status="in-progress",
                project=project_link,
                repo_path=clean_repo,
                agents=[clean_agent],
                tags=clean_tags,
                created=now,
                updated=now,
            )
            body = "\n\n".join(
                [
                    f"# {clean_title}",
                    f"## Goal\n\n{clean_goal}",
                    "## Current State\n\n_Initial task state._",
                    "## Decisions Made\n\n- _None recorded yet._",
                    "## Next Concrete Step\n\n_Define the immediate next action._",
                    "## Blockers / Open Questions\n\n- _None._",
                    f"## Activity Log\n\n- {_format_ts(now)} [{clean_agent}]: Started task.",
                ]
            )
            target = self.vault_path / "active" / f"{task_id}.md"
            self._atomic_write_text(target, _render_note(fm, body))
            return self._load_note(target)

    def checkpoint_task(
        self,
        task_id: str,
        current_state: str,
        next_step: str,
        agent: str,
        decisions: list[str] | None = None,
        files_touched: list[str] | None = None,
        blockers: list[str] | None = None,
        status: TaskStatus | None = None,
    ) -> NoteRecord:
        """Update managed handoff sections while preserving custom Obsidian content."""
        with vault_lock(self.vault_path):
            record = self.get_note(task_id)
            self._assert_active_task(record)

            now = _utc_now()
            clean_state, _ = redact_secrets(current_state.strip())
            clean_next, _ = redact_secrets(next_step.strip())
            clean_agent, _ = redact_secrets(agent.strip())

            new_status: TaskStatus = status if status is not None else record.frontmatter.status
            updated_fm = record.frontmatter.model_copy(
                update={
                    "status": new_status,
                    "agents": _dedupe_append(record.frontmatter.agents, [clean_agent]),
                    "updated": now,
                }
            )

            replace_sections: dict[str, str] = {
                "Current State": clean_state,
                "Next Concrete Step": clean_next,
            }
            if blockers is not None:
                clean_blockers = [redact_secrets(item.strip())[0] for item in blockers if item.strip()]
                replace_sections["Blockers / Open Questions"] = _format_bullets(clean_blockers)

            first_state_line = clean_state.splitlines()[0] if clean_state else "Updated state."
            merge_sections: dict[str, list[str]] = {
                "Activity Log": [f"{_format_ts(now)} [{clean_agent}]: Checkpoint ({new_status}) — {first_state_line}"],
            }
            if decisions:
                merge_sections["Decisions Made"] = [redact_secrets(item.strip())[0] for item in decisions if item.strip()]
            if files_touched:
                merge_sections["Files Touched"] = [
                    redact_secrets(item.strip())[0] for item in files_touched if item.strip()
                ]

            updated_body = _upsert_sections(
                record.body,
                updated_fm.title,
                replace=replace_sections,
                merge_bullets=merge_sections,
            )
            self._atomic_write_text(record.path, _render_note(updated_fm, updated_body))
            return self._load_note(record.path)

    def complete_task(
        self,
        task_id: str,
        summary: str,
        agent: str,
        outcomes: list[str] | None = None,
        lessons_learned: list[str] | None = None,
    ) -> NoteRecord:
        """Archive a task atomically to ``tasks/YYYY/MM/<id>.md`` and link from its hub."""
        with vault_lock(self.vault_path):
            record = self.get_note(task_id)
            self._assert_active_task(record)

            now = _utc_now()
            clean_summary, _ = redact_secrets(summary.strip())
            clean_agent, _ = redact_secrets(agent.strip())

            archive_dir = self.vault_path / "tasks" / f"{now.year:04d}" / f"{now.month:02d}"
            dest_path = self._assert_writable(archive_dir / f"{record.frontmatter.id}.md")

            summary_block = clean_summary
            if outcomes:
                clean_outcomes = [redact_secrets(item.strip())[0] for item in outcomes if item.strip()]
                if clean_outcomes:
                    summary_block = f"{clean_summary}\n\n### Outcomes\n\n{_format_bullets(clean_outcomes)}"

            replace_sections: dict[str, str] = {"Summary & Outcomes": summary_block}
            merge_sections: dict[str, list[str]] = {
                "Activity Log": [f"{_format_ts(now)} [{clean_agent}]: Completed task."],
            }
            if lessons_learned:
                clean_lessons = [redact_secrets(item.strip())[0] for item in lessons_learned if item.strip()]
                if clean_lessons:
                    merge_sections["Lessons Learned"] = clean_lessons

            updated_fm = record.frontmatter.model_copy(
                update={
                    "type": "task",
                    "status": "completed",
                    "agents": _dedupe_append(record.frontmatter.agents, [clean_agent]),
                    "updated": now,
                }
            )
            updated_body = _upsert_sections(
                record.body,
                updated_fm.title,
                replace=replace_sections,
                merge_bullets=merge_sections,
            )

            self._atomic_write_text(dest_path, _render_note(updated_fm, updated_body))
            if dest_path != record.path and record.path.exists():
                record.path.unlink()

            rel_task_path = dest_path.relative_to(self.vault_path).as_posix()
            self._append_project_completed_task(
                project=updated_fm.project,
                rel_task_path=rel_task_path,
                title=updated_fm.title,
                agent=clean_agent,
                now=now,
            )
            return self._load_note(dest_path)

    def save_knowledge(
        self,
        title: str,
        category: str,
        content: str,
        agent: str,
        project: str | None = None,
        links: list[str] | None = None,
        tags: list[str] | None = None,
        supersedes: str | None = None,
    ) -> NoteRecord:
        """Save an evergreen knowledge note, optionally superseding an older note."""
        with vault_lock(self.vault_path):
            now = _utc_now()
            clean_title, _ = redact_secrets(title.strip())
            clean_content, _ = redact_secrets(content.strip())
            clean_agent, _ = redact_secrets(agent.strip())

            slug = _slugify(clean_title)
            target = self._resolve_knowledge_target(category, slug)

            existing_ids: set[str] = set()
            for existing in self.iter_notes(include_raw=False):
                existing_ids.add(existing.frontmatter.id.lower())
                existing_ids.add(existing.path.stem.lower())

            note_id = slug
            if note_id.lower() in existing_ids or target.exists():
                counter = 2
                while (
                    f"{slug}-{counter}".lower() in existing_ids
                    or target.with_name(f"{slug}-{counter}.md").exists()
                ):
                    counter += 1
                note_id = f"{slug}-{counter}"
                target = target.with_name(f"{note_id}.md")

            old_record: NoteRecord | None = None
            if supersedes:
                old_record = self.get_note(supersedes)
                self._assert_writable(old_record.path)

            project_link, _, _ = _project_parts(project)
            cat_tag = _slugify(category) if category and category.strip() else ""
            tag_items: list[str] = [cat_tag] if cat_tag and cat_tag != "note" else []
            tag_items.extend(redact_secrets(t.strip())[0] for t in (tags or []) if t.strip())
            merged_tags = _dedupe_append([], tag_items)

            related_links = [_format_wikilink(redact_secrets(item)[0]) for item in (links or []) if item.strip()]
            if old_record is not None:
                old_link = _format_wikilink(old_record.rel_path.removesuffix(".md"))
                if old_link not in related_links:
                    related_links.append(old_link)
            related_body = (
                _format_bullets(related_links)
                if related_links
                else "- _Add `[[wikilinks]]` to related projects, tasks, or `[[raw/...]]` sources._"
            )

            fm = NoteFrontmatter(
                id=note_id,
                title=clean_title,
                type="knowledge",
                status="in-progress",
                project=project_link,
                agents=[clean_agent],
                tags=merged_tags,
                created=now,
                updated=now,
                supersedes=old_record.frontmatter.id if old_record is not None else None,
            )
            body = "\n\n".join(
                [
                    f"# {clean_title}",
                    f"## Content\n\n{clean_content}",
                    f"## Related\n\n{related_body}",
                ]
            )
            self._atomic_write_text(target, _render_note(fm, body))

            if old_record is not None:
                old_fm = old_record.frontmatter.model_copy(
                    update={
                        "status": "superseded",
                        "superseded_by": note_id,
                        "updated": now,
                    }
                )
                self._atomic_write_text(old_record.path, _render_note(old_fm, old_record.body))

            return self._load_note(target)

    def get_note(self, path_or_id: str, section: str | None = None) -> NoteRecord:
        """Load a note by relative/absolute vault path, frontmatter id, or stem."""
        query = path_or_id.strip()
        if not query:
            raise FileNotFoundError("Empty note identifier")

        record: NoteRecord | None = None
        candidate_path = Path(query)
        has_path_sep = "/" in query or "\\" in query or candidate_path.is_absolute()

        if has_path_sep:
            raw_target = candidate_path if candidate_path.is_absolute() else (self.vault_path / query.replace("\\", "/"))
            if raw_target.suffix == "":
                resolved_md = self._assert_readable_note(raw_target.with_suffix(".md"))
                if resolved_md.is_file():
                    record = self._load_note(resolved_md)
            else:
                resolved = self._assert_readable_note(raw_target)
                if resolved.is_file():
                    record = self._load_note(resolved)
        else:
            all_notes = self.iter_notes(include_raw=True)
            stem_query = query[:-3] if query.lower().endswith(".md") and len(query) > 3 else query
            for note in all_notes:
                if note.frontmatter.id in (query, stem_query) or note.path.stem in (query, stem_query):
                    record = note
                    break
            if record is None:
                lowered = query.lower()
                lowered_stem = stem_query.lower()
                for note in all_notes:
                    if (
                        note.frontmatter.id.lower() in (lowered, lowered_stem)
                        or note.path.stem.lower() in (lowered, lowered_stem)
                    ):
                        record = note
                        break

        if record is None:
            raise FileNotFoundError(f"Note not found: {path_or_id}")

        if section is None:
            return record

        target_heading = section.strip().lstrip("#").strip().lower()
        _, sections = _split_sections(record.body)
        for heading, _, content in sections:
            if heading.lower() == target_heading:
                return record.model_copy(update={"body": content})
        raise KeyError(f"Section {section!r} not found in {record.rel_path}")

    def _is_scannable_note(self, path: Path, folder_root: Path) -> bool:
        if not path.is_file() or _is_temp_file(path):
            return False
        try:
            resolved = self._assert_inside_vault(path)
        except PermissionError:
            return False
        if not resolved.is_relative_to(folder_root):
            return False
        if self._has_dot_segment(resolved):
            return False
        return resolved.suffix.lower() == ".md"

    def list_active(self) -> list[NoteRecord]:
        """Return all active task notes sorted by most recently updated first."""
        active_dir = (self.vault_path / "active").resolve()
        if not active_dir.is_dir():
            return []
        notes = [
            self._load_note(path)
            for path in active_dir.rglob("*.md")
            if self._is_scannable_note(path, active_dir)
        ]
        notes.sort(key=lambda n: (n.frontmatter.updated, n.frontmatter.id), reverse=True)
        return notes

    def iter_notes(self, include_raw: bool = True) -> list[NoteRecord]:
        """Return all memory notes inside the vault content folders."""
        folders = (*_CONTENT_DIRS, "raw") if include_raw else _CONTENT_DIRS
        notes: list[NoteRecord] = []
        for folder in folders:
            folder_path = (self.vault_path / folder).resolve()
            if not folder_path.is_dir():
                continue
            for md_path in sorted(folder_path.rglob("*.md")):
                if self._is_scannable_note(md_path, folder_path):
                    notes.append(self._load_note(md_path))
        notes.sort(key=lambda n: n.rel_path)
        return notes

    def resume_context(
        self,
        project: str | None = None,
        task_id: str | None = None,
        repo_path: str | None = None,
        max_chars: int = 2400,
    ) -> str:
        """Build a compact handoff summary prioritizing Goal, State, Next Step, and Blockers."""
        if task_id:
            targets = [self.get_note(task_id)]
        else:
            candidates = self.list_active()
            if project:
                wanted_slug = _project_slug(project)
                candidates = [
                    n for n in candidates if wanted_slug and _project_slug(n.frontmatter.project) == wanted_slug
                ]
            if repo_path:
                wanted_repo = _normalize_repo_path(repo_path)
                candidates = [
                    n for n in candidates if wanted_repo and _normalize_repo_path(n.frontmatter.repo_path) == wanted_repo
                ]
            candidates.sort(
                key=lambda n: (
                    _STATUS_PRIORITY.get(n.frontmatter.status, 99),
                    -n.frontmatter.updated.timestamp(),
                )
            )
            targets = candidates

        if not targets:
            return "No matching active tasks found."

        blocks: list[str] = []
        for note in targets:
            fm = note.frontmatter
            _, sections = _split_sections(note.body)
            section_map = {heading.lower(): content for heading, _, content in sections}

            meta_parts = [f"`{fm.id}`", f"status: {fm.status}"]
            if fm.project:
                meta_parts.append(f"project: {fm.project}")
            meta_parts.append(f"updated: {_format_ts(fm.updated)}")

            lines = [f"### {fm.title} ({' | '.join(meta_parts)})"]
            for label, key, required in (
                ("Goal", "goal", True),
                ("Current State", "current state", True),
                ("Next Concrete Step", "next concrete step", True),
                ("Blockers", "blockers / open questions", False),
                ("Decisions", "decisions made", False),
            ):
                content = section_map.get(key, "").strip()
                if not content:
                    continue
                if not required and not _is_meaningful_section(content):
                    continue
                lines.append(f"**{label}:** {content}")
            blocks.append("\n".join(lines))

        return _truncate_text("\n\n".join(blocks), max_chars=max_chars)
