"""Unit tests for Tier 1 deterministic markdown indexer and FTS5 wikilink search."""

from __future__ import annotations

import warnings
from pathlib import Path

from brain_wiki.indexer import Tier1Indexer
from brain_wiki.vault import VaultStore


def test_rebuild_markdown_indexes_and_instant_search(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    task = store.start_task(
        title="Fix OAuth",
        goal="Fix rotating refresh loop during concurrent token renewal.",
        agent="claude",
        project="Auth Service",
        tags=["oauth"],
    )
    store.save_knowledge(
        title="OAuth Gotcha",
        category="auth",
        content="See [[auth-service]] for shared auth service config and caveats.",
        agent="antigravity",
        project="Auth Service",
        tags=["oauth"],
    )

    idx = Tier1Indexer(store)
    idx.rebuild_markdown_indexes()
    count = idx.sync_cache()

    assert count == 3  # active task + project hub + knowledge note
    assert idx.cache_path == tmp_vault / "_index" / ".cache" / "tier1.db"
    assert idx.cache_path.is_file()

    active_md = (tmp_vault / "_index" / "ACTIVE.md").read_text(encoding="utf-8")
    projects_md = (tmp_vault / "_index" / "PROJECTS.md").read_text(encoding="utf-8")
    assert f"[[{task.frontmatter.id}]]" in active_md
    assert "[[auth-service]]" in projects_md

    hits = idx.search("refresh loop")
    assert len(hits) >= 1
    assert hits[0].note_id == task.frontmatter.id
    assert hits[0].source == "tier1"
    assert hits[0].score > 0

    completed = store.complete_task(
        task_id=task.frontmatter.id,
        summary="Resolved refresh loop with mutex.",
        agent="claude",
    )
    idx.rebuild_markdown_indexes()
    idx.sync_cache()

    active_after = (tmp_vault / "_index" / "ACTIVE.md").read_text(encoding="utf-8")
    recent_after = (tmp_vault / "_index" / "RECENT_TASKS.md").read_text(encoding="utf-8")
    assert f"[[{completed.frontmatter.id}]]" not in active_after
    assert f"[[{completed.frontmatter.id}]]" in recent_after


def test_search_sanitizes_windows_paths_and_fts_punctuation(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    note = store.save_knowledge(
        title="Windows Repo Paths",
        category="tooling",
        content=r"Repo lives at C:\Users\Dev\Projects\kilo-code and handles auth:refresh flow.",
        agent="claude",
    )

    idx = Tier1Indexer(store)
    idx.sync_cache()

    queries = (
        r"C:\Users\Dev\Projects",
        "auth:refresh",
        'unbalanced "quote',
        "kilo-code AND OR NOT ()",
        "   ",
        "***",
    )
    results = {}
    for query in queries:
        hits = idx.search(query)
        assert isinstance(hits, list)
        results[query] = hits

    assert results["   "] == []
    assert results["***"] == []
    assert any(h.note_id == note.frontmatter.id for h in results[r"C:\Users\Dev\Projects"])
    assert any(h.note_id == note.frontmatter.id for h in results["auth:refresh"])
    assert any(h.note_id == note.frontmatter.id for h in results["kilo-code AND OR NOT ()"])


def test_search_indexes_raw_readonly_and_downranks_superseded_notes(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    raw_file = tmp_vault / "raw" / "rfc-note.md"
    raw_content = "# RFC 9999\nPKCE details for public clients.\n"
    raw_file.write_text(raw_content, encoding="utf-8")

    old_note = store.save_knowledge(
        title="Auth V1",
        category="architecture",
        content="Use cookies for session management.",
        agent="claude",
    )
    new_note = store.save_knowledge(
        title="Auth V2",
        category="architecture",
        content="Use JWT for session management.",
        agent="antigravity",
        supersedes=old_note.frontmatter.id,
    )

    idx = Tier1Indexer(store)
    idx.sync_cache()

    # Raw note is indexed read-only and never modified.
    assert raw_file.read_text(encoding="utf-8") == raw_content
    pkce_hits = idx.search("PKCE")
    assert len(pkce_hits) == 1
    assert pkce_hits[0].note_type == "raw"
    assert pkce_hits[0].rel_path == "raw/rfc-note.md"

    session_hits = idx.search("session")
    ids = [h.note_id for h in session_hits]
    assert new_note.frontmatter.id in ids
    assert old_note.frontmatter.id in ids
    assert ids.index(new_note.frontmatter.id) < ids.index(old_note.frontmatter.id)

    new_hit = next(h for h in session_hits if h.note_id == new_note.frontmatter.id)
    old_hit = next(h for h in session_hits if h.note_id == old_note.frontmatter.id)
    assert new_hit.score > old_hit.score
    assert old_hit.status == "superseded"
    assert "[superseded]" in old_hit.snippet.lower()


def test_corrupt_cache_db_auto_recovers(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    note = store.save_knowledge(
        title="Recovery Check",
        category="ops",
        content="Verify SQLite cache rebuilds automatically from corrupt bytes.",
        agent="claude",
    )

    idx = Tier1Indexer(store)
    idx.cache_path.parent.mkdir(parents=True, exist_ok=True)
    idx.cache_path.write_bytes(b"NOT A VALID SQLITE DATABASE \x00\xff\xfe garbage")

    count = idx.sync_cache()
    assert count == 1
    hits = idx.search("corrupt bytes")
    assert len(hits) == 1
    assert hits[0].note_id == note.frontmatter.id

    # Also recover directly on search() without an explicit sync_cache() call.
    idx.cache_path.write_bytes(b"CORRUPTED AGAIN \x01\x02\x03")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        recovered_hits = idx.search("rebuilds automatically")
    assert len(recovered_hits) == 1
    assert recovered_hits[0].note_id == note.frontmatter.id
    assert not [w for w in caught if issubclass(w.category, ResourceWarning)]


def test_search_scope_and_wikilink_neighbor_expansion(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    active = store.start_task(
        title="Shared Token Active",
        goal="Investigate sharedtoken handling in active work.",
        agent="claude",
        project="Sharedtoken Hub",
    )
    done_source = store.start_task(
        title="Shared Token Done",
        goal="Completed sharedtoken migration.",
        agent="claude",
        project="Sharedtoken Hub",
    )
    done = store.complete_task(
        task_id=done_source.frontmatter.id,
        summary="Finished sharedtoken work.",
        agent="claude",
    )
    raw_file = tmp_vault / "raw" / "sharedtoken-raw.md"
    raw_file.write_text("# Sharedtoken Raw\nReference sharedtoken spec.\n", encoding="utf-8")

    knowledge = store.save_knowledge(
        title="Sharedtoken Guide",
        category="guides",
        content=(
            "Guide covering sharedtoken lifecycle. "
            "Relates to [[sharedtoken-hub|Sharedtoken Hub]] and [[sharedtoken-raw#Details]]."
        ),
        agent="antigravity",
        project="Sharedtoken Hub",
    )
    # Add a note that links into the knowledge note so incoming links are verified too.
    consumer = store.save_knowledge(
        title="Sharedtoken Consumer",
        category="guides",
        content=f"Consumes [[{knowledge.frontmatter.id}]] for sharedtoken validation.",
        agent="antigravity",
    )

    idx = Tier1Indexer(store)
    idx.sync_cache()

    for scope, expected_id in (
        ("active-task", active.frontmatter.id),
        ("task", done.frontmatter.id),
        ("project", "sharedtoken-hub"),
        ("knowledge", knowledge.frontmatter.id),
        ("raw", "sharedtoken-raw"),
    ):
        scoped_hits = idx.search("sharedtoken", scope=scope)
        assert len(scoped_hits) >= 1
        assert all(h.note_type == scope for h in scoped_hits)
        assert any(h.note_id == expected_id for h in scoped_hits)

    knowledge_hits = idx.search("sharedtoken", scope="knowledge")
    guide_hit = next(h for h in knowledge_hits if h.note_id == knowledge.frontmatter.id)
    assert "sharedtoken-hub" in guide_hit.links
    assert "sharedtoken-raw" in guide_hit.links
    assert consumer.frontmatter.id in guide_hit.links
    assert knowledge.frontmatter.id not in guide_hit.links


def test_recent_tasks_capped_at_30_and_code_wikilinks_ignored(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    for num in range(1, 33):
        day = num if num <= 28 else num - 28
        month = 1 if num <= 28 else 2
        task_id = f"2026-{month:02d}-{day:02d}-task-{num:02d}"
        dest = tmp_vault / "tasks" / "2026" / f"{month:02d}" / f"{task_id}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            "\n".join(
                [
                    "---",
                    f"id: {task_id}",
                    f"title: Task {num:02d}",
                    "type: task",
                    "status: completed",
                    f"created: 2026-{month:02d}-{day:02d}T10:00:00Z",
                    f"updated: 2026-{month:02d}-{day:02d}T10:00:00Z",
                    "---",
                    "",
                    f"# Task {num:02d}",
                    "",
                    "Placeholder `[[wikilinks]]` and ```\n[[code-block-link]]\n``` should be ignored.",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    idx = Tier1Indexer(store)
    idx.rebuild_markdown_indexes()
    idx.sync_cache()

    recent_lines = [
        line
        for line in (tmp_vault / "_index" / "RECENT_TASKS.md").read_text(encoding="utf-8").splitlines()
        if line.startswith("- [[")
    ]
    assert len(recent_lines) == 30
    assert "2026-02-04-task-32" in recent_lines[0]
    assert not any("2026-01-01-task-01" in line for line in recent_lines)
    assert not any("2026-01-02-task-02" in line for line in recent_lines)

    hits = idx.search("Task 32")
    task_32 = next(h for h in hits if h.note_id == "2026-02-04-task-32")
    assert "wikilinks" not in task_32.links
    assert "code-block-link" not in task_32.links


def test_projects_index_counts_plaintext_project_name(tmp_vault: Path) -> None:
    hub_path = tmp_vault / "projects" / "auth-service.md"
    hub_path.write_text(
        "\n".join(
            [
                "---",
                "id: auth-service",
                "title: Auth Service",
                "type: project",
                "status: in-progress",
                "created: 2026-12-23T10:00:00Z",
                "updated: 2026-12-23T10:00:00Z",
                "---",
                "",
                "# Auth Service",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    manual_task = tmp_vault / "active" / "2026-12-23-hand-edited.md"
    manual_task.write_text(
        "\n".join(
            [
                "---",
                "id: 2026-12-23-hand-edited",
                "title: Hand Edited Task",
                "type: active-task",
                "status: in-progress",
                "project: Auth Service",
                "created: 2026-12-23T11:00:00Z",
                "updated: 2026-12-23T11:00:00Z",
                "---",
                "",
                "# Hand Edited Task",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    store = VaultStore(tmp_vault)
    idx = Tier1Indexer(store)
    idx.rebuild_markdown_indexes()

    projects_md = (tmp_vault / "_index" / "PROJECTS.md").read_text(encoding="utf-8")
    auth_line = next(line for line in projects_md.splitlines() if "[[auth-service]]" in line)
    assert "active: 1" in auth_line


def test_sync_cache_retries_replace_and_removes_sidecars_only_after_success(
    tmp_vault: Path, monkeypatch
) -> None:
    import os

    import pytest

    from brain_wiki import vault as vault_mod

    store = VaultStore(tmp_vault)
    store.save_knowledge("Sidecar Test", "ops", "Verify sidecar unlink order.", agent="claude")
    idx = Tier1Indexer(store)
    idx.sync_cache()

    sidecars = [Path(f"{idx.cache_path}{ext}") for ext in ("-wal", "-shm", "-journal")]
    for sc in sidecars:
        sc.write_bytes(b"stale-sidecar")

    real_replace = os.replace
    attempts = 0
    sidecars_present_on_replace: list[bool] = []

    def flaky_replace(src: str | Path, dst: str | Path) -> None:
        nonlocal attempts
        attempts += 1
        sidecars_present_on_replace.append(all(sc.exists() for sc in sidecars))
        if attempts < 3:
            raise PermissionError(32, "sharing violation")
        real_replace(src, dst)

    monkeypatch.setattr(vault_mod.os, "replace", flaky_replace)
    monkeypatch.setattr(vault_mod.time, "sleep", lambda _d: None)

    count = idx.sync_cache()
    assert count == 1
    assert attempts == 3
    assert sidecars_present_on_replace == [True, True, True]
    assert all(not sc.exists() for sc in sidecars)

    # Permanent failure leaves existing stale sidecars intact and removes temp DB.
    for sc in sidecars:
        sc.write_bytes(b"keep-on-fail")

    def always_fail(src: str | Path, dst: str | Path) -> None:
        raise PermissionError(32, "still locked")

    monkeypatch.setattr(vault_mod.os, "replace", always_fail)
    with pytest.raises(PermissionError):
        idx.sync_cache()
    assert all(sc.exists() for sc in sidecars)
    assert list(idx.cache_path.parent.glob("*.tmp.*")) == []
