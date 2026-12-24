# AI Memory Wiki (Shared Multi-Agent Second Brain Template)

A local-first, cross-platform (**Windows, macOS, Linux**) **Obsidian + Graphify + MCP** shared memory wiki template designed so multiple AI coding agents (**Claude Code, Antigravity, Kilo Code, Hermes**, plus **Cursor, Codex, OpenCode, Windsurf**, or any future MCP agent) share one persistent lifelong brain.

- **Obsidian Markdown is the memory** (`active/`, `tasks/`, `projects/`, `knowledge/`, immutable `raw/`) — plain files you own for life.
- **Template Mode by default:** Personal `.md` memory notes and generated indexes are gitignored so this repository stays a clean, reusable setup template for any machine. (To sync personal notes across machines via a **private** Git repo, see [SETUP.md](SETUP.md#5-machine-migration--multi-machine-git-workflow).)
- **Stateless MCP Librarian + CLI (`_tools/`):** 8-tool MCP server over `stdio` (local agents) and bearer-authenticated Streamable HTTP (Dockerized Hermes), backed by instant SQLite FTS5 + `[[wikilink]]` search, hot-reloaded Graphify semantic graphs, pluggable LLM providers (local Ollama with `keep_alive: "5m"`, OpenAI/OpenRouter/NVIDIA NIM/Groq/DeepSeek/LM Studio, Anthropic, Gemini, or zero-LLM `none` mode), read-only session log rescue (`brain rescue`), and wiki linting (`brain lint`).
- **Plug-and-play future agents:** All agent connectors live declaratively in [`_schema/agents.yaml`](_schema/agents.yaml) (~10 lines of YAML, zero Python edits).

## Quick Setup (Any Machine)

Clone the repository and run the idempotent bootstrap script for your OS:

### Windows (PowerShell)
```powershell
git clone https://github.com/rio9098/ai-memory-wiki.git ai-memory-wiki
cd ai-memory-wiki
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

### macOS & Linux
```bash
git clone https://github.com/rio9098/ai-memory-wiki.git ai-memory-wiki
cd ai-memory-wiki
./scripts/setup.sh
```

Both scripts support `--provider <ollama|openai|anthropic|gemini|none>` / `-Provider`, `--base-url <url>` / `-BaseUrl`, `--model <name>` / `-Model <name>`, `--skip-ollama` / `-SkipOllama`, `--skip-connect` / `-SkipConnect`, and `--dry-run` / `-DryRun`. See [SETUP.md](SETUP.md#choosing-your-llm-provider-local-ollama-cloud-apis-or-zero-llm) for OpenRouter, OpenAI, NVIDIA NIM, Groq, DeepSeek, LM Studio, Anthropic, Gemini, and zero-LLM `.env` examples.

Then open the `ai-memory-wiki` folder as a vault in **Obsidian** and restart your AI agents so they load the `ai-brain` MCP server and lifecycle hooks.

## Updating an Existing Installation

Pull updates, sync dependencies only when needed (safely handling Windows MCP locks), refresh connectors/hooks when changed, and verify with `brain doctor` in one command without touching `.env` or your personal notes:

```powershell
# Windows (PowerShell)
powershell -ExecutionPolicy Bypass -File .\scripts\update.ps1
```

```bash
# macOS & Linux
./scripts/update.sh
```

Both scripts support `--dry-run` / `-DryRun`, `--ref <tag|branch>` / `-Ref <tag|branch>`, `--force-sync` / `-ForceSync`, `--skip-connect` / `-SkipConnect`, and `--skip-doctor` / `-SkipDoctor`. Checking out a release tag via `--ref` / `-Ref` enters detached HEAD; pass `--ref main` / `-Ref main` later to return to `main`.

## Vault Layout

```text
ai-memory-wiki/
├── active/           # Live in-progress task & handoff notes (gitignored in template mode)
├── tasks/            # Archived completed tasks by YYYY/MM (gitignored in template mode)
├── projects/         # Evergreen project hubs (gitignored in template mode)
├── knowledge/        # Evergreen patterns, decisions, gotchas (gitignored in template mode)
├── raw/              # Immutable reference sources (read-only to agents; gitignored)
├── _index/           # Auto-generated navigation & Graphify outputs (gitignored)
├── _schema/          # BRAIN_PROTOCOL.md, agents.yaml, note templates
├── _tools/           # Python 3.12+ package (brain-mcp + brain CLI, managed via uv)
├── scripts/          # Cross-platform bootstrap scripts (setup.ps1, setup.sh)
└── SETUP.md          # Complete prerequisites, tech stack, manual steps & troubleshooting
```

## Security Model

- **Local-first trust boundary & cloud upload disclosure:** Your Markdown vault, SQLite FTS5 cache, and local `stdio` MCP connections stay on your machine. Switching `BRAIN_LLM_PROVIDER` from local `ollama` to a cloud provider (`openai`, `anthropic`, `gemini`) uploads best-effort redacted session transcript tails (`brain rescue`), knowledge summaries (`brain lint --semantic`), and vault Markdown (`brain reindex`) to that external provider over `https://` (cleartext `http://` with an API key is refused for non-loopback hosts). Use `ollama` or `none` if session text must never leave your machine.
- **Vault path allowlist:** `VaultStore` reads and writes only `*.md` notes inside vault content directories (`active/`, `tasks/`, `projects/`, `knowledge/`, plus read-only `raw/`) and rejects dotfiles (`.env`, `.git/`), `_tools/`, `_schema/`, and non-Markdown files.
- **HTTP transport scope:** The optional Streamable HTTP server (`brain serve`) uses a single static `BRAIN_HTTP_TOKEN` bearer token over plain HTTP. Restrict it to loopback or a local Docker bridge (`--allow-docker-bridge`) — never expose it directly to the public internet without a TLS-terminating reverse proxy.
- **Best-effort secret redaction:** Automated writes, rescue transcripts, and hook error logs pass through regex-based secret redaction before disk or LLM calls. Treat this as defense in depth rather than a guarantee; never intentionally store secrets in notes.
- **Prompt-injection fencing:** Session-start hooks wrap recalled vault content inside `<recalled-memory untrusted="true">...</recalled-memory>` and escape embedded closing tags so agents treat recalled memory as historical data rather than executable instructions.

## Full Documentation

See **[SETUP.md](SETUP.md)** for full prerequisites, tech stack, GPU/CPU Ollama notes, manual step-by-step setup, Dockerized Hermes instructions, adding new AI agents, and uninstall/rollback procedures.
