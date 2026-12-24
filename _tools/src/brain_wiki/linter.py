"""Deterministic and optional Ollama-assisted Obsidian vault linter."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field

from brain_wiki.llm_client import LLMClient
from brain_wiki.models import NoteRecord
from brain_wiki.redaction import redact_secrets
from brain_wiki.vault import VaultStore, _format_ts, _project_slug

Severity = Literal["error", "warning", "info"]

_LINT_REPORT_REL_PATH = "_index/LINT_REPORT.md"
_SUMMARY_MAX_CHARS = 400
_SEVERITY_ORDER: dict[Severity, int] = {"error": 0, "warning": 1, "info": 2}

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)([^`\n]+?)\1(?!`)")
_WIKILINK_RE = re.compile(r"\[\[([^\[\]|#\n]+?)(?:#[^\[\]|\n]*)?(?:\|[^\[\]\n]*)?\]\]")
_WHITESPACE_RE = re.compile(r"\s+")

_SEMANTIC_SYSTEM_PROMPT = (
    "You audit active knowledge notes within one software project for direct contradictions. "
    "Return ONLY a JSON array of objects with shape "
    '{"notes": ["id-a", "id-b"], "reason": "..."}. '
    "Use only exact note IDs provided in the prompt. "
    "Return [] if there are no direct contradictions."
)


class LintIssue(BaseModel):
    """Single deterministic or semantic finding emitted by ``VaultLinter``."""

    severity: Severity
    code: str
    path: str
    message: str


class LintReport(BaseModel):
    """Summary of a completed vault lint run."""

    issues: list[LintIssue] = Field(default_factory=list)
    checked_notes: int
    semantic_checked: bool


def _strip_code_spans(text: str) -> str:
    """Remove fenced code blocks and inline code spans while preserving prose."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    kept: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    for line in lines:
        if fence_char is not None:
            close_re = re.compile(rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$")
            if close_re.match(line):
                fence_char = None
                fence_len = 0
            continue

        open_match = _FENCE_OPEN_RE.match(line)
        if open_match:
            marker, rest = open_match.group(1), open_match.group(2)
            # CommonMark forbids backticks in the info string of a backtick fence.
            if not (marker[0] == "`" and "`" in rest):
                fence_char = marker[0]
                fence_len = len(marker)
                continue

        kept.append(_INLINE_CODE_RE.sub("", line))

    return "\n".join(kept)


def _normalize_target(raw_target: str) -> str:
    """Normalize a wikilink or frontmatter note reference into a comparable target."""
    cleaned = raw_target.strip()
    if cleaned.startswith("[[") and cleaned.endswith("]]"):
        cleaned = cleaned[2:-2].strip()
    if "|" in cleaned:
        cleaned = cleaned.split("|", 1)[0].rstrip("\\").strip()
    if "#" in cleaned:
        cleaned = cleaned.split("#", 1)[0].strip()
    cleaned = cleaned.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def _extract_body_targets(body: str) -> list[str]:
    """Extract normalized wikilink targets from prose, ignoring code and unclosed ``[[``."""
    stripped = _strip_code_spans(body)
    targets: list[str] = []
    for match in _WIKILINK_RE.finditer(stripped):
        norm = _normalize_target(match.group(1))
        if norm:
            targets.append(norm)
    return targets


def _clip_summary(text: str, max_chars: int = _SUMMARY_MAX_CHARS) -> str:
    """Redact secrets before collapsing whitespace and clipping summary length."""
    redacted, _ = redact_secrets(text)
    collapsed = _WHITESPACE_RE.sub(" ", redacted).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."


def _parse_contradictions(raw_response: str) -> list[object] | None:
    """Parse an Ollama JSON array (or ``{"contradictions": [...]}`` wrapper)."""
    if not raw_response.strip():
        return None
    try:
        parsed = json.loads(raw_response)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict) and isinstance(parsed.get("contradictions"), list):
        return parsed["contradictions"]
    return None


class _NoteIndex:
    """Lookup index resolving targets by vault-relative POSIX path, id, or stem."""

    def __init__(self, notes: list[NoteRecord]) -> None:
        self._by_rel_path: dict[str, NoteRecord] = {}
        self._by_id: dict[str, NoteRecord] = {}
        self._by_stem: dict[str, NoteRecord] = {}

        for note in notes:
            rel_low = note.rel_path.lower()
            self._by_rel_path[rel_low] = note
            if rel_low.endswith(".md"):
                self._by_rel_path[rel_low[:-3]] = note
            self._by_id.setdefault(note.frontmatter.id.lower(), note)
            self._by_stem.setdefault(note.path.stem.lower(), note)

    def resolve(self, raw_target: str) -> NoteRecord | None:
        norm = _normalize_target(raw_target)
        if not norm:
            return None
        lower = norm.lower()
        lower_no_md = lower[:-3] if lower.endswith(".md") else lower
        if "/" in lower:
            return self._by_rel_path.get(lower) or self._by_rel_path.get(lower_no_md)
        return (
            self._by_rel_path.get(lower)
            or self._by_id.get(lower_no_md)
            or self._by_stem.get(lower_no_md)
        )


def _render_report(report: LintReport, generated_at: datetime) -> str:
    counts: dict[Severity, int] = {"error": 0, "warning": 0, "info": 0}
    for issue in report.issues:
        counts[issue.severity] += 1

    lines = [
        "# Vault Lint Report",
        "",
        f"- **Generated:** {_format_ts(generated_at)}",
        f"- **Checked notes:** {report.checked_notes}",
        f"- **Semantic check:** {'yes' if report.semantic_checked else 'no'}",
        f"- **Issues:** {len(report.issues)} (error: {counts['error']}, warning: {counts['warning']}, info: {counts['info']})",
        "",
    ]

    if not report.issues:
        lines.append("_No lint issues found._")
        return "\n".join(lines) + "\n"

    for severity, heading in (
        ("error", "Errors"),
        ("warning", "Warnings"),
        ("info", "Info"),
    ):
        bucket = [issue for issue in report.issues if issue.severity == severity]
        if not bucket:
            continue
        lines.append(f"## {heading}")
        lines.append("")
        for issue in bucket:
            lines.append(f"- **[{issue.code}]** `{issue.path}` — {issue.message}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


class VaultLinter:
    """Read-only vault health linter with optional Ollama contradiction auditing."""

    def __init__(self, vault: VaultStore, ollama: LLMClient | None = None) -> None:
        self.vault = vault
        self.ollama = ollama

    def lint(
        self,
        stale_days: int = 7,
        semantic: bool = False,
        write_report: bool = False,
    ) -> LintReport:
        """Run deterministic checks (and optional semantic check) without mutating notes."""
        notes = self.vault.iter_notes(include_raw=True)
        index = _NoteIndex(notes)
        now = datetime.now(timezone.utc)
        issues: list[LintIssue] = []

        incoming: dict[str, set[str]] = defaultdict(set)
        outgoing: dict[str, set[str]] = defaultdict(set)

        self._check_links(notes, index, incoming, outgoing, issues)
        self._check_orphans(notes, incoming, outgoing, issues)
        self._check_stale_active_tasks(notes, now, stale_days, issues)
        self._check_supersedes(notes, index, issues)

        semantic_checked = False
        if semantic:
            semantic_checked = self._check_semantic_contradictions(notes, issues)

        issues.sort(key=lambda item: (_SEVERITY_ORDER[item.severity], item.path, item.code, item.message))
        report = LintReport(
            issues=issues,
            checked_notes=len(notes),
            semantic_checked=semantic_checked,
        )

        if write_report:
            report_path = self.vault.vault_path / _LINT_REPORT_REL_PATH
            self.vault._atomic_write_text(report_path, _render_report(report, now), allow_index=True)

        return report

    def _check_links(
        self,
        notes: list[NoteRecord],
        index: _NoteIndex,
        incoming: dict[str, set[str]],
        outgoing: dict[str, set[str]],
        issues: list[LintIssue],
    ) -> None:
        for note in notes:
            seen_broken: set[str] = set()
            for norm_target in _extract_body_targets(note.body):
                resolved = index.resolve(norm_target)
                if resolved is None:
                    key = norm_target.lower()
                    outgoing[note.rel_path].add(f"missing:{key}")
                    if key not in seen_broken:
                        seen_broken.add(key)
                        safe_target, _ = redact_secrets(norm_target)
                        issues.append(
                            LintIssue(
                                severity="warning",
                                code="BROKEN_LINK",
                                path=note.rel_path,
                                message=f"Broken wikilink '[[{safe_target}]]' does not resolve to any note.",
                            )
                        )
                elif resolved.path != note.path:
                    outgoing[note.rel_path].add(resolved.rel_path)
                    incoming[resolved.rel_path].add(note.rel_path)

            # Count resolved frontmatter links for graph connectivity without
            # flagging knowledge notes whose project hub has not been created yet.
            for fm_ref in (
                note.frontmatter.project,
                note.frontmatter.supersedes,
                note.frontmatter.superseded_by,
            ):
                if not fm_ref:
                    continue
                resolved = index.resolve(fm_ref)
                if resolved is not None and resolved.path != note.path:
                    outgoing[note.rel_path].add(resolved.rel_path)
                    incoming[resolved.rel_path].add(note.rel_path)

    def _check_orphans(
        self,
        notes: list[NoteRecord],
        incoming: dict[str, set[str]],
        outgoing: dict[str, set[str]],
        issues: list[LintIssue],
    ) -> None:
        for note in notes:
            if not note.rel_path.startswith(("knowledge/", "projects/")):
                continue
            if not incoming[note.rel_path] and not outgoing[note.rel_path]:
                issues.append(
                    LintIssue(
                        severity="info",
                        code="ORPHAN_NOTE",
                        path=note.rel_path,
                        message="Note has no incoming or outgoing links.",
                    )
                )

    def _check_stale_active_tasks(
        self,
        notes: list[NoteRecord],
        now: datetime,
        stale_days: int,
        issues: list[LintIssue],
    ) -> None:
        threshold = timedelta(days=stale_days)
        for note in notes:
            if not note.rel_path.startswith("active/"):
                continue
            updated = note.frontmatter.updated.astimezone(timezone.utc)
            age = now - updated
            if age > threshold:
                age_days = int(age.total_seconds() // 86400)
                issues.append(
                    LintIssue(
                        severity="warning",
                        code="STALE_ACTIVE_TASK",
                        path=note.rel_path,
                        message=f"Active task has not been updated in {age_days} days (threshold: {stale_days} days).",
                    )
                )

    def _check_supersedes(
        self,
        notes: list[NoteRecord],
        index: _NoteIndex,
        issues: list[LintIssue],
    ) -> None:
        for note in notes:
            fm = note.frontmatter

            if fm.supersedes and fm.supersedes.strip():
                raw_sup = fm.supersedes.strip()
                target = index.resolve(raw_sup)
                if target is None:
                    safe_ref, _ = redact_secrets(raw_sup)
                    issues.append(
                        LintIssue(
                            severity="warning",
                            code="BROKEN_SUPERSEDES",
                            path=note.rel_path,
                            message=f"supersedes references missing target '{safe_ref}'.",
                        )
                    )
                elif target.path == note.path:
                    issues.append(
                        LintIssue(
                            severity="warning",
                            code="BROKEN_SUPERSEDES",
                            path=note.rel_path,
                            message="supersedes must not reference the note itself.",
                        )
                    )
                else:
                    back_target = (
                        index.resolve(target.frontmatter.superseded_by)
                        if target.frontmatter.superseded_by
                        else None
                    )
                    mismatches: list[str] = []
                    if target.frontmatter.status != "superseded":
                        mismatches.append(
                            f"target status is '{target.frontmatter.status}', expected 'superseded'"
                        )
                    if back_target is None or back_target.path != note.path:
                        mismatches.append("target superseded_by does not point back to this note")
                    if mismatches:
                        issues.append(
                            LintIssue(
                                severity="warning",
                                code="BROKEN_SUPERSEDES",
                                path=note.rel_path,
                                message=f"Inconsistent supersedes link to '{target.rel_path}': {'; '.join(mismatches)}.",
                            )
                        )

            if fm.superseded_by and fm.superseded_by.strip():
                raw_by = fm.superseded_by.strip()
                target = index.resolve(raw_by)
                if target is None:
                    safe_ref, _ = redact_secrets(raw_by)
                    issues.append(
                        LintIssue(
                            severity="warning",
                            code="BROKEN_SUPERSEDES",
                            path=note.rel_path,
                            message=f"superseded_by references missing target '{safe_ref}'.",
                        )
                    )
                elif target.path == note.path:
                    issues.append(
                        LintIssue(
                            severity="warning",
                            code="BROKEN_SUPERSEDES",
                            path=note.rel_path,
                            message="superseded_by must not reference the note itself.",
                        )
                    )
                else:
                    back_target = (
                        index.resolve(target.frontmatter.supersedes)
                        if target.frontmatter.supersedes
                        else None
                    )
                    mismatches = []
                    if fm.status != "superseded":
                        mismatches.append(f"note status is '{fm.status}', expected 'superseded'")
                    if back_target is None or back_target.path != note.path:
                        mismatches.append("target supersedes does not point back to this note")
                    if mismatches:
                        issues.append(
                            LintIssue(
                                severity="warning",
                                code="BROKEN_SUPERSEDES",
                                path=note.rel_path,
                                message=f"Inconsistent superseded_by link to '{target.rel_path}': {'; '.join(mismatches)}.",
                            )
                        )

    def _check_semantic_contradictions(
        self,
        notes: list[NoteRecord],
        issues: list[LintIssue],
    ) -> bool:
        if self.ollama is None:
            issues.append(
                LintIssue(
                    severity="info",
                    code="OLLAMA_OFFLINE",
                    path=_LINT_REPORT_REL_PATH,
                    message="LLM client is not configured; skipped semantic contradiction check.",
                )
            )
            return False

        provider = str(getattr(self.ollama, "provider", "ollama"))
        is_ollama = provider == "ollama"
        if provider == "none":
            issues.append(
                LintIssue(
                    severity="info",
                    code="LLM_UNAVAILABLE",
                    path=_LINT_REPORT_REL_PATH,
                    message="LLM provider is disabled (BRAIN_LLM_PROVIDER=none); skipped semantic contradiction check.",
                )
            )
            return False
        if not is_ollama and not self.ollama.is_available():
            issues.append(
                LintIssue(
                    severity="info",
                    code="LLM_UNAVAILABLE",
                    path=_LINT_REPORT_REL_PATH,
                    message=f"LLM provider '{provider}' is unavailable or missing API key; skipped semantic contradiction check.",
                )
            )
            return False

        groups: dict[str, list[NoteRecord]] = defaultdict(list)
        for note in notes:
            if not note.rel_path.startswith("knowledge/"):
                continue
            if note.frontmatter.status == "superseded":
                continue
            slug = _project_slug(note.frontmatter.project)
            if slug:
                groups[slug].append(note)

        eligible = [(slug, items) for slug, items in sorted(groups.items()) if len(items) >= 2]
        if not eligible:
            return True

        all_ok = True
        for slug, group in eligible:
            prompt_lines = [
                f"Project: {slug}",
                "Compare the following active knowledge notes for direct contradictions.",
                "Notes:",
            ]
            group_by_id: dict[str, NoteRecord] = {}
            for note in group:
                safe_id, _ = redact_secrets(note.frontmatter.id)
                safe_title, _ = redact_secrets(note.frontmatter.title)
                safe_summary = _clip_summary(note.body)
                prompt_lines.append(f"- id: {safe_id} | title: {safe_title} | summary: {safe_summary}")
                group_by_id[note.frontmatter.id.lower()] = note

            raw_response = self.ollama.generate(
                prompt="\n".join(prompt_lines),
                system=_SEMANTIC_SYSTEM_PROMPT,
                json_mode=True,
            )
            if raw_response is None:
                issues.append(
                    LintIssue(
                        severity="info",
                        code="OLLAMA_OFFLINE" if is_ollama else "LLM_UNAVAILABLE",
                        path=_LINT_REPORT_REL_PATH,
                        message=(
                            "Ollama is unavailable; skipped remaining semantic contradiction checks."
                            if is_ollama
                            else f"LLM provider '{provider}' is unavailable; skipped remaining semantic contradiction checks."
                        ),
                    )
                )
                return False

            entries = _parse_contradictions(raw_response)
            if entries is None:
                issues.append(
                    LintIssue(
                        severity="info",
                        code="OLLAMA_PARSE_ERROR" if is_ollama else "LLM_PARSE_ERROR",
                        path=_LINT_REPORT_REL_PATH,
                        message=f"Could not parse semantic contradiction JSON for project '{slug}'.",
                    )
                )
                all_ok = False
                continue

            seen_pairs: set[tuple[str, ...]] = set()
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                raw_ids = entry.get("notes")
                raw_reason = entry.get("reason")
                if not isinstance(raw_ids, list) or not isinstance(raw_reason, str) or not raw_reason.strip():
                    continue

                matched: list[NoteRecord] = []
                matched_keys: set[str] = set()
                for item in raw_ids:
                    if not isinstance(item, str):
                        continue
                    key = item.strip().lower()
                    if key in matched_keys or key not in group_by_id:
                        continue
                    matched_keys.add(key)
                    matched.append(group_by_id[key])

                if len(matched) < 2:
                    continue

                pair_key = tuple(sorted(matched_keys))
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)

                safe_reason, _ = redact_secrets(raw_reason.strip())
                ids_label = ", ".join(note.frontmatter.id for note in matched)
                issues.append(
                    LintIssue(
                        severity="warning",
                        code="POTENTIAL_CONTRADICTION",
                        path=matched[0].rel_path,
                        message=f"Potential contradiction between {ids_label}: {safe_reason}",
                    )
                )

        return all_ok
