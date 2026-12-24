"""Tests for read-only session log-rescue adapters and RescuePipeline."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from brain_wiki.indexer import Tier1Indexer
from brain_wiki.ollama_client import OllamaClient
from brain_wiki.redaction import REDACTED_MARKER
from brain_wiki.rescue import (
    AntigravityAdapter,
    ClaudeCodeAdapter,
    KiloCodeAdapter,
    RawSessionExtract,
    RescuePipeline,
    default_adapters,
    trim_turns,
)
from brain_wiki.vault import VaultStore


def _make_fake_kilo_db(db_path: Path, *, wal: bool = True) -> None:
    """Create a fixture SQLite DB matching the verified Kilo Code schema."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE project (
                id TEXT PRIMARY KEY,
                worktree TEXT NOT NULL,
                vcs TEXT,
                name TEXT,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                sandboxes TEXT NOT NULL
            );
            CREATE TABLE session (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                slug TEXT NOT NULL,
                directory TEXT NOT NULL,
                title TEXT NOT NULL,
                version TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                time_archived INTEGER,
                FOREIGN KEY (project_id) REFERENCES project(id) ON DELETE CASCADE
            );
            CREATE TABLE message (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL,
                FOREIGN KEY (session_id) REFERENCES session(id) ON DELETE CASCADE
            );
            CREATE TABLE part (
                id TEXT PRIMARY KEY,
                message_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL,
                FOREIGN KEY (message_id) REFERENCES message(id) ON DELETE CASCADE
            );
            """
        )
        conn.execute(
            "INSERT INTO project (id, worktree, vcs, name, time_created, time_updated, sandboxes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("proj-1", "/repos/old-app", "git", "old-app", 1700000000000, 1700000000000, "[]"),
        )
        conn.execute(
            "INSERT INTO project (id, worktree, vcs, name, time_created, time_updated, sandboxes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("proj-2", "/repos/ai-memory-wiki", "git", "ai-memory-wiki", 1700000100000, 1700000200000, "[]"),
        )
        # Older session
        conn.execute(
            "INSERT INTO session (id, project_id, slug, directory, title, version, time_created, time_updated) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("sess-old", "proj-1", "old-slug", "/repos/old-app", "Old session", "1.0", 1700000001000, 1700000005000),
        )
        # Newer session
        conn.execute(
            "INSERT INTO session (id, project_id, slug, directory, title, version, time_created, time_updated) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "sess-new",
                "proj-2",
                "new-slug",
                "/repos/ai-memory-wiki",
                "Fix rescue pipeline",
                "1.0",
                1700000101000,
                1700000500000,
            ),
        )
        conn.execute(
            "INSERT INTO message (id, session_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?)",
            ("msg-old-1", "sess-old", 1700000002000, 1700000002000, json.dumps({"role": "user"})),
        )
        conn.execute(
            "INSERT INTO part (id, message_id, session_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?)",
            ("part-old-1", "msg-old-1", "sess-old", 1700000002000, 1700000002000, json.dumps({"type": "text", "text": "Old turn"})),
        )
        conn.execute(
            "INSERT INTO message (id, session_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?)",
            ("msg-new-1", "sess-new", 1700000102000, 1700000102000, json.dumps({"role": "user"})),
        )
        conn.execute(
            "INSERT INTO message (id, session_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?)",
            ("msg-new-2", "sess-new", 1700000103000, 1700000103000, json.dumps({"role": "assistant"})),
        )
        # Non-text part (reasoning / tool) should be ignored; text parts should be joined.
        conn.executemany(
            "INSERT INTO part (id, message_id, session_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("part-new-1", "msg-new-1", "sess-new", 1700000102000, 1700000102000, json.dumps({"type": "text", "text": "Implement KiloCodeAdapter"})),
                ("part-new-2", "msg-new-2", "sess-new", 1700000103000, 1700000103000, json.dumps({"type": "reasoning", "text": "internal thinking"})),
                ("part-new-3", "msg-new-2", "sess-new", 1700000104000, 1700000104000, json.dumps({"type": "tool", "tool": "read", "state": {"output": "huge dump"}})),
                ("part-new-4", "msg-new-2", "sess-new", 1700000105000, 1700000105000, json.dumps({"type": "text", "text": "Read-only URI mode ready."})),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def test_trim_turns_keeps_tail_and_caps_turn_length() -> None:
    turns = [
        "USER: first very old turn",
        "ASSISTANT: " + ("A" * 1000),
        "USER: latest question",
    ]
    trimmed = trim_turns(turns, max_chars=200, max_turn_chars=100)
    assert trimmed[-1] == "USER: latest question"
    assert all(len(t) <= 100 for t in trimmed)
    assert len("\n".join(trimmed)) <= 200
    assert trim_turns([], max_chars=100) == []


def test_claude_and_antigravity_adapters_ignore_truncated_trailing_jsonl_line(tmp_path: Path) -> None:
    # Missing base dirs return None cleanly
    assert ClaudeCodeAdapter(base_dir=tmp_path / "missing-claude").find_latest() is None
    assert AntigravityAdapter(base_dir=tmp_path / "missing-ag").find_latest() is None

    # Claude Code fixture matching real JSONL shape + truncated trailing line
    claude_dir = tmp_path / "claude_projects" / "my-proj"
    claude_dir.mkdir(parents=True)
    claude_file = claude_dir / "sess-claude-1.jsonl"
    claude_lines = [
        json.dumps({"type": "session-owner", "sessionId": "sess-claude-1"}),
        json.dumps(
            {
                "type": "user",
                "sessionId": "sess-claude-1",
                "cwd": "/repos/ai-memory-wiki",
                "timestamp": "2026-12-23T10:00:00Z",
                "message": {"role": "user", "content": [{"type": "text", "text": "Fix login bug"}]},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "sessionId": "sess-claude-1",
                "cwd": "/repos/ai-memory-wiki",
                "timestamp": "2026-12-23T10:01:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "hidden"},
                        {"type": "tool_use", "name": "read", "input": {}},
                        {"type": "text", "text": "Checking token refresh handler."},
                    ],
                },
            }
        ),
        '{"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "trunc',
    ]
    claude_file.write_text("\n".join(claude_lines) + "\n", encoding="utf-8")

    claude_adapter = ClaudeCodeAdapter(base_dir=tmp_path / "claude_projects")
    claude_extract = claude_adapter.find_latest()
    assert claude_extract is not None
    assert claude_extract.agent == "claude-code"
    assert claude_extract.session_id == "sess-claude-1"
    assert claude_extract.project_hint == "ai-memory-wiki"
    assert claude_extract.turns == [
        "USER: Fix login bug",
        "ASSISTANT: Checking token refresh handler.",
    ]
    assert claude_extract.source_path == claude_file.resolve()

    # Explicit transcript_path works even when base_dir doesn't exist
    explicit_claude = ClaudeCodeAdapter(base_dir=tmp_path / "nope").find_latest(transcript_path=claude_file)
    assert explicit_claude is not None
    assert explicit_claude.session_id == "sess-claude-1"
    assert claude_adapter.find_latest(project_filter="nonexistent-repo") is None

    # Antigravity fixture matching real JSONL shape + truncated trailing line
    ag_conv_id = "conv-abc-123"
    ag_log = tmp_path / "ag_brain" / ag_conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    ag_log.parent.mkdir(parents=True)
    ag_lines = [
        json.dumps(
            {
                "step_index": 0,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-23T11:00:00Z",
                "content": "internal system prompt",
            }
        ),
        json.dumps(
            {
                "step_index": 1,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-23T11:01:00Z",
                "content": "Build Task 5 rescue pipeline",
            }
        ),
        json.dumps(
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-23T11:02:00Z",
                "tool_calls": [{"name": "read_file", "args": {}}],
            }
        ),
        json.dumps(
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-23T11:03:00Z",
                "content": "Inspecting kilo.db schema read-only.",
            }
        ),
        json.dumps(
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "GENERIC",
                "created_at": "2026-12-23T11:03:05Z",
                "content": "tool output noise",
            }
        ),
        '{"step_index": 5, "type": "PLANNER_RESPONSE", "content": "cut off mid',
    ]
    ag_log.write_text("\n".join(ag_lines) + "\n", encoding="utf-8")

    ag_adapter = AntigravityAdapter(base_dir=tmp_path / "ag_brain")
    ag_extract = ag_adapter.find_latest()
    assert ag_extract is not None
    assert ag_extract.agent == "antigravity"
    assert ag_extract.session_id == ag_conv_id
    assert ag_extract.turns == [
        "USER: Build Task 5 rescue pipeline",
        "ASSISTANT: Inspecting kilo.db schema read-only.",
    ]
    assert ag_extract.source_path == ag_log.resolve()

    explicit_ag = AntigravityAdapter(base_dir=tmp_path / "nope").find_latest(transcript_path=ag_log)
    assert explicit_ag is not None
    assert explicit_ag.session_id == ag_conv_id


def test_kilocode_adapter_opens_sqlite_readonly_and_extracts_latest_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Missing DB returns None cleanly (including via XDG_DATA_HOME default)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert KiloCodeAdapter().find_latest() is None
    assert KiloCodeAdapter(db_path=tmp_path / "missing.db").find_latest() is None

    db_path = tmp_path / "kilo" / "kilo.db"
    _make_fake_kilo_db(db_path, wal=True)
    mtime_before = db_path.stat().st_mtime_ns
    size_before = db_path.stat().st_size

    adapter = KiloCodeAdapter(db_path=db_path)
    # Hold a concurrent write transaction open on the WAL DB to prove mode=ro never blocks/locks
    writer = sqlite3.connect(str(db_path), timeout=2.0)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO message (id, session_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?)",
            ("msg-uncommitted", "sess-new", 1700000999000, 1700000999000, json.dumps({"role": "user"})),
        )
        extract = adapter.find_latest()
    finally:
        writer.rollback()
        writer.close()

    assert extract is not None
    assert extract.agent == "kilocode"
    assert extract.session_id == "sess-new"
    assert extract.project_hint == "ai-memory-wiki"
    assert extract.turns == [
        "USER: Implement KiloCodeAdapter",
        "ASSISTANT: Read-only URI mode ready.",
    ]
    assert extract.source_path == db_path.resolve()
    assert db_path.stat().st_mtime_ns == mtime_before
    assert db_path.stat().st_size == size_before

    # Project filter selects matching older session
    old_extract = adapter.find_latest(project_filter="old-app")
    assert old_extract is not None
    assert old_extract.session_id == "sess-old"


def test_rescue_pipeline_redacts_secrets_and_falls_back_when_ollama_offline(
    tmp_vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    claude_dir = tmp_path / "claude" / "demo"
    claude_dir.mkdir(parents=True)
    transcript = claude_dir / "sess-secret.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": "sess-secret",
                        "cwd": "/repos/demo",
                        "timestamp": "2026-12-23T12:00:00Z",
                        "message": {"role": "user", "content": f"Use token {secret} to push"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "sessionId": "sess-secret",
                        "cwd": "/repos/demo",
                        "timestamp": "2026-12-23T12:01:00Z",
                        "message": {"role": "assistant", "content": "Got it, pushing now."},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    vault = VaultStore(tmp_vault)
    indexer = Tier1Indexer(vault)
    ollama = OllamaClient(host="http://127.0.0.1:11434", model="qwen3:8b")
    monkeypatch.setattr(ollama, "generate", lambda *args, **kwargs: None)

    pipeline = RescuePipeline(
        vault=vault,
        indexer=indexer,
        ollama=ollama,
        adapters=[ClaudeCodeAdapter(base_dir=tmp_path / "claude")],
    )
    result = pipeline.rescue(agent="claude", project="demo")

    assert result["status"] == "ok"
    assert result["agent"] == "claude-code"
    assert result["mode"] == "raw-fallback"
    assert result["redactions_count"] >= 1
    assert result["dry_run"] is False
    note_path = Path(str(result["note_path"]))
    assert note_path.is_file()
    assert note_path.parent == tmp_vault / "active"

    note_text = note_path.read_text(encoding="utf-8")
    assert secret not in note_text
    assert REDACTED_MARKER in note_text
    assert "status: handoff-ready" in note_text
    assert "rescued_from: claude-code" in note_text

    active_index = (tmp_vault / "_index" / "ACTIVE.md").read_text(encoding="utf-8")
    assert str(result["note_id"]) in active_index
    assert "status: handoff-ready" in active_index


def test_rescue_pipeline_synthesizes_with_ollama_and_supports_dry_run(
    tmp_vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "ghp_0987654321zyxwvutsrqponmlkjihgfedcba"
    claude_dir = tmp_path / "claude" / "auth"
    claude_dir.mkdir(parents=True)
    transcript = claude_dir / "sess-auth.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "sess-auth",
                "cwd": "/repos/auth",
                "timestamp": "2026-12-23T12:10:00Z",
                "message": {"role": "user", "content": f"Debug auth with {secret}"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    captured_prompts: list[str] = []

    def fake_generate(prompt: str, system: str | None = None, json_mode: bool = False) -> str:
        captured_prompts.append(prompt)
        assert json_mode is True
        assert secret not in prompt
        assert REDACTED_MARKER in prompt
        return json.dumps(
            {
                "title": "Auth Fix",
                "goal": "Fix OAuth refresh flow",
                "current_state": "Isolated failing refresh assertion",
                "decisions": ["Keep strict expiry leeway"],
                "next_step": "Run pytest",
                "blockers": [],
            }
        )

    vault = VaultStore(tmp_vault)
    indexer = Tier1Indexer(vault)
    ollama = OllamaClient(host="http://127.0.0.1:11434", model="qwen3:8b")
    monkeypatch.setattr(ollama, "generate", fake_generate)

    pipeline = RescuePipeline(
        vault=vault,
        indexer=indexer,
        ollama=ollama,
        adapters=[ClaudeCodeAdapter(base_dir=tmp_path / "claude")],
    )

    # Dry run does not write to active/ or _index/ACTIVE.md
    dry_result = pipeline.rescue(agent="claude-code", transcript_path=transcript, dry_run=True)
    assert dry_result["status"] == "ok"
    assert dry_result["mode"] == "ollama"
    assert dry_result["dry_run"] is True
    assert dry_result["redactions_count"] >= 1
    assert list((tmp_vault / "active").glob("*.md")) == []
    assert not (tmp_vault / "_index" / "ACTIVE.md").exists()

    # Live run writes structured handoff note
    live_result = pipeline.rescue(agent="claude-code", transcript_path=transcript, dry_run=False)
    assert live_result["status"] == "ok"
    assert live_result["mode"] == "ollama"
    assert live_result["dry_run"] is False
    assert len(captured_prompts) == 2

    note_path = Path(str(live_result["note_path"]))
    assert note_path.is_file()
    note_text = note_path.read_text(encoding="utf-8")
    assert secret not in note_text
    assert "title: Auth Fix" in note_text
    assert "status: handoff-ready" in note_text
    assert "rescued_from: claude-code" in note_text
    assert "Fix OAuth refresh flow" in note_text
    assert "Keep strict expiry leeway" in note_text
    assert "Run pytest" in note_text


def test_rescue_pipeline_falls_back_on_invalid_ollama_json(
    tmp_vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_adapter = MagicMock()
    fake_adapter.agent_name = "antigravity"
    fake_adapter.find_latest.return_value = RawSessionExtract(
        agent="antigravity",
        session_id="conv-bad-json",
        updated_at=datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc),
        turns=["USER: Do stuff", "ASSISTANT: Doing stuff"],
        source_path=tmp_path / "transcript.jsonl",
    )
    vault = VaultStore(tmp_vault)
    indexer = Tier1Indexer(vault)
    ollama = OllamaClient(host="http://127.0.0.1:11434", model="qwen3:8b")
    monkeypatch.setattr(ollama, "generate", lambda *args, **kwargs: "not valid json {{{")

    pipeline = RescuePipeline(vault=vault, indexer=indexer, ollama=ollama, adapters=[fake_adapter])
    result = pipeline.rescue(agent="antigravity")
    assert result["status"] == "ok"
    assert result["mode"] == "raw-fallback"
    assert result["agent"] == "antigravity"


def test_rescue_pipeline_redacts_before_clipping_long_secrets(
    tmp_vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pem_chunk = "MIIEowIBAAKCAQEA"
    pem_turn = (
        "USER: Key dump:\n"
        "-----BEGIN RSA PRIVATE KEY-----\n"
        + (pem_chunk * 50)
        + "\n-----END RSA PRIVATE KEY-----"
    )
    assert len(pem_turn) > 600

    token_prefix = "ghp_"
    token_body = "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
    straddling_turn = "ASSISTANT: " + ("x" * 579) + " " + token_prefix + token_body
    tok_start = straddling_turn.index(token_prefix)
    assert 590 <= tok_start <= 599
    assert tok_start + len(token_prefix) + len(token_body) > 620

    fake_adapter = MagicMock()
    fake_adapter.agent_name = "claude-code"
    fake_adapter.find_latest.return_value = RawSessionExtract(
        agent="claude-code",
        session_id="sess-long-secrets",
        updated_at=datetime(2026, 12, 23, 12, 30, tzinfo=timezone.utc),
        turns=[pem_turn, straddling_turn],
        source_path=tmp_path / "long.jsonl",
    )

    vault = VaultStore(tmp_vault)
    indexer = Tier1Indexer(vault)
    ollama = OllamaClient(host="http://127.0.0.1:11434", model="qwen3:8b")

    captured_prompts: list[str] = []

    def fake_generate(prompt: str, system: str | None = None, json_mode: bool = False) -> str | None:
        captured_prompts.append(prompt)
        return None  # Trigger raw-fallback so clipped turns are persisted to disk too

    monkeypatch.setattr(ollama, "generate", fake_generate)

    pipeline = RescuePipeline(vault=vault, indexer=indexer, ollama=ollama, adapters=[fake_adapter])
    result = pipeline.rescue(agent="claude-code")

    assert result["status"] == "ok"
    assert result["mode"] == "raw-fallback"
    assert result["redactions_count"] == 2
    assert len(captured_prompts) == 1
    prompt = captured_prompts[0]
    note_text = Path(str(result["note_path"])).read_text(encoding="utf-8")

    for surface in (prompt, note_text):
        assert "BEGIN RSA PRIVATE KEY" not in surface
        assert pem_chunk not in surface
        assert token_prefix not in surface
        assert "ABCDEFGH" not in surface
        assert REDACTED_MARKER in surface


def test_rescue_pipeline_auto_selects_newest_adapter_and_handles_no_sessions(tmp_vault: Path, tmp_path: Path) -> None:
    older = MagicMock()
    older.agent_name = "claude-code"
    older.find_latest.return_value = RawSessionExtract(
        agent="claude-code",
        session_id="old-1",
        updated_at=datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc),
        turns=["USER: older"],
        source_path=tmp_path / "old.jsonl",
    )
    newer = MagicMock()
    newer.agent_name = "kilocode"
    newer.find_latest.return_value = RawSessionExtract(
        agent="kilocode",
        session_id="new-1",
        updated_at=datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc),
        turns=["USER: newer"],
        source_path=tmp_path / "kilo.db",
    )

    vault = VaultStore(tmp_vault)
    indexer = Tier1Indexer(vault)
    ollama = OllamaClient(host="http://127.0.0.1:11434", model="qwen3:8b")
    ollama.generate = MagicMock(return_value=None)  # type: ignore[method-assign]

    pipeline = RescuePipeline(vault=vault, indexer=indexer, ollama=ollama, adapters=[older, newer])
    res = pipeline.rescue(agent="auto")
    assert res["status"] == "ok"
    assert res["agent"] == "kilocode"

    empty_a = MagicMock()
    empty_a.agent_name = "claude-code"
    empty_a.find_latest.return_value = None
    empty_b = MagicMock()
    empty_b.agent_name = "antigravity"
    empty_b.find_latest.return_value = None

    empty_pipeline = RescuePipeline(vault=vault, indexer=indexer, ollama=ollama, adapters=[empty_a, empty_b])
    not_found = empty_pipeline.rescue(agent="auto")
    assert not_found["status"] == "not_found"
    assert not_found["note_id"] is None
    assert not_found["note_path"] is None

    with pytest.raises(ValueError, match="Unknown rescue agent"):
        empty_pipeline.rescue(agent="does-not-exist")

    # default_adapters returns all three concrete adapters
    adapters = default_adapters()
    assert [a.agent_name for a in adapters] == ["claude-code", "antigravity", "kilocode"]


def test_rescue_raw_fallback_escapes_h2_headings_and_caps_slug_length(
    tmp_vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_hint = "very-long-project-name-" + ("segment-" * 20)
    fake_adapter = MagicMock()
    fake_adapter.agent_name = "claude-code"
    fake_adapter.find_latest.return_value = RawSessionExtract(
        agent="claude-code",
        session_id="sess-h2-inject",
        project_hint=long_hint,
        updated_at=datetime(2026, 12, 23, 16, 0, tzinfo=timezone.utc),
        turns=[
            "USER: Paste snippet:\n```\ncode\n```\n## Fake Heading\nStill here",
            "ASSISTANT: Ack.",
        ],
        source_path=tmp_path / "h2.jsonl",
    )

    vault = VaultStore(tmp_vault)
    indexer = Tier1Indexer(vault)
    ollama = OllamaClient(host="http://127.0.0.1:11434", model="qwen3:8b")
    monkeypatch.setattr(ollama, "generate", lambda *args, **kwargs: None)

    pipeline = RescuePipeline(vault=vault, indexer=indexer, ollama=ollama, adapters=[fake_adapter])
    result = pipeline.rescue(agent="claude-code")
    assert result["status"] == "ok"
    assert result["mode"] == "raw-fallback"

    note_id = str(result["note_id"])
    # rescued-YYYYMMDD-HHMMSS-<slug> where <slug> <= 64 chars
    slug_part = note_id.split("-", 3)[3]
    assert len(slug_part) <= 64
    assert not slug_part.endswith("-")

    current_state = vault.get_note(note_id, section="Current State").body
    assert "## Fake Heading" in current_state
    assert "Still here" in current_state
    assert "````text" in current_state
    with pytest.raises(KeyError):
        vault.get_note(note_id, section="Fake Heading")

    # After checkpointing, no orphaned ## Fake Heading top-level section leaks outside Current State.
    checkpointed = vault.checkpoint_task(
        note_id,
        current_state="Replaced cleanly.",
        next_step="Continue work.",
        agent="antigravity",
    )
    assert "## Fake Heading" not in checkpointed.body
    assert "Still here" not in checkpointed.body
    with pytest.raises(KeyError):
        vault.get_note(note_id, section="Fake Heading")
    assert vault.get_note(note_id, section="Current State").body.strip() == "Replaced cleanly."
    assert vault.get_note(note_id, section="Next Concrete Step").body.strip() == "Continue work."


def test_rescue_pipeline_deduplicates_by_session_id_and_updates_in_place(
    tmp_vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_adapter = MagicMock()
    fake_adapter.agent_name = "claude-code"
    fake_adapter.find_latest.return_value = RawSessionExtract(
        agent="claude-code",
        session_id="sess-dedup-123",
        project_hint="demo-app",
        updated_at=datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc),
        turns=["USER: Initial turn", "ASSISTANT: Working on step 1"],
        source_path=tmp_path / "dedup.jsonl",
    )

    responses = iter(
        [
            json.dumps(
                {
                    "title": "First Rescue Title",
                    "goal": "Goal v1",
                    "current_state": "State v1",
                    "decisions": ["Decision v1"],
                    "next_step": "Next v1",
                    "blockers": ["Blocker v1"],
                }
            ),
            json.dumps(
                {
                    "title": "Updated Rescue Title",
                    "goal": "Goal v2",
                    "current_state": "State v2",
                    "decisions": ["Decision v2"],
                    "next_step": "Next v2",
                    "blockers": ["Blocker v2"],
                }
            ),
        ]
    )

    vault = VaultStore(tmp_vault)
    indexer = Tier1Indexer(vault)
    ollama = OllamaClient(host="http://127.0.0.1:11434", model="qwen3:8b")
    monkeypatch.setattr(ollama, "generate", lambda *args, **kwargs: next(responses))

    pipeline = RescuePipeline(vault=vault, indexer=indexer, ollama=ollama, adapters=[fake_adapter])

    first = pipeline.rescue(agent="claude-code", project="demo-app")
    assert first["status"] == "ok"
    active_after_first = list((tmp_vault / "active").glob("*.md"))
    assert len(active_after_first) == 1
    first_note = vault.get_note(str(first["note_id"]))
    assert first_note.frontmatter.session_id == "sess-dedup-123"
    assert first_note.frontmatter.rescued_from == "claude-code"

    # Manually change status and add a custom Obsidian section to verify both update & preservation.
    vault.checkpoint_task(
        first_note.frontmatter.id,
        current_state="Temporarily changed",
        next_step="Temp next",
        agent="claude-code",
        status="in-progress",
    )

    second = pipeline.rescue(agent="claude-code", project="demo-app")
    assert second["status"] == "ok"
    assert second["note_id"] == first["note_id"]
    assert second["note_path"] == first["note_path"]

    active_after_second = list((tmp_vault / "active").glob("*.md"))
    assert len(active_after_second) == 1

    updated = vault.get_note(str(second["note_id"]))
    assert updated.frontmatter.session_id == "sess-dedup-123"
    assert updated.frontmatter.status == "handoff-ready"
    assert updated.frontmatter.title == "Updated Rescue Title"
    assert updated.frontmatter.updated >= first_note.frontmatter.updated
    assert vault.get_note(updated.frontmatter.id, section="Goal").body.strip() == "Goal v2"
    assert vault.get_note(updated.frontmatter.id, section="Current State").body.strip() == "State v2"
    assert "Decision v2" in vault.get_note(updated.frontmatter.id, section="Decisions Made").body
    assert vault.get_note(updated.frontmatter.id, section="Next Concrete Step").body.strip() == "Next v2"
    assert "Blocker v2" in vault.get_note(updated.frontmatter.id, section="Blockers / Open Questions").body

    activity_lines = [
        ln
        for ln in vault.get_note(updated.frontmatter.id, section="Activity Log").body.splitlines()
        if ln.strip().startswith("- ")
    ]
    assert len(activity_lines) >= 3  # initial rescue + checkpoint + second rescue

    # A different session_id still creates a separate active note.
    fake_adapter.find_latest.return_value = RawSessionExtract(
        agent="claude-code",
        session_id="sess-dedup-456",
        project_hint="demo-app",
        updated_at=datetime(2026, 12, 23, 19, 0, tzinfo=timezone.utc),
        turns=["USER: Different session"],
        source_path=tmp_path / "dedup2.jsonl",
    )
    monkeypatch.setattr(ollama, "generate", lambda *args, **kwargs: None)
    third = pipeline.rescue(agent="claude-code", project="demo-app")
    assert third["note_id"] != first["note_id"]
    assert len(list((tmp_vault / "active").glob("*.md"))) == 2

