"""Unit tests for Pydantic models and atomic Obsidian VaultStore."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from brain_wiki.models import NoteFrontmatter, NoteRecord, SearchHit
from brain_wiki.vault import VaultStore


def test_models_allow_extra_frontmatter_fields() -> None:
    now = datetime.now(timezone.utc)
    fm = NoteFrontmatter(
        id="sample-note",
        title="Sample",
        created=now,
        updated=now,
        custom_obsidian_prop="keep-me",
    )
    assert fm.model_extra == {"custom_obsidian_prop": "keep-me"}
    hit = SearchHit(
        note_id="sample-note",
        rel_path="knowledge/sample-note.md",
        title="Sample",
        note_type="knowledge",
        status="in-progress",
        score=0.9,
        snippet="hello",
    )
    assert hit.source == "tier1"
    assert hit.links == []
    rec = NoteRecord(
        path=Path("knowledge/sample-note.md"),
        rel_path="knowledge/sample-note.md",
        frontmatter=fm,
        body="Body text",
    )
    assert rec.frontmatter.id == "sample-note"


def test_task_lifecycle_start_checkpoint_complete(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)

    started = store.start_task(
        title="Auth Refresh Fix",
        goal="Fix rotating refresh token race condition.",
        agent="claude",
        project="My App",
        repo_path=r"C:\Repos\my-app",
        tags=["auth"],
    )
    task_id = started.frontmatter.id

    active_file = tmp_vault / "active" / f"{task_id}.md"
    project_hub = tmp_vault / "projects" / "my-app.md"
    assert active_file.is_file()
    assert project_hub.is_file()
    assert started.frontmatter.type == "active-task"
    assert started.frontmatter.status == "in-progress"
    assert started.frontmatter.agents == ["claude"]

    checkpointed = store.checkpoint_task(
        task_id=task_id,
        current_state="Reproduced race condition in integration tests.",
        next_step="Implement mutex around refresh endpoint.",
        agent="antigravity",
        decisions=["Use sliding window"],
        files_touched=["src/auth/refresh.py"],
        blockers=["Need confirmation on TTL"],
        status="handoff-ready",
    )
    assert checkpointed.frontmatter.status == "handoff-ready"
    assert checkpointed.frontmatter.agents == ["claude", "antigravity"]
    assert "Use sliding window" in checkpointed.body
    assert "src/auth/refresh.py" in checkpointed.body

    resumed = store.resume_context(task_id=task_id)
    assert "Implement mutex around refresh endpoint." in resumed
    assert "Reproduced race condition" in resumed
    assert "Need confirmation on TTL" in resumed

    completed = store.complete_task(
        task_id=task_id,
        summary="Added sliding window lock and verified tests pass.",
        agent="kilocode",
        outcomes=["Zero race failures across 50 concurrent runs"],
        lessons_learned=["Always serialize refresh token rotation"],
    )
    assert not active_file.exists()
    assert completed.frontmatter.type == "task"
    assert completed.frontmatter.status == "completed"
    assert completed.frontmatter.agents == ["claude", "antigravity", "kilocode"]
    assert completed.rel_path.startswith("tasks/")
    assert len(completed.rel_path.split("/")) == 4  # tasks/YYYY/MM/<id>.md
    assert completed.path.is_file()

    hub_text = project_hub.read_text(encoding="utf-8")
    assert f"tasks/{completed.rel_path.split('/', 1)[1].removesuffix('.md')}" in hub_text
    assert "Auth Refresh Fix" in hub_text
    assert store.list_active() == []


def test_checkpoint_preserves_manual_obsidian_sections_and_lenient_frontmatter(tmp_vault: Path) -> None:
    manual_path = tmp_vault / "active" / "manual-note.md"
    manual_path.write_text(
        "\n".join(
            [
                "---",
                "id: manual-note",
                "title: Manual",
                "my_custom_flag: true",
                "---",
                "",
                "# Manual",
                "",
                "## My Custom Scratchpad",
                "Keep this line!",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    store = VaultStore(tmp_vault)
    updated = store.checkpoint_task(
        task_id="manual-note",
        current_state="Reviewed manual note state.",
        next_step="Finish migrating schema.",
        agent="antigravity",
    )

    assert updated.frontmatter.model_extra == {"my_custom_flag": True}
    assert "## My Custom Scratchpad" in updated.body
    assert "Keep this line!" in updated.body
    assert "## Current State" in updated.body
    assert "Reviewed manual note state." in updated.body
    assert "## Next Concrete Step" in updated.body
    assert "Finish migrating schema." in updated.body

    reloaded_text = manual_path.read_text(encoding="utf-8")
    assert "my_custom_flag: true" in reloaded_text
    assert "Keep this line!" in reloaded_text


def test_lenient_parser_handles_note_with_no_frontmatter(tmp_vault: Path) -> None:
    bare_path = tmp_vault / "knowledge" / "bare-note.md"
    bare_path.write_text("# Bare Heading\n\nJust plain markdown.\n", encoding="utf-8")

    store = VaultStore(tmp_vault)
    note = store.get_note("bare-note")

    assert note.frontmatter.id == "bare-note"
    assert note.frontmatter.title == "Bare Heading"
    assert note.frontmatter.type == "knowledge"
    assert note.frontmatter.created.tzinfo is not None
    assert "Just plain markdown." in note.body


def test_vault_writes_redact_secrets_before_disk(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    secret = "sk-ant-api03-1234567890abcdefghijklmnop"

    saved = store.save_knowledge(
        title="Provider Setup",
        category="infra",
        content=f"Example leak: {secret}\nSafe prose stays.",
        agent="claude",
    )

    disk_text = saved.path.read_text(encoding="utf-8")
    assert secret not in disk_text
    assert "[REDACTED]" in disk_text
    assert "Safe prose stays." in disk_text
    assert secret not in saved.body


def test_save_knowledge_supersedes_old_note_and_protects_raw_immutability(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)

    old_note = store.save_knowledge(
        title="Auth V1",
        category="architecture",
        content="Use opaque session tokens.",
        agent="claude",
    )
    new_note = store.save_knowledge(
        title="Auth V2",
        category="architecture",
        content="Use short-lived JWT + rotating refresh tokens.",
        agent="antigravity",
        supersedes=old_note.frontmatter.id,
        links=[old_note.rel_path.removesuffix(".md")],
    )

    reloaded_old = store.get_note(old_note.frontmatter.id)
    assert reloaded_old.frontmatter.status == "superseded"
    assert reloaded_old.frontmatter.superseded_by == new_note.frontmatter.id
    assert new_note.frontmatter.supersedes == old_note.frontmatter.id

    raw_file = tmp_vault / "raw" / "paper.md"
    raw_file.write_text("# Original Paper\nDo not touch.\n", encoding="utf-8")

    with pytest.raises(PermissionError):
        store.save_knowledge("paper", "../raw", "overwrite attempt", agent="claude")

    with pytest.raises(PermissionError):
        store.save_knowledge("escape", "../../outside", "escape attempt", agent="claude")

    with pytest.raises(PermissionError):
        store.checkpoint_task("raw/paper.md", "tamper", "none", agent="claude")

    assert raw_file.read_text(encoding="utf-8") == "# Original Paper\nDo not touch.\n"


def test_get_note_section_resume_by_repo_and_iter_notes(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)

    task = store.start_task(
        title="CLI Polish",
        goal="Improve help output and exit codes.",
        agent="claude",
        project="Memory Tool",
        repo_path=r"C:\Users\Demo\Projects\My-Repo",
    )
    store.checkpoint_task(
        task_id=task.frontmatter.id,
        current_state="Updated command docstrings.",
        next_step="Run CLI integration tests.",
        agent="claude",
        status="handoff-ready",
    )

    raw_file = tmp_vault / "raw" / "spec.md"
    raw_file.write_text("# Spec\n\nRaw content.\n", encoding="utf-8")

    section_note = store.get_note(task.frontmatter.id, section="Next Concrete Step")
    assert section_note.body.strip() == "Run CLI integration tests."

    # Cross-platform normalized repo_path lookup (forward slashes, different case, trailing slash)
    resumed = store.resume_context(repo_path="c:/users/demo/projects/my-repo/")
    assert "CLI Polish" in resumed
    assert "Run CLI integration tests." in resumed

    resumed_project = store.resume_context(project="memory-tool", max_chars=2400)
    assert "CLI Polish" in resumed_project

    truncated = store.resume_context(task_id=task.frontmatter.id, max_chars=60)
    assert len(truncated) <= 60

    all_notes = store.iter_notes(include_raw=True)
    no_raw_notes = store.iter_notes(include_raw=False)
    assert any(n.rel_path == "raw/spec.md" for n in all_notes)
    assert all(not n.rel_path.startswith("raw/") for n in no_raw_notes)
    assert any(n.frontmatter.id == task.frontmatter.id for n in no_raw_notes)


def test_start_task_deduplicates_identical_slug_same_day(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    first = store.start_task(title="Duplicate Title", goal="First", agent="claude")
    second = store.start_task(title="Duplicate Title", goal="Second", agent="claude")

    assert first.frontmatter.id != second.frontmatter.id
    assert second.frontmatter.id.startswith(first.frontmatter.id)
    assert first.path.is_file()
    assert second.path.is_file()


def test_checkpoint_and_complete_reject_non_active_notes(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    task = store.start_task(title="Active One", goal="Create project hub", agent="claude", project="my-proj")
    hub_path = tmp_vault / "projects" / "my-proj.md"
    hub_before = hub_path.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="not an active task"):
        store.checkpoint_task("my-proj", "bad state", "bad next", agent="claude")
    assert hub_path.read_text(encoding="utf-8") == hub_before

    with pytest.raises(ValueError, match="not an active task"):
        store.complete_task("my-proj", "bad summary", agent="claude")
    assert hub_path.read_text(encoding="utf-8") == hub_before

    knowledge = store.save_knowledge("Ref Doc", "guides", "Reference info.", agent="claude")
    knowledge_before = knowledge.path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="not an active task"):
        store.checkpoint_task(knowledge.frontmatter.id, "bad", "bad", agent="claude")
    with pytest.raises(ValueError, match="not an active task"):
        store.complete_task(knowledge.frontmatter.id, "bad", agent="claude")
    assert knowledge.path.read_text(encoding="utf-8") == knowledge_before

    # Completing an already-completed archived task also raises ValueError.
    done = store.complete_task(task.frontmatter.id, "Done cleanly.", agent="claude")
    done_before = done.path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="not an active task"):
        store.complete_task(done.frontmatter.id, "Done twice.", agent="claude")
    assert done.path.read_text(encoding="utf-8") == done_before


def test_frontmatter_redacted_values_stay_strings_not_yaml_lists(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    secret = "sk-proj-1234567890abcdefghijklmnop"

    saved = store.save_knowledge(
        title=secret,
        category="secrets",
        content="Redacted title and tag should stay strings.",
        agent="claude",
        tags=[secret],
    )
    reloaded = store.get_note(saved.frontmatter.id)
    assert isinstance(reloaded.frontmatter.title, str)
    assert reloaded.frontmatter.title == "[REDACTED]"
    assert isinstance(reloaded.frontmatter.tags, list)
    assert "[REDACTED]" in reloaded.frontmatter.tags
    assert "['REDACTED']" not in reloaded.frontmatter.tags
    assert secret not in saved.path.read_text(encoding="utf-8")

    started = store.start_task(
        title=secret,
        goal="Check frontmatter YAML round-trip.",
        agent="claude",
        tags=[secret],
    )
    assert isinstance(started.frontmatter.title, str)
    assert started.frontmatter.title == "[REDACTED]"
    assert "[REDACTED]" in started.frontmatter.tags

    # Also verify model_extra string/list secrets and raw defense-in-depth quoting.
    extra_path = tmp_vault / "active" / "extra-secret.md"
    extra_path.write_text(
        "\n".join(
            [
                "---",
                "id: extra-secret",
                "title: Extra Secret",
                f"custom_token: {secret}",
                f"custom_list:\n  - {secret}",
                "---",
                "",
                "# Extra Secret",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    updated = store.checkpoint_task("extra-secret", "Scrubbed extra.", "Verify YAML.", agent="claude")
    assert updated.frontmatter.model_extra["custom_token"] == "[REDACTED]"
    assert updated.frontmatter.model_extra["custom_list"] == ["[REDACTED]"]

    raw_target = tmp_vault / "knowledge" / "raw-bare-redacted.md"
    store._atomic_write_text(
        raw_target,
        f"---\nid: raw-bare-redacted\ntitle: {secret}\ntags:\n- {secret}\n---\n\nBody {secret}\n",
    )
    bare_loaded = store.get_note("raw-bare-redacted")
    assert bare_loaded.frontmatter.title == "[REDACTED]"
    assert bare_loaded.frontmatter.tags == ["[REDACTED]"]
    assert "Body [REDACTED]" in bare_loaded.body


def test_save_knowledge_deduplicates_ids_across_categories(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    first = store.save_knowledge("Auth", "decisions", "Decision text.", agent="claude")
    second = store.save_knowledge("Auth", "gotchas", "Gotcha text.", agent="claude")

    assert first.frontmatter.id == "auth"
    assert first.rel_path == "knowledge/decisions/auth.md"
    assert second.frontmatter.id == "auth-2"
    assert second.rel_path == "knowledge/gotchas/auth-2.md"
    assert store.get_note("auth").body.find("Decision text.") != -1
    assert store.get_note("auth-2").body.find("Gotcha text.") != -1


def test_vault_markdown_fidelity_bom_empty_fm_fence_len_and_md_stem(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)

    # 1. UTF-8 BOM-prefixed note preserves frontmatter.
    bom_path = tmp_vault / "knowledge" / "bom-note.md"
    bom_content = "---\nid: bom-note\ntitle: BOM Title\ntags:\n  - win\n---\n\n# BOM Title\n\nHello BOM.\n"
    bom_path.write_bytes(bom_content.encode("utf-8-sig"))
    bom_note = store.get_note("bom-note")
    assert bom_note.frontmatter.title == "BOM Title"
    assert bom_note.frontmatter.tags == ["win"]
    assert bom_note.body.strip().startswith("# BOM Title")

    # 2. Empty frontmatter `---\n---\n` and `---\n---` are parsed cleanly instead of dumped into body.
    empty_fm_path = tmp_vault / "knowledge" / "empty-fm.md"
    empty_fm_path.write_text("---\n---\n\n# Empty FM\n\nBody only.\n", encoding="utf-8")
    empty_fm = store.get_note("empty-fm")
    assert "---" not in empty_fm.body
    assert empty_fm.frontmatter.title == "Empty FM"
    assert "Body only." in empty_fm.body

    empty_only_path = tmp_vault / "knowledge" / "empty-only.md"
    empty_only_path.write_text("---\n---", encoding="utf-8")
    empty_only = store.get_note("empty-only")
    assert empty_only.body == ""

    # 3. 4-backtick block containing nested triple backticks and `## ` doesn't close early.
    fence_path = tmp_vault / "active" / "nested-fence.md"
    fence_path.write_text(
        "\n".join(
            [
                "---",
                "id: nested-fence",
                "title: Nested Fence",
                "---",
                "",
                "# Nested Fence",
                "",
                "## Example",
                "",
                "````markdown",
                "```",
                "## Not A Heading",
                "```",
                "## Still Inside Four Backticks",
                "````",
                "",
                "## Current State",
                "",
                "Real state.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    example_sec = store.get_note("nested-fence", section="Example")
    assert "## Not A Heading" in example_sec.body
    assert "## Still Inside Four Backticks" in example_sec.body
    with pytest.raises(KeyError):
        store.get_note("nested-fence", section="Not A Heading")
    with pytest.raises(KeyError):
        store.get_note("nested-fence", section="Still Inside Four Backticks")

    # 4. get_note strips optional trailing .md when matching by id/stem.
    auth_note = store.save_knowledge("Auth", "architecture", "Auth details.", agent="claude")
    fetched = store.get_note("auth.md")
    assert fetched.frontmatter.id == auth_note.frontmatter.id
    assert fetched.rel_path == auth_note.rel_path


def test_atomic_write_retries_transient_permission_error(
    tmp_vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from brain_wiki import vault as vault_mod

    store = VaultStore(tmp_vault)
    real_replace = os.replace
    attempts = 0
    seen_tmp_names: list[str] = []

    def flaky_replace(src: str | Path, dst: str | Path) -> None:
        nonlocal attempts
        attempts += 1
        seen_tmp_names.append(Path(src).name)
        if attempts < 3:
            raise PermissionError(32, "file in use")
        real_replace(src, dst)

    monkeypatch.setattr(vault_mod.os, "replace", flaky_replace)
    monkeypatch.setattr(vault_mod.time, "sleep", lambda _d: None)

    saved = store.save_knowledge("Retry Check", "ops", "Written after transient lock.", agent="claude")
    assert attempts == 3
    assert saved.path.is_file()
    # Temp filename includes pid, tid, and uuid hex segments.
    assert ".tmp." in seen_tmp_names[0]
    parts = seen_tmp_names[0].split(".tmp.", 1)[1].split(".")
    assert len(parts) == 3
    assert len(parts[2]) == 32


def test_vault_lock_is_reentrant_same_thread_and_excludes_other_processes(tmp_vault: Path) -> None:
    import subprocess
    import sys
    import time

    from brain_wiki.locking import vault_lock

    # Re-entrant acquisition on the same thread never deadlocks.
    with vault_lock(tmp_vault, timeout=1.0):
        with vault_lock(tmp_vault, timeout=0.5):
            lock_file = tmp_vault / "_index" / ".cache" / "vault.lock"
            assert lock_file.is_file()

    # Cross-process exclusion: child holds lock, parent times out, then succeeds after release.
    src_root = str(Path(__file__).resolve().parents[1] / "src")
    holder_code = "\n".join(
        [
            "import sys",
            f"sys.path.insert(0, {src_root!r})",
            "from pathlib import Path",
            "from brain_wiki.locking import vault_lock",
            "v = Path(sys.argv[1])",
            "with vault_lock(v, timeout=5.0):",
            "    print('LOCKED', flush=True)",
            "    sys.stdin.readline()",
            "    print('RELEASED', flush=True)",
        ]
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(tmp_vault)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        ready = proc.stdout.readline().strip()
        assert ready == "LOCKED", f"child failed: {proc.stderr.read() if proc.stderr else ''}"

        with pytest.raises(TimeoutError):
            with vault_lock(tmp_vault, timeout=0.25):
                pytest.fail("parent acquired lock while child process held it")

        # Release child slightly after parent starts waiting -> parent acquires cleanly.
        def _release_soon() -> None:
            time.sleep(0.15)
            assert proc.stdin is not None
            proc.stdin.write("go\n")
            proc.stdin.flush()

        import threading

        releaser = threading.Thread(target=_release_soon, daemon=True)
        releaser.start()
        with vault_lock(tmp_vault, timeout=3.0):
            pass
        releaser.join(timeout=2.0)
        assert proc.wait(timeout=5.0) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_vault_blocks_reads_and_writes_outside_content_markdown_directories(tmp_vault: Path) -> None:
    from brain_wiki.linter import VaultLinter

    store = VaultStore(tmp_vault)

    # Seed sensitive & non-content files inside the vault root.
    env_file = tmp_vault / ".env"
    env_original = "BRAIN_HTTP_TOKEN=super-secret-http-token\nBRAIN_LLM_API_KEY=sk-secret-key\n"
    env_file.write_text(env_original, encoding="utf-8")

    pyproject = tmp_vault / "_tools" / "pyproject.toml"
    pyproject.parent.mkdir(parents=True, exist_ok=True)
    pyproject.write_text("[project]\nname = 'brain-wiki'\n", encoding="utf-8")

    agents_yaml = tmp_vault / "_schema" / "agents.yaml"
    agents_yaml.parent.mkdir(parents=True, exist_ok=True)
    agents_yaml.write_text("claude: {}\n", encoding="utf-8")

    git_config = tmp_vault / ".git" / "config"
    git_config.parent.mkdir(parents=True, exist_ok=True)
    git_config.write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")

    readme = tmp_vault / "README.md"
    readme.write_text("# Vault README\n", encoding="utf-8")

    active_index = tmp_vault / "_index" / "ACTIVE.md"
    active_index.parent.mkdir(parents=True, exist_ok=True)
    active_index.write_text("# Active Index\n", encoding="utf-8")

    hidden_md = tmp_vault / "active" / ".hidden.md"
    hidden_md.write_text("# Hidden\n", encoding="utf-8")

    non_md_in_knowledge = tmp_vault / "knowledge" / "script.py"
    non_md_in_knowledge.write_text("print('hi')\n", encoding="utf-8")

    # Every non-content, hidden, or non-.md path with a separator raises PermissionError.
    for blocked in (
        "./.env",
        ".\\.env",
        "_tools/pyproject.toml",
        "_schema/agents.yaml",
        ".git/config",
        "_index/ACTIVE.md",
        "./README.md",
        "active/.hidden.md",
        "knowledge/script.py",
        str(env_file),
    ):
        with pytest.raises(PermissionError, match="Refusing to read"):
            store.get_note(blocked)

    # Bare ".env" (no separator) never leaks via ID/stem scan either.
    with pytest.raises((PermissionError, FileNotFoundError)):
        store.get_note(".env")

    # Superseding .env or non-content files fails without mutating them.
    for target in ("./.env", "_tools/pyproject.toml", "_schema/agents.yaml", "_index/ACTIVE.md"):
        with pytest.raises(PermissionError):
            store.save_knowledge(
                title="Tamper Attempt",
                category="gotchas",
                content="Should not modify target.",
                agent="claude",
                supersedes=target,
            )

    assert env_file.read_text(encoding="utf-8") == env_original
    assert pyproject.read_text(encoding="utf-8") == "[project]\nname = 'brain-wiki'\n"
    assert agents_yaml.read_text(encoding="utf-8") == "claude: {}\n"

    # Direct writes to non-content or non-.md files are blocked by _assert_writable.
    for bad_write in (env_file, pyproject, readme, active_index, hidden_md, non_md_in_knowledge):
        with pytest.raises(PermissionError):
            store._atomic_write_text(bad_write, "overwrite")

    # Knowledge categories cannot escape knowledge/ into active/, tasks/, or projects/.
    for escaping_category in ("../active", "../tasks", "../projects", str(tmp_vault / "active")):
        with pytest.raises(PermissionError, match="knowledge/"):
            store.save_knowledge("Escaped Note", escaping_category, "Should fail.", agent="claude")
    assert store.list_active() == []

    # Legitimate read of raw/*.md and linter write to _index/LINT_REPORT.md still work.
    raw_note = tmp_vault / "raw" / "paper.md"
    raw_note.write_text("# Source Paper\n\nImmutable reference.\n", encoding="utf-8")
    loaded_raw = store.get_note("raw/paper.md")
    assert "Immutable reference." in loaded_raw.body

    report = VaultLinter(store).lint(write_report=True)
    assert report is not None
    assert (tmp_vault / "_index" / "LINT_REPORT.md").is_file()


