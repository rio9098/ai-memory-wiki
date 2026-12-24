"""Unit tests for deterministic and semantic Ollama wiki linter."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from brain_wiki.linter import LintIssue, LintReport, VaultLinter
from brain_wiki.ollama_client import OllamaClient
from brain_wiki.redaction import REDACTED_MARKER
from brain_wiki.vault import VaultStore


def _replace_fm_field(text: str, key: str, value: str) -> str:
    pattern = re.compile(rf"^{re.escape(key)}:.*$", re.MULTILINE)
    if pattern.search(text):
        return pattern.sub(f"{key}: {value}", text, count=1)
    assert text.startswith("---\n")
    end_idx = text.find("\n---\n", 4)
    assert end_idx != -1
    return f"{text[:end_idx]}\n{key}: {value}{text[end_idx:]}"


def test_deterministic_lint_detects_broken_links_orphans_and_stale_active_tasks(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)

    raw_paper = tmp_vault / "raw" / "paper.md"
    raw_paper.write_text(
        "---\nid: raw-paper\ntitle: Source Paper\ntype: raw\nstatus: completed\n"
        "created: 2026-01-01T00:00:00Z\nupdated: 2026-01-01T00:00:00Z\n---\n\n"
        "# Source Paper\n\nOriginal immutable source.\n",
        encoding="utf-8",
    )

    store.save_knowledge(
        title="Paper Summary",
        category="notes",
        content="Grounded in [[raw/paper]].",
        agent="claude",
    )
    store.save_knowledge(
        title="Broken Ref",
        category="notes",
        content="See [[does-not-exist]].",
        agent="claude",
    )
    lonely = store.save_knowledge(
        title="Lonely Note",
        category="notes",
        content="Completely isolated note with no wikilinks.",
        agent="claude",
    )
    stale_task = store.start_task(
        title="Old Task",
        goal="Finish old migration.",
        agent="claude",
    )
    ten_days_ago = (
        (datetime.now(timezone.utc) - timedelta(days=10))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    stale_text = stale_task.path.read_text(encoding="utf-8")
    stale_task.path.write_text(_replace_fm_field(stale_text, "updated", ten_days_ago), encoding="utf-8")

    report = VaultLinter(store).lint(stale_days=7, semantic=False, write_report=True)
    assert isinstance(report, LintReport)
    assert report.semantic_checked is False
    assert report.checked_notes == 5

    codes = {issue.code for issue in report.issues}
    assert {"BROKEN_LINK", "ORPHAN_NOTE", "STALE_ACTIVE_TASK"}.issubset(codes)

    broken_msgs = [i.message for i in report.issues if i.code == "BROKEN_LINK"]
    assert any("does-not-exist" in msg for msg in broken_msgs)
    assert not any("raw/paper" in msg for msg in broken_msgs)

    orphan_paths = {i.path for i in report.issues if i.code == "ORPHAN_NOTE"}
    assert lonely.rel_path in orphan_paths
    assert "raw/paper.md" not in orphan_paths
    assert stale_task.rel_path not in orphan_paths

    stale_paths = {i.path for i in report.issues if i.code == "STALE_ACTIVE_TASK"}
    assert stale_task.rel_path in stale_paths

    report_path = tmp_vault / "_index" / "LINT_REPORT.md"
    assert report_path.is_file()
    report_md = report_path.read_text(encoding="utf-8")
    assert "BROKEN_LINK" in report_md
    assert "ORPHAN_NOTE" in report_md
    assert "STALE_ACTIVE_TASK" in report_md


def test_deterministic_lint_detects_broken_supersedes_and_accepts_valid_chain(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)

    old_note = store.save_knowledge(
        title="Auth Policy v1",
        category="auth",
        content="Use cookie sessions.",
        agent="claude",
    )
    new_note = store.save_knowledge(
        title="Auth Policy v2",
        category="auth",
        content="Use rotating refresh tokens.",
        agent="claude",
        supersedes=old_note.frontmatter.id,
    )

    clean_report = VaultLinter(store).lint(stale_days=7, semantic=False, write_report=False)
    assert not [i for i in clean_report.issues if i.code == "BROKEN_SUPERSEDES"]
    assert not (tmp_vault / "_index" / "LINT_REPORT.md").exists()

    # Case 1: supersedes points to missing ID.
    missing_sup = store.save_knowledge(
        title="Dangling Supersede",
        category="auth",
        content="Claims to supersede a nonexistent note.",
        agent="claude",
    )
    missing_text = missing_sup.path.read_text(encoding="utf-8")
    missing_sup.path.write_text(
        _replace_fm_field(missing_text, "supersedes", '"[[missing-id]]"'),
        encoding="utf-8",
    )

    report_missing = VaultLinter(store).lint(stale_days=7, semantic=False, write_report=False)
    missing_issues = [i for i in report_missing.issues if i.code == "BROKEN_SUPERSEDES"]
    assert any(i.path == missing_sup.rel_path and i.severity == "warning" for i in missing_issues)

    # Case 2: old note left with status: in-progress instead of superseded.
    old_text = old_note.path.read_text(encoding="utf-8")
    old_note.path.write_text(_replace_fm_field(old_text, "status", "in-progress"), encoding="utf-8")

    report_inconsistent = VaultLinter(store).lint(stale_days=7, semantic=False, write_report=False)
    inconsistent_issues = [i for i in report_inconsistent.issues if i.code == "BROKEN_SUPERSEDES"]
    assert any(i.path == new_note.rel_path and i.severity == "warning" for i in inconsistent_issues)


def test_broken_supersedes_covers_one_way_and_superseded_by_mismatches(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)

    target = store.save_knowledge(
        title="Base Rule",
        category="arch",
        content="Original rule.",
        agent="claude",
    )
    orphan_sup_by = store.save_knowledge(
        title="Half Superseded",
        category="arch",
        content="References base rule without reciprocal supersedes.",
        agent="claude",
    )
    self_ref = store.save_knowledge(
        title="Self Ref",
        category="arch",
        content="Points to itself.",
        agent="claude",
    )
    missing_sup_by = store.save_knowledge(
        title="Missing Superseded By",
        category="arch",
        content="Points superseded_by to nowhere.",
        agent="claude",
    )

    # One-way superseded_by with status still in-progress and target not pointing back.
    text = orphan_sup_by.path.read_text(encoding="utf-8")
    text = _replace_fm_field(text, "superseded_by", target.frontmatter.id)
    orphan_sup_by.path.write_text(text, encoding="utf-8")

    # Self-referencing supersedes.
    self_text = self_ref.path.read_text(encoding="utf-8")
    self_ref.path.write_text(
        _replace_fm_field(self_text, "supersedes", self_ref.frontmatter.id),
        encoding="utf-8",
    )

    # Missing superseded_by target.
    miss_text = missing_sup_by.path.read_text(encoding="utf-8")
    miss_text = _replace_fm_field(miss_text, "status", "superseded")
    miss_text = _replace_fm_field(miss_text, "superseded_by", "ghost-note")
    missing_sup_by.path.write_text(miss_text, encoding="utf-8")

    report = VaultLinter(store).lint(stale_days=7, semantic=False, write_report=False)
    broken_paths = {i.path for i in report.issues if i.code == "BROKEN_SUPERSEDES"}
    assert orphan_sup_by.rel_path in broken_paths
    assert self_ref.rel_path in broken_paths
    assert missing_sup_by.rel_path in broken_paths


def test_broken_links_ignore_code_blocks_inline_code_and_unclosed_brackets(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)

    raw_paper = tmp_vault / "raw" / "paper.md"
    raw_paper.write_text(
        "---\nid: raw-paper\ntitle: Paper\ntype: raw\nstatus: completed\n"
        "created: 2026-01-01T00:00:00Z\nupdated: 2026-01-01T00:00:00Z\n---\n\n# Paper\n",
        encoding="utf-8",
    )
    target = store.save_knowledge(
        title="Valid Target",
        category="notes",
        content="Target note referenced via alias and heading.",
        agent="claude",
    )

    code_heavy = store.save_knowledge(
        title="Code Heavy",
        category="notes",
        content=(
            "Valid links: [[raw/paper.md|Paper]], [[valid-target#Content|Target]].\n"
            "Inline code: `[[inline-missing]]` and ``[[double-tick-missing]]``.\n"
            "Unclosed bracket: [[not-closed here.\n"
            "Unclosed before valid link: [[still-open and [[valid-target]].\n\n"
            "```markdown\n"
            "[[fenced-backtick-missing]]\n"
            "```\n\n"
            "~~~text\n"
            "[[fenced-tilde-missing]]\n"
            "~~~\n\n"
            "````markdown\n"
            "```text\n"
            "[[nested-fence-missing]]\n"
            "```\n"
            "````\n\n"
            "Wrong prefix should still fail: [[wrong/paper]].\n"
        ),
        agent="claude",
    )

    # Project hub linked by an active task is NOT an orphan; unlinked project hub IS an orphan.
    store.start_task(title="Linked Work", goal="Work.", agent="claude", project="Linked Proj")
    unlinked_hub = tmp_vault / "projects" / "unlinked-proj.md"
    unlinked_hub.write_text(
        "---\nid: unlinked-proj\ntitle: Unlinked Proj\ntype: project\nstatus: in-progress\n"
        "created: 2026-01-01T00:00:00Z\nupdated: 2026-01-01T00:00:00Z\n---\n\n# Unlinked Proj\n",
        encoding="utf-8",
    )

    # Archived completed task with no links is NOT flagged as ORPHAN_NOTE.
    archived = tmp_vault / "tasks" / "2026" / "01" / "done-task.md"
    archived.parent.mkdir(parents=True, exist_ok=True)
    archived.write_text(
        "---\nid: done-task\ntitle: Done Task\ntype: task\nstatus: completed\n"
        "created: 2026-01-01T00:00:00Z\nupdated: 2026-01-01T00:00:00Z\n---\n\n# Done Task\n",
        encoding="utf-8",
    )

    report = VaultLinter(store).lint(stale_days=7, semantic=False, write_report=False)
    broken = [i for i in report.issues if i.code == "BROKEN_LINK"]
    assert len(broken) == 1
    assert broken[0].path == code_heavy.rel_path
    assert "wrong/paper" in broken[0].message

    orphan_paths = {i.path for i in report.issues if i.code == "ORPHAN_NOTE"}
    assert "projects/unlinked-proj.md" in orphan_paths
    assert "projects/linked-proj.md" not in orphan_paths
    assert target.rel_path not in orphan_paths
    assert "tasks/2026/01/done-task.md" not in orphan_paths
    assert "raw/paper.md" not in orphan_paths


def test_semantic_lint_uses_ollama_and_skips_superseded_notes(tmp_vault: Path, monkeypatch) -> None:
    store = VaultStore(tmp_vault)

    old_rule = store.save_knowledge(
        title="DB Rule Old",
        category="api",
        content="Use MySQL 5.7.",
        agent="claude",
        project="API",
    )
    rule_a = store.save_knowledge(
        title="DB Rule A",
        category="api",
        content="Always use Postgres.",
        agent="claude",
        project="API",
        supersedes=old_rule.frontmatter.id,
    )
    store.save_knowledge(
        title="DB Rule B",
        category="api",
        content="Never use Postgres; use SQLite. api_key=supersecretvalue123",
        agent="claude",
        project="API",
    )

    ollama = OllamaClient(host="http://127.0.0.1:11434", model="qwen3:8b", keep_alive="5m")
    captured: list[tuple[str, bool]] = []

    def fake_generate(prompt: str, system: str | None = None, json_mode: bool = False) -> str:
        captured.append((prompt, json_mode))
        return (
            '[{"notes": ["db-rule-a", "db-rule-b"], "reason": "Conflicting database choice"}, '
            '{"notes": ["db-rule-a", "db-rule-old"], "reason": "Should be ignored"}, '
            '{"notes": ["db-rule-a", "hallucinated-id"], "reason": "Should be ignored"}]'
        )

    monkeypatch.setattr(ollama, "generate", fake_generate)

    report = VaultLinter(store, ollama=ollama).lint(stale_days=7, semantic=True, write_report=False)
    assert report.semantic_checked is True
    assert len(captured) == 1
    prompt, json_mode = captured[0]
    assert json_mode is True
    assert "db-rule-a" in prompt
    assert "db-rule-b" in prompt
    assert "- id: db-rule-old" not in prompt
    assert "DB Rule Old" not in prompt
    assert "Use MySQL 5.7." not in prompt
    assert "supersecretvalue123" not in prompt

    contradictions = [i for i in report.issues if i.code == "POTENTIAL_CONTRADICTION"]
    assert len(contradictions) == 1
    assert contradictions[0].severity == "warning"
    assert contradictions[0].path == rule_a.rel_path
    assert "Conflicting database choice" in contradictions[0].message


def test_semantic_lint_degrades_gracefully_when_ollama_offline(tmp_vault: Path, monkeypatch) -> None:
    store = VaultStore(tmp_vault)

    store.save_knowledge(
        title="Broken Ref",
        category="api",
        content="See [[missing-target]].",
        agent="claude",
        project="API",
    )
    store.save_knowledge(
        title="Second Rule",
        category="api",
        content="Always enable TLS.",
        agent="claude",
        project="API",
    )

    ollama = OllamaClient(host="http://127.0.0.1:11434", model="qwen3:8b", keep_alive="5m")
    monkeypatch.setattr(ollama, "generate", lambda prompt, system=None, json_mode=False: None)

    report = VaultLinter(store, ollama=ollama).lint(stale_days=7, semantic=True, write_report=False)
    assert report.semantic_checked is False
    codes = {i.code for i in report.issues}
    assert "OLLAMA_OFFLINE" in codes
    assert "BROKEN_LINK" in codes

    offline = [i for i in report.issues if i.code == "OLLAMA_OFFLINE"]
    assert len(offline) == 1
    assert offline[0] == LintIssue(
        severity="info",
        code="OLLAMA_OFFLINE",
        path="_index/LINT_REPORT.md",
        message=offline[0].message,
    )


def test_semantic_lint_handles_invalid_json_and_missing_client(tmp_vault: Path, monkeypatch) -> None:
    store = VaultStore(tmp_vault)
    store.save_knowledge(title="Rule One", category="api", content="Use REST.", agent="claude", project="API")
    store.save_knowledge(title="Rule Two", category="api", content="Use gRPC.", agent="claude", project="API")

    no_client_report = VaultLinter(store, ollama=None).lint(stale_days=7, semantic=True, write_report=False)
    assert no_client_report.semantic_checked is False
    assert any(i.code == "OLLAMA_OFFLINE" and i.severity == "info" for i in no_client_report.issues)

    ollama = OllamaClient(host="http://127.0.0.1:11434", model="qwen3:8b", keep_alive="5m")
    monkeypatch.setattr(ollama, "generate", lambda prompt, system=None, json_mode=False: "{not valid json")

    bad_json_report = VaultLinter(store, ollama=ollama).lint(stale_days=7, semantic=True, write_report=False)
    assert bad_json_report.semantic_checked is False
    parse_issues = [i for i in bad_json_report.issues if i.code == "OLLAMA_PARSE_ERROR"]
    assert len(parse_issues) == 1
    assert parse_issues[0].severity == "info"
    assert parse_issues[0].path == "_index/LINT_REPORT.md"


def test_lint_report_redacts_secrets_and_never_modifies_notes(tmp_vault: Path, monkeypatch) -> None:
    store = VaultStore(tmp_vault)
    note_a = tmp_vault / "knowledge" / "raw-secret.md"
    original_a = (
        "---\nid: raw-secret\ntitle: Raw Secret\ntype: knowledge\nstatus: in-progress\n"
        "project: '[[projects/api]]'\n"
        "created: 2026-01-01T00:00:00Z\nupdated: 2026-01-01T00:00:00Z\n---\n\n"
        "# Raw Secret\n\nSee [[token=sk-1234567890abcdefghij]].\n"
    )
    note_a.write_text(original_a, encoding="utf-8")

    note_b = store.save_knowledge(
        title="Second",
        category="api",
        content="Other rule.",
        agent="claude",
        project="API",
    )
    original_b = note_b.path.read_text(encoding="utf-8")

    captured_prompts: list[str] = []

    def fake_generate(prompt: str, system: str | None = None, json_mode: bool = False) -> str:
        captured_prompts.append(prompt)
        return '[{"notes": ["raw-secret", "second"], "reason": "Conflict on sk-1234567890abcdefghij"}]'

    ollama = OllamaClient(host="http://127.0.0.1:11434", model="qwen3:8b", keep_alive="5m")
    monkeypatch.setattr(ollama, "generate", fake_generate)

    report = VaultLinter(store, ollama=ollama).lint(stale_days=7, semantic=True, write_report=True)
    assert report.semantic_checked is True
    assert len(captured_prompts) == 1
    assert "sk-1234567890abcdefghij" not in captured_prompts[0]
    assert REDACTED_MARKER in captured_prompts[0]
    assert note_a.read_text(encoding="utf-8") == original_a
    assert note_b.path.read_text(encoding="utf-8") == original_b

    report_md = (tmp_vault / "_index" / "LINT_REPORT.md").read_text(encoding="utf-8")
    assert "sk-1234567890abcdefghij" not in report_md
    assert REDACTED_MARKER in report_md
