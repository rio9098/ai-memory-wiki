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

## Full Documentation

See **[SETUP.md](SETUP.md)** for full prerequisites, tech stack, GPU/CPU Ollama notes, manual step-by-step setup, Dockerized Hermes instructions, adding new AI agents, and uninstall/rollback procedures.
