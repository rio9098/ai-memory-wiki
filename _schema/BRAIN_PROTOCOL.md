# AI Brain Protocol

Shared memory lives in plain Markdown inside this Obsidian vault. You interact with it through the `ai-brain` MCP tools (never by dumping full transcripts into context).

## Lifecycle Rules

1. **Resume on start or handoff:** At session start, after switching agents, or when the user says "continue", call `brain_resume` (optionally scoped to `project`).
2. **Track non-trivial work:** Call `brain_start_task` with a concise title, goal, project, repo path, and your `agent` name.
3. **Checkpoint proactively:** Call `brain_checkpoint` after meaningful milestones, before risky/major edits, when switching focus, or when the user asks. Keep `current_state` and `next_step` concrete and compact.
4. **Complete & distill:** When finishing, call `brain_complete_task` with a clear summary, outcomes, and lessons learned. Save reusable decisions, preferences, or gotchas via `brain_save_knowledge`.
5. **Preserve history with `supersedes`:** When a new decision or fact replaces an older note, pass `supersedes` to `brain_save_knowledge` instead of silently overwriting or deleting history.
6. **Query before assuming:** Call `brain_query` before assuming past architectural decisions, conventions, or project history. Use `brain_get_note` only for specific notes or sections you need.
7. **Protect immutable sources:** Never overwrite or modify files under `raw/`. Read and cite them with wikilinks such as `[[raw/source-name]]`.
8. **Never intentionally store secrets:** Automated secret redaction is best-effort only. Do not write API keys, tokens, passwords, private keys, or `.env` values into notes or checkpoints.

## Handoff Target

Keep active handoff updates crisp (~300–600 tokens) so the next agent can resume in one call:
- **Goal:** 1–3 sentences defining the outcome.
- **Current State:** Branch/commit, edited files, passing/failing checks.
- **Decisions Made:** Key choices so they are not re-litigated.
- **Next Concrete Step:** Exact action to run immediately on resume.
- **Blockers:** Any unresolved questions or external issues.

## Tool Surface

- `brain_resume(project?, task_id?)` — compact active handoff summary
- `brain_list_active()` — lightweight list of open tasks
- `brain_start_task(...)` — create an active task note
- `brain_checkpoint(...)` — update state, next step, and activity log
- `brain_complete_task(...)` — archive to `tasks/YYYY/MM/` and update hubs
- `brain_query(query, scope?, limit?)` — hybrid keyword + wikilink + graph search
- `brain_get_note(path_or_id, section?)` — fetch one note or section
- `brain_save_knowledge(...)` — record evergreen notes (with optional `supersedes`)
