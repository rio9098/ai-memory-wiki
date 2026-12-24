"""Fail-open lifecycle hook handlers for Claude Code and Antigravity."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from brain_wiki.config import BrainConfig
from brain_wiki.models import NoteRecord
from brain_wiki.redaction import redact_secrets
from brain_wiki.vault import VaultStore, _normalize_repo_path, _truncate_text

HookEvent = Literal[
    "claude-session-start",
    "claude-rescue",
    "antigravity-session-start",
    "antigravity-stop",
]

_ABNORMAL_ANTIGRAVITY_REASONS: frozenset[str] = frozenset(
    {"MAX_TOKEN_BUDGET_EXCEEDED", "ERROR", "MAX_INVOCATIONS"}
)
_OPEN_STATUSES: frozenset[str] = frozenset({"handoff-ready", "blocked", "in-progress"})
_STATUS_PRIORITY: dict[str, int] = {
    "handoff-ready": 0,
    "blocked": 1,
    "in-progress": 2,
}
_HOOK_CONTEXT_MAX_CHARS = 1200
_MAX_INJECTED_TASKS = 2
_CONTEXT_HEADER = (
    "Active ai-brain handoff detected "
    "(call brain_resume / brain_checkpoint to stay synced):"
)


def _default_spawn_rescue(
    agent: str,
    transcript_path: Path | None,
    config: BrainConfig,
) -> None:
    """Spawn detached non-blocking ``brain rescue`` without creating a console window."""
    uv_bin = shutil.which("uv")
    tools_dir = (config.vault_path / "_tools").resolve()
    if uv_bin:
        cmd = [uv_bin, "run", "--directory", str(tools_dir), "brain", "rescue", agent]
    else:
        cmd = [sys.executable, "-m", "brain_wiki.cli", "rescue", agent]

    if transcript_path is not None:
        cmd.extend(["--transcript", str(transcript_path)])

    env = os.environ.copy()
    env["BRAIN_VAULT_PATH"] = str(config.vault_path.resolve())

    kwargs: dict[str, Any] = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "shell": False,
    }
    if os.name == "nt":
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        detached_process = getattr(subprocess, "DETACHED_PROCESS", 0)
        kwargs["creationflags"] = create_no_window | detached_process
    else:
        kwargs["start_new_session"] = True

    subprocess.Popen(cmd, **kwargs)


def _extract_workspace_paths(payload: dict[str, Any]) -> list[str]:
    candidates: list[str] = []
    raw_list = payload.get("workspacePaths")
    if isinstance(raw_list, list):
        for item in raw_list:
            if isinstance(item, str) and item.strip():
                norm = _normalize_repo_path(item)
                if norm:
                    candidates.append(norm)

    for key in ("workspacePath", "workspace_path", "workspace", "cwd"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            norm = _normalize_repo_path(raw)
            if norm and norm not in candidates:
                candidates.append(norm)

    return candidates


def _matches_workspace(repo_path: str | None, workspace_paths: list[str]) -> bool:
    norm_repo = _normalize_repo_path(repo_path)
    if not norm_repo or not workspace_paths:
        return False
    for ws in workspace_paths:
        if ws == norm_repo or ws.startswith(norm_repo + "/"):
            return True
    return False


def _select_matching_tasks(vault: VaultStore, payload: dict[str, Any]) -> list[NoteRecord]:
    active = [
        note
        for note in vault.list_active()
        if note.frontmatter.status in _OPEN_STATUSES
    ]
    if not active:
        return []

    workspace_paths = _extract_workspace_paths(payload)
    if workspace_paths:
        matched = [
            note
            for note in active
            if _matches_workspace(note.frontmatter.repo_path, workspace_paths)
        ]
        if matched:
            matched.sort(
                key=lambda n: (
                    _STATUS_PRIORITY.get(n.frontmatter.status, 99),
                    -n.frontmatter.updated.timestamp(),
                )
            )
            return matched[:_MAX_INJECTED_TASKS]

    handoff_ready = [
        note for note in active if note.frontmatter.status == "handoff-ready"
    ]
    handoff_ready.sort(key=lambda n: -n.frontmatter.updated.timestamp())
    return handoff_ready[:_MAX_INJECTED_TASKS]


def _build_session_context(payload: dict[str, Any], config: BrainConfig) -> str:
    vault = VaultStore(config.vault_path)
    targets = _select_matching_tasks(vault, payload)
    if not targets:
        return ""

    per_task_budget = max(
        (_HOOK_CONTEXT_MAX_CHARS - len(_CONTEXT_HEADER) - 2) // len(targets),
        200,
    )
    sections = [
        vault.resume_context(task_id=note.frontmatter.id, max_chars=per_task_budget)
        for note in targets
    ]
    combined = _CONTEXT_HEADER + "\n\n" + "\n\n".join(sections)
    redacted, _ = redact_secrets(combined)
    return _truncate_text(redacted, max_chars=_HOOK_CONTEXT_MAX_CHARS)


def _extract_transcript_path(payload: dict[str, Any], *keys: str) -> Path | None:
    for key in keys:
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            return Path(raw.strip())
    return None


def handle_hook(
    event: HookEvent,
    payload: dict[str, Any],
    config: BrainConfig,
    spawn_rescue: Callable[[str, Path | None], None] | None = None,
) -> dict[str, Any]:
    """Handle a lifecycle hook event fail-open, always returning valid hook JSON."""
    try:
        if not isinstance(payload, dict):
            return {}

        if event == "antigravity-session-start":
            context = _build_session_context(payload, config)
            if not context:
                return {}
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": context,
                        }
                    }
                ]
            }

        if event == "claude-session-start":
            context = _build_session_context(payload, config)
            if not context:
                return {}
            return {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": context,
                }
            }

        spawner = spawn_rescue or (
            lambda agent, transcript: _default_spawn_rescue(agent, transcript, config)
        )

        if event == "antigravity-stop":
            reason = payload.get("terminationReason")
            if isinstance(reason, str) and reason in _ABNORMAL_ANTIGRAVITY_REASONS:
                transcript_path = _extract_transcript_path(payload, "transcriptPath")
                spawner("antigravity", transcript_path)
            return {}

        if event == "claude-rescue":
            transcript_path = _extract_transcript_path(payload, "transcript_path")
            spawner("claude", transcript_path)
            return {}

        return {}
    except Exception:
        return {}
