"""Hybrid fallback session rescue pipeline (secret redaction + Ollama / raw tail)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from brain_wiki.indexer import Tier1Indexer
from brain_wiki.llm_client import LLMClient
from brain_wiki.models import NoteFrontmatter
from brain_wiki.redaction import redact_secrets
from brain_wiki.rescue.antigravity import AntigravityAdapter
from brain_wiki.rescue.base import RawSessionExtract, RescueAdapter, trim_turns
from brain_wiki.rescue.claude import ClaudeCodeAdapter
from brain_wiki.rescue.kilocode import KiloCodeAdapter
from brain_wiki.vault import VaultStore, _format_bullets, _format_ts, _project_parts, _render_note, _slugify

_AGENT_ALIASES: dict[str, str] = {
    "auto": "auto",
    "claude": "claude-code",
    "claude-code": "claude-code",
    "antigravity": "antigravity",
    "kilocode": "kilocode",
    "kilo": "kilocode",
    "kilo-code": "kilocode",
}

_SYNTHESIS_SYSTEM_PROMPT = (
    "You summarize an interrupted AI coding session into a concise handoff JSON object. "
    "Return ONLY valid JSON with keys: "
    '"title" (string), "goal" (string), "current_state" (string), '
    '"decisions" (list of strings), "next_step" (string), "blockers" (list of strings).'
)

_RAW_FALLBACK_MAX_TURNS = 12
_PREVIEW_MAX_CHARS = 240
_MAX_SLUG_CHARS = 64


def _fence_block(text: str) -> str:
    """Wrap raw text in a backtick fence strictly longer than any contained backtick run."""
    runs = re.findall(r"`+", text)
    fence_len = max((len(run) for run in runs), default=2) + 1
    fence = "`" * max(fence_len, 3)
    return f"{fence}text\n{text}\n{fence}"


def default_adapters() -> list[RescueAdapter]:
    """Return the default read-only session rescue adapters."""
    return [ClaudeCodeAdapter(), AntigravityAdapter(), KiloCodeAdapter()]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _normalize_agent(agent: str) -> str:
    key = agent.strip().lower()
    if key not in _AGENT_ALIASES:
        raise ValueError(f"Unknown rescue agent: {agent!r}")
    return _AGENT_ALIASES[key]


def _redact_list(items: list[str]) -> tuple[list[str], int]:
    cleaned: list[str] = []
    total = 0
    for item in items:
        redacted, count = redact_secrets(item)
        total += count
        cleaned.append(redacted)
    return cleaned, total


def _parse_synthesis_payload(raw_response: str | None) -> dict[str, object] | None:
    if not raw_response or not raw_response.strip():
        return None
    try:
        parsed = json.loads(raw_response)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None

    has_meaningful_field = any(
        isinstance(parsed.get(key), str) and str(parsed.get(key)).strip()
        for key in ("title", "goal", "current_state", "next_step")
    )
    if not has_meaningful_field:
        return None
    return parsed


def _clean_str_field(payload: dict[str, object], key: str, fallback: str) -> tuple[str, int]:
    value = payload.get(key)
    raw = value.strip() if isinstance(value, str) and value.strip() else fallback
    return redact_secrets(raw)


def _clean_list_field(payload: dict[str, object], key: str) -> tuple[list[str], int]:
    value = payload.get(key)
    if not isinstance(value, list):
        return [], 0
    strings = [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return _redact_list(strings)


def _dedup_rescued_id(active_dir: Path, base_id: str) -> str:
    candidate = base_id
    counter = 2
    while (active_dir / f"{candidate}.md").exists():
        candidate = f"{base_id}-{counter}"
        counter += 1
    return candidate


def _build_preview(current_state: str, next_step: str) -> str:
    collapsed = " ".join(f"{current_state} Next: {next_step}".split())
    if len(collapsed) <= _PREVIEW_MAX_CHARS:
        return collapsed
    return collapsed[: _PREVIEW_MAX_CHARS - 3].rstrip() + "..."


class RescuePipeline:
    """Redact, synthesize (or raw-fallback), and persist rescued session handoff notes."""

    def __init__(
        self,
        vault: VaultStore,
        indexer: Tier1Indexer,
        ollama: LLMClient,
        adapters: list[RescueAdapter] | None = None,
    ) -> None:
        self.vault = vault
        self.indexer = indexer
        self.ollama = ollama
        self.adapters = list(adapters) if adapters is not None else default_adapters()

    def _select_extract(
        self,
        normalized_agent: str,
        project: str | None,
        transcript_path: Path | None,
    ) -> RawSessionExtract | None:
        candidates = (
            self.adapters
            if normalized_agent == "auto"
            else [adapter for adapter in self.adapters if adapter.agent_name == normalized_agent]
        )

        best: RawSessionExtract | None = None
        for adapter in candidates:
            extracted = adapter.find_latest(project_filter=project, transcript_path=transcript_path)
            if extracted is None:
                continue
            if best is None or extracted.updated_at > best.updated_at:
                best = extracted
        return best

    def _build_prompt(
        self,
        extract: RawSessionExtract,
        safe_session_id: str,
        safe_project_hint: str | None,
        redacted_turns: list[str],
    ) -> str:
        header = [f"Agent: {extract.agent}", f"Session ID: {safe_session_id}"]
        if safe_project_hint:
            header.append(f"Project hint: {safe_project_hint}")
        header.append("")
        header.append("Recent redacted conversation turns:")
        return "\n".join(header + redacted_turns)

    def rescue(
        self,
        agent: str = "auto",
        project: str | None = None,
        transcript_path: Path | None = None,
        dry_run: bool = False,
    ) -> dict[str, object]:
        """Rescue the latest matching session into an active ``handoff-ready`` task note."""
        normalized_agent = _normalize_agent(agent)
        explicit_path = Path(transcript_path) if transcript_path is not None else None
        extract = self._select_extract(normalized_agent, project, explicit_path)
        if extract is None:
            return {
                "status": "not_found",
                "note_id": None,
                "note_path": None,
                "agent": None,
                "mode": None,
                "redactions_count": 0,
                "summary_preview": "",
                "dry_run": dry_run,
            }

        full_redacted_turns, redactions_count = _redact_list(extract.turns)
        redacted_turns = trim_turns(full_redacted_turns)
        safe_session_id, sid_redactions = redact_secrets(extract.session_id)
        redactions_count += sid_redactions

        safe_project_hint: str | None = None
        if extract.project_hint:
            safe_project_hint, hint_redactions = redact_secrets(extract.project_hint)
            redactions_count += hint_redactions

        prompt = self._build_prompt(extract, safe_session_id, safe_project_hint, redacted_turns)
        raw_response = self.ollama.generate(
            prompt=prompt,
            system=_SYNTHESIS_SYSTEM_PROMPT,
            json_mode=True,
        )
        parsed = _parse_synthesis_payload(raw_response)

        provider = str(getattr(self.ollama, "provider", "ollama"))
        if parsed is not None:
            mode = provider
            default_title = f"Rescued {extract.agent} session"
            title, c1 = _clean_str_field(parsed, "title", default_title)
            goal, c2 = _clean_str_field(parsed, "goal", f"Resume interrupted {extract.agent} session.")
            current_state, c3 = _clean_str_field(parsed, "current_state", "Rescued from session log.")
            decisions, c4 = _clean_list_field(parsed, "decisions")
            next_step, c5 = _clean_str_field(
                parsed,
                "next_step",
                "Review rescued session context and continue.",
            )
            blockers, c6 = _clean_list_field(parsed, "blockers")
            redactions_count += c1 + c2 + c3 + c4 + c5 + c6
        else:
            mode = "raw-fallback"
            title = (
                f"Rescued {extract.agent} session ({safe_project_hint})"
                if safe_project_hint
                else f"Rescued {extract.agent} session"
            )
            goal = f"Resume interrupted {extract.agent} session `{safe_session_id}`."
            tail_turns = redacted_turns[-_RAW_FALLBACK_MAX_TURNS:]
            raw_excerpt = "\n\n".join(tail_turns).rstrip("\n")
            label = "Ollama" if provider == "ollama" else f"LLM ({provider})"
            current_state = (
                f"{label} synthesis unavailable; saved redacted raw tail excerpt:\n\n"
                + _fence_block(raw_excerpt)
            )
            decisions = []
            next_step = "Review the redacted session tail above and continue the interrupted task."
            blockers = []

        now = _utc_now()
        slug = _slugify(title)[:_MAX_SLUG_CHARS].rstrip("-") or "note"
        base_id = f"rescued-{now.strftime('%Y%m%d-%H%M%S')}-{slug}"
        active_dir = self.vault.vault_path / "active"
        note_id = _dedup_rescued_id(active_dir, base_id)
        target_path = active_dir / f"{note_id}.md"
        project_link, _, _ = _project_parts(project)

        fm = NoteFrontmatter(
            id=note_id,
            title=title,
            type="active-task",
            status="handoff-ready",
            project=project_link,
            agents=[extract.agent],
            tags=["rescued", extract.agent],
            created=now,
            updated=now,
            rescued_from=extract.agent,
        )
        body = "\n\n".join(
            [
                f"# {title}",
                f"## Goal\n\n{goal}",
                f"## Current State\n\n{current_state}",
                f"## Decisions Made\n\n{_format_bullets(decisions, empty_placeholder='- _None recorded yet._')}",
                f"## Next Concrete Step\n\n{next_step}",
                f"## Blockers / Open Questions\n\n{_format_bullets(blockers)}",
                (
                    f"## Activity Log\n\n"
                    f"- {_format_ts(now)} [{extract.agent}]: Rescued session `{safe_session_id}` "
                    f"(mode: {mode}, redactions: {redactions_count})."
                ),
            ]
        )

        if not dry_run:
            if project and project.strip():
                self.vault._ensure_project_hub(project=project, agent=extract.agent, now=now)
            self.vault._atomic_write_text(target_path, _render_note(fm, body))
            self.indexer.rebuild_markdown_indexes()
            self.indexer.sync_cache()

        return {
            "status": "ok",
            "note_id": note_id,
            "note_path": str(target_path),
            "agent": extract.agent,
            "mode": mode,
            "redactions_count": redactions_count,
            "summary_preview": _build_preview(current_state, next_step),
            "dry_run": dry_run,
        }
