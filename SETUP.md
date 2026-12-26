# AI Memory Wiki — Cross-Platform Setup Guide

This guide covers setting up, migrating, and maintaining `ai-memory-wiki` on **Windows**, **macOS**, and **Linux** using zero hardcoded paths.

---

## 1. Tech Stack

| Layer | Technology | Role |
| --- | --- | --- |
| Vault UI & Markdown | **Obsidian** + plain Markdown | Human-readable lifelong knowledge base (`active/`, `tasks/`, `projects/`, `knowledge/`, `raw/`) |
| Version Control | **Git** (private repository) | Multi-machine Markdown sync, history, and local `brain snapshot` commits |
| Runtime & Packaging | **Python 3.12+** managed by **`uv`** | Reproducible per-machine virtual environment (`_tools/.venv/`) |
| MCP Server & CLI | **`mcp`**, **`typer`**, **`pydantic`**, **`pyyaml`**, **`httpx`** | Unified 8-tool MCP server (`stdio` and authenticated Streamable HTTP) + `brain` CLI |
| Tier 1 Index | **Markdown indexes + SQLite FTS5** | Fast, zero-dependency search (`_index/ACTIVE.md`, `_index/.cache/`) even when Ollama is offline |
| Tier 2 Knowledge Graph | **`graphifyy`** + pluggable LLM | Optional semantic extraction, contradiction auditing, and session rescue summaries via local **Ollama**, cloud APIs (**OpenAI-compatible / Anthropic / Gemini**), or **`none`** |

---

## 2. Prerequisites

### Required

- **Git** installed and available on `PATH`.
- **Obsidian** (desktop app) to browse and edit the vault visually.
- **Python 3.12+ via `uv`** (automatically installed by the setup script if missing).
- **Network access** during initial bootstrap to install `uv`, Python packages, and (optionally) Ollama models.

### Optional: Local LLM / Hardware Notes

Ollama is optional — you can use **local Ollama**, **any cloud LLM provider** (`openai`/OpenRouter/NVIDIA NIM/Groq/DeepSeek/LM Studio, `anthropic`, `gemini`), or **`none`** (zero-LLM Tier 1 FTS5 + raw rescue fallback mode).

| Platform / GPU | Ollama Acceleration Backend | Notes |
| --- | --- | --- |
| **Windows / Linux (AMD GPU)** | ROCm or Vulkan | Supported automatically by current Ollama releases; verify GPU offload with `ollama ps`. |
| **Windows / Linux (NVIDIA GPU)** | CUDA | Ensure up-to-date NVIDIA drivers are installed. |
| **macOS (Apple Silicon)** | Metal | Uses unified memory automatically; install via Homebrew or the official macOS app. |
| **CPU-only / No GPU** | Cloud API, smaller model, or `none` | Use `-Provider openai` (e.g. OpenRouter), `-Provider gemini`, `-Provider anthropic`, `-Model qwen3:4b`, or `-Provider none`. |

### Choosing Your LLM Provider (Local Ollama, Cloud APIs, or Zero-LLM)

All `brain rescue` and `brain lint --semantic` calls use pure `httpx` with **zero extra packages** regardless of provider.

> **Privacy note when using cloud providers:** The default `ollama` backend keeps 100% of your data on your machine. If you switch `BRAIN_LLM_PROVIDER` to a cloud provider (`openai`, `anthropic`, or `gemini`), `brain rescue` uploads redacted session transcript tails, `brain lint --semantic` uploads redacted knowledge note summaries, and `brain reindex` sends vault Markdown to that provider. Secret redaction is best-effort regex-based — stay on `ollama` or `none` if session text must never leave your machine. Remote cloud base URLs must use `https://` (cleartext `http://` with an API key is refused except on loopback hosts).

| Provider (`BRAIN_LLM_PROVIDER`) | Works With | Standard Env Key Fallbacks | Notes |
| --- | --- | --- | --- |
| `ollama` (default) | Local Ollama (`http://127.0.0.1:11434`) | none | Keeps `keep_alive: "5m"`; best for fully offline local GPU/CPU use. |
| `openai` | OpenAI, OpenRouter, NVIDIA NIM, Groq, DeepSeek, Gemini OpenAI-compat, LM Studio, vLLM, llama.cpp | `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL` | Zero extra packages for both `brain` **and** Tier 2 Graphify (`openai` SDK is already bundled with `graphifyy[ollama]`). |
| `anthropic` | Anthropic Messages API | `ANTHROPIC_API_KEY` | Pure `httpx` works out of the box for rescue/lint. Graphify native `--backend claude` requires `anthropic` installed (or use OpenRouter via `openai`). |
| `gemini` | Google Gemini REST API (`x-goog-api-key` header) | `GEMINI_API_KEY`, `GOOGLE_API_KEY` | Zero extra packages for both `brain` **and** Tier 2 Graphify (`graphifyy`'s `--backend gemini` uses the already-bundled `openai` SDK against Gemini's OpenAI-compatible endpoint). |
| `none` | Zero-LLM mode | none | Instant Tier 1 SQLite FTS5 search & raw redacted rescue fallback; `brain doctor` reports `[PASS]` and `brain reindex` skips Graphify cleanly. |

Copy-paste `.env` examples (choose one):

```env
# Local Ollama (default)
BRAIN_LLM_PROVIDER=ollama
OLLAMA_HOST=http://127.0.0.1:11434
BRAIN_OLLAMA_MODEL=qwen3:8b
BRAIN_OLLAMA_KEEP_ALIVE=5m
```

```env
# OpenAI
BRAIN_LLM_PROVIDER=openai
BRAIN_LLM_MODEL=gpt-5.4-mini
BRAIN_LLM_API_KEY=sk-...
```

```env
# OpenRouter (free & paid models via OpenAI-compatible API)
BRAIN_LLM_PROVIDER=openai
BRAIN_LLM_BASE_URL=https://openrouter.ai/api/v1
BRAIN_LLM_MODEL=openai/gpt-5.4-mini
BRAIN_LLM_API_KEY=sk-or-...
```

```env
# NVIDIA NIM / Groq / DeepSeek (swap base URL, model, and key)
BRAIN_LLM_PROVIDER=openai
BRAIN_LLM_BASE_URL=https://integrate.api.nvidia.com/v1
BRAIN_LLM_MODEL=meta/llama-3.3-70b-instruct
BRAIN_LLM_API_KEY=nvapi-...
# Groq:     https://api.groq.com/openai/v1
# DeepSeek: https://api.deepseek.com/v1
```

```env
# LM Studio / vLLM / llama.cpp (local OpenAI-compatible, no key required)
BRAIN_LLM_PROVIDER=openai
BRAIN_LLM_BASE_URL=http://127.0.0.1:1234/v1
BRAIN_LLM_MODEL=your-loaded-model
```

```env
# Anthropic (native Messages API)
BRAIN_LLM_PROVIDER=anthropic
BRAIN_LLM_MODEL=claude-haiku-5-5
BRAIN_LLM_API_KEY=sk-ant-...
```

```env
# Google Gemini (native generateContent API; key sent via header)
BRAIN_LLM_PROVIDER=gemini
BRAIN_LLM_MODEL=gemini-3.8-flash
BRAIN_LLM_API_KEY=AIza...
```

```env
# Zero-LLM mode (Tier 1 FTS5 + raw rescue fallback only)
BRAIN_LLM_PROVIDER=none
```

Bootstrap script examples (automatically skips Ollama install/pull when provider is not `ollama`):

```powershell
# Windows: OpenRouter
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Provider openai -BaseUrl https://openrouter.ai/api/v1 -Model openai/gpt-5.4-mini

# Windows: Zero-LLM mode
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Provider none
```

```bash
# macOS / Linux: Anthropic
./scripts/setup.sh --provider anthropic --model claude-haiku-5-5

# macOS / Linux: Google Gemini
./scripts/setup.sh --provider gemini --model gemini-3.8-flash

# macOS / Linux: Zero-LLM mode
./scripts/setup.sh --provider none
```

### Optional: Docker

- Only needed if connecting containerized agents such as **Hermes** over authenticated Streamable HTTP.

---

## 3. Quick Automated Setup

Both bootstrap scripts are **idempotent**, resolve the vault root dynamically from their own location, and **never overwrite an existing `.env` file**.

### Windows (PowerShell 5.1+ / PowerShell 7+)

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

Preview every step without modifying your system or `.env`:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -DryRun
```

Common Windows options:

```powershell
# Skip installing/pulling Ollama (Tier 1 FTS5 mode only)
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -SkipOllama

# Use a different Ollama model and skip agent auto-connection
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Model qwen3:4b -SkipConnect
```

### macOS

```bash
chmod +x ./scripts/setup.sh
./scripts/setup.sh
```

> On macOS, `./scripts/setup.sh` uses `brew install ollama` when Homebrew is installed, or prints a link to the official Ollama macOS installer if Homebrew is unavailable.

### Linux

```bash
chmod +x ./scripts/setup.sh
./scripts/setup.sh
```

> On Linux, `./scripts/setup.sh` uses the official Ollama install script (`https://ollama.com/install.sh`).

### Setup Script Flags Reference

| Windows (`setup.ps1`) | macOS / Linux (`setup.sh`) | Behavior |
| --- | --- | --- |
| `-Provider <name>` | `--provider <name>` | LLM provider written to `BRAIN_LLM_PROVIDER`: `ollama`, `openai`, `anthropic`, `gemini`, or `none` (default: `ollama`). Automatically skips Ollama when not `ollama`. |
| `-BaseUrl <url>` | `--base-url <url>` | Optional custom API base URL written to `BRAIN_LLM_BASE_URL` when creating `.env` (for OpenRouter, NVIDIA NIM, Groq, DeepSeek, LM Studio, vLLM, etc.). |
| `-SkipOllama` | `--skip-ollama` | Skip Ollama installation and `ollama pull`. |
| `-SkipConnect` | `--skip-connect` | Skip `brain connect --auto` and `brain connect hermes`. |
| `-Model <name>` | `--model <name>` | Target model written to `BRAIN_OLLAMA_MODEL` (for `ollama`) or `BRAIN_LLM_MODEL` (for cloud providers) when creating `.env`. Defaults to `qwen3:8b` for `ollama`; for non-`ollama` providers, omitting this leaves `BRAIN_LLM_MODEL` blank so `config.py` defaults apply (`gpt-5.4-mini`, `claude-haiku-5-5`, `gemini-3.8-flash`). |
| `-DryRun` | `--dry-run` | Print planned actions (and run connector `--dry-run` previews if available) with zero mutations. |
| `Get-Help .\scripts\setup.ps1` | `-h` / `--help` | Show usage and flags. |

---

## 4. Manual Step-by-Step Procedure

If you prefer executing each step manually (the exact same 7 steps performed by `setup.ps1` and `setup.sh`):

1. **Verify `git` and install `uv`:**
   - Windows:
     ```powershell
     winget install --id=astral-sh.uv -e --source winget --accept-source-agreements --accept-package-agreements
     ```
   - macOS / Linux:
     ```bash
     curl -LsSf https://astral.sh/uv/install.sh | sh
     export PATH="$HOME/.local/bin:$PATH"
     ```
2. **Install Python 3.12 and sync dependencies:**
   ```bash
   cd _tools
   uv python install 3.12
   uv sync
   cd ..
   ```
3. **Create `.env` (only if it does not already exist):**
   - Copy `.env.example` to `.env` (UTF-8 **without BOM**).
   - Generate a random 32-byte hex `BRAIN_HTTP_TOKEN`:
     - macOS / Linux: `openssl rand -hex 32`
     - Cross-platform Python: `uv run --directory _tools python -c "import secrets; print(secrets.token_hex(32))"`
   - Set `BRAIN_OLLAMA_MODEL=qwen3:8b` (or your chosen model).
4. **Install Ollama and pull your model (optional):**
   - Windows: `winget install --id=Ollama.Ollama -e --source winget --accept-source-agreements --accept-package-agreements`
   - macOS: `brew install ollama` (or download from https://ollama.com/download/mac)
   - Linux: `curl -fsSL https://ollama.com/install.sh | sh`
   - Start Ollama if not running, then: `ollama pull qwen3:8b`
5. **Rebuild Tier 1 and Tier 2 indexes:**
   ```bash
   uv run --directory _tools brain reindex
   ```
6. **Connect installed AI agents and refresh Hermes snippets:**
   ```bash
   uv run --directory _tools brain connect --auto
   uv run --directory _tools brain connect hermes
   ```
7. **Verify the installation and open in Obsidian:**
   ```bash
   uv run --directory _tools brain doctor
   ```
   Then launch **Obsidian** → **Open folder as vault** → select this repository root.

---

## 5. Machine Migration & Multi-Machine Git Workflow

Moving your memory wiki to a new laptop, desktop, or OS takes four steps:

1. **Clone your private repository** anywhere on the new machine (no fixed directory path required):
   ```bash
   git clone <your-private-repo-url> ai-memory-wiki
   cd ai-memory-wiki
   ```
2. **Run the bootstrap script** for that OS (`.\scripts\setup.ps1` on Windows or `./scripts/setup.sh` on macOS/Linux).
3. **Open the cloned folder in Obsidian** (**Open folder as vault**).
4. **Sync daily using Git:**
   ```bash
   # Pull latest notes from another machine
   git pull --rebase

   # Snapshot local vault Markdown/schema/index updates (commits locally; never pushes automatically)
   uv run --directory _tools brain snapshot

   # Push when you are ready
   git push
   ```

### Template Mode vs. Private Sync Mode (`.gitignore`)

By default, `.gitignore` is configured in **Template Mode**: personal memory notes (`active/`, `tasks/`, `projects/`, `knowledge/`, `raw/`), generated indexes (`_index/*.md`, `_index/graphify-out/*`), and per-machine connector snippets (`_schema/connectors/hermes/*`) are **gitignored** while keeping `.gitkeep` placeholders tracked. That lets you safely host this repository on GitHub as a clean, reusable setup template for any new machine without leaking personal notes.

If you want to **sync your personal Markdown memory across machines** using a **private** Git repository, simply remove or comment out the `# Personal memory & per-machine generated files (Template Mode)` block in `.gitignore` on your private fork and use `brain snapshot` + `git push`.

### Files Always Regenerated Per Machine

The following files are always excluded from Git so every machine stays clean, portable, and secret-free:

- **`.env`**: Stores machine-specific settings and your local `BRAIN_HTTP_TOKEN` secret. Regenerated fresh on each machine by the setup script.
- **`_tools/.venv/`**: OS- and CPU-specific Python virtual environment. Rebuilt cleanly via `uv sync`.
- **`_index/.cache/`**: Local SQLite FTS5 cache. Rebuilt instantaneously from Markdown via `brain reindex`.
- **`_index/graphify-out/`**: Generated Graphify outputs (`graph.json`, `graph.html`, `GRAPH_REPORT.md`, caches), rebuilt locally with `brain reindex`.
- **`.obsidian/workspace*.json`, `appearance.json`, `core-plugins.json`, `.obsidian/cache`**: Volatile per-machine Obsidian UI state.

---

## 6. Adding Future AI Agents & Dockerized Hermes

### Adding a New Agent (Zero Python Changes)

All agent integrations are declaratively defined in `_schema/agents.yaml`. Adding a future AI agent requires only **~10 lines of YAML** and **zero Python code changes**:

```yaml
my-future-agent:
  display_name: My Future Agent
  detect_paths:
    - "~/.my-agent"
  mcp_config: "~/.my-agent/mcp.json"
  mcp_format: json_mcpServers   # also supports jsonc_mcp, yaml_mcp_servers, toml_mcp
  transport: stdio              # or http
  skill_path: "~/.my-agent/skills/ai-brain/SKILL.md"
  instruction_file: "~/.my-agent/AGENTS.md"
```

Supported path tokens work across Windows, macOS, and Linux:
- `~` → user home directory
- `$XDG_CONFIG_HOME` → `XDG_CONFIG_HOME` environment variable, falling back to `~/.config`

Once added to `_schema/agents.yaml`, connect it with:

```bash
# Connect just the new agent
uv run --directory _tools brain connect my-future-agent

# Or auto-detect and connect all installed agents
uv run --directory _tools brain connect --auto

# Preview copy-pasteable JSON/YAML/TOML snippets for an unregistered tool
uv run --directory _tools brain connect generic
```

### Connecting Dockerized Hermes (Authenticated Streamable HTTP)

1. Refresh the Hermes snippet and skill inside `_schema/connectors/hermes/`:
   ```bash
   uv run --directory _tools brain connect hermes
   ```
2. Verify `BRAIN_HTTP_TOKEN` is set in `.env` (non-loopback HTTP binding refuses to start without a token).
3. Start the Streamable HTTP MCP server bound for the Docker bridge:
   ```bash
   uv run --directory _tools brain serve --host 0.0.0.0 --allow-docker-bridge
   ```
   > Security note: prefer binding to the specific Docker bridge interface IP when practical, and keep `BRAIN_HTTP_TOKEN` private.
4. Copy the generated snippet from `_schema/connectors/hermes/config-snippet.yaml` into your Hermes configuration, and copy `_schema/connectors/hermes/SKILL.md` into Hermes's skills directory.
5. **Linux Docker note:** Docker Desktop on Windows and macOS provides `host.docker.internal` automatically. On **Linux Docker Engine**, add this to your container's `docker-compose.yml`:
   ```yaml
   extra_hosts:
     - "host.docker.internal:host-gateway"
   ```
   (Or pass `--add-host=host.docker.internal:host-gateway` to `docker run`.)

---

## 7. Daily Commands & Maintenance

Run commands via `uv run --directory _tools brain <command>` (or activate `_tools/.venv`):

| Command | Purpose |
| --- | --- |
| `brain doctor` | Full portable self-check (`uv`, Python 3.12+, vault paths, `.env`, Ollama, Graphify, agents, live stdio MCP probe). |
| `brain status` | Show active tasks, Ollama availability, Graphify build status, and agent connection status. |
| `brain rescue` | Rescue an interrupted agent session (`auto`, `claude`, `antigravity`, `kilocode`) into `active/`. Add `--dry-run` to preview. |
| `brain lint --semantic` | Audit broken links, orphans, stale tasks, and (if Ollama is running) semantic contradictions. Add `--write-report` to update `_index/LINT_REPORT.md`. |
| `brain reindex` | Rebuild Tier 1 Markdown/SQLite FTS5 indexes and run Tier 2 Graphify extraction (`--force` for full rebuild). |
| `brain snapshot` | Stage vault Markdown, schema, and summary index files and commit locally (never pushes). Pass `-m "..."` for a custom message. |
| `brain --version` | Print the installed `brain-wiki` package version. |

### Updating an Existing Installation

To upgrade to a new version smoothly without overwriting `.env` or personal vault notes, run the cross-platform update script from your cloned repository root (click **Watch → Custom → Releases** on GitHub to get notified when new versions ship):

```powershell
# Windows (PowerShell) — upgrade to latest compatible release within current major version
powershell -ExecutionPolicy Bypass -File .\scripts\update.ps1

# Preview without making changes, or target a specific release version (or rollback)
powershell -ExecutionPolicy Bypass -File .\scripts\update.ps1 -DryRun
powershell -ExecutionPolicy Bypass -File .\scripts\update.ps1 -Ref v1.1.0
```

```bash
# macOS & Linux — upgrade to latest compatible release within current major version
./scripts/update.sh

# Preview without making changes, or target a specific release version (or rollback)
./scripts/update.sh --dry-run
./scripts/update.sh --ref v1.1.0
```

What the updater does automatically:
1. Refuses to overwrite uncommitted tracked changes (untracked personal notes and `.env` are untouched; if Obsidian locally edited `.obsidian/app.json` or `.obsidian/graph.json`, it prints the exact command to clear or stash them).
2. Refuses to detach to a release tag if `HEAD` has unpushed local commits (for example, Private Sync Mode `brain snapshot` commits) so committed personal notes are never hidden.
3. Fetches tags (`git fetch --tags origin`) and upgrades to the latest stable `vX.Y.Z` release tag within your current major version via `git switch --detach <tag>` (detached HEAD is the normal steady state for tagged installs). If a newer breaking major release exists (e.g., `v2.0.0`), it prints a warning and requires explicit `--ref v2.0.0` / `-Ref v2.0.0`. Explicit `--ref <tag>` supports major upgrades, prereleases, and rollbacks; explicit `--ref main` / `-Ref main` tracks the development branch for contributors.
4. Verifies `_tools/.venv` directly against `_tools/uv.lock` (`uv sync --locked --check`) and runs `uv sync --locked` whenever the environment is missing or outdated — even after a manual checkout or previously failed sync (on Windows, it stops running vault-scoped `brain-mcp` processes first and prints which agent host(s) were affected).
5. Idempotently refreshes `brain connect --auto` and `brain connect hermes` unless `--skip-connect` / `-SkipConnect` is passed (all generated MCP/hook commands pass `--no-sync` and launch `python -m brain_wiki.mcp_server` so running agents do not race on `.venv` locks).
6. Runs `brain doctor` and reminds you to restart/reload open AI agents.

### Verifying Everything Is Running (Wiki, MCP, LLM & Agents)

1. **One-command full health check (recommended):**
   ```bash
   uv run --directory _tools brain doctor
   uv run --directory _tools brain status
   ```
   `brain doctor` verifies all 8 components in one run (`uv`, Python 3.12+, vault structure, `.env`, active LLM provider, Graphify index, connected agents, and a live `stdio` MCP handshake checking all 8 tools).

2. **Wiki (Obsidian):**
   - Open **Obsidian** → **Open folder as vault** → select your cloned `ai-memory-wiki` directory.
   - Open **Graph View** (`Ctrl+G` on Windows/Linux, `Cmd+G` on macOS) to confirm your color-coded folders (`active/`, `tasks/`, `projects/`, `knowledge/`, `raw/`) appear cleanly.

3. **LLM Backend (Local Ollama or Cloud Provider):**
   - **If using local Ollama (`BRAIN_LLM_PROVIDER=ollama`):**
     ```powershell
     # Windows (PowerShell)
     Invoke-RestMethod http://127.0.0.1:11434/api/tags
     ollama list
     ollama ps
     ```
     ```bash
     # macOS / Linux
     curl -s http://127.0.0.1:11434/api/tags
     ollama list
     ollama ps
     ```
     > Note: By default `BRAIN_OLLAMA_KEEP_ALIVE=5m` unloads the model from VRAM after 5 minutes idle, so an empty `ollama ps` when idle is **normal and expected**.
   - **If using a cloud provider (`openai`, `anthropic`, `gemini`) or `none`:**
     - Run `uv run --directory _tools brain doctor` and confirm the `llm` line shows `[PASS]` (API keys are never printed).

4. **MCP Server (Stdio vs. Streamable HTTP):**
   - **Local agents (`stdio`):** Claude Code, Antigravity, and Kilo Code spawn `brain-mcp --transport stdio` **on demand** per session—there is no permanent background `brain-mcp` process in Task Manager / `ps`. Restart each agent once after `brain connect`, then verify:
     - **Claude Code:** Run `/mcp` inside Claude Code (confirm `ai-brain` is listed and connected) or ask *"Call `brain_list_active`"*.
     - **Antigravity (desktop app):** Open **Plugins** *(or **Customizations** in earlier 2.x layouts)* in the left sidebar → **Installed** → **MCP Servers** (if hidden, open **Settings → General → Interface Layout** and switch to **Software Engineering**). You can also type `@` in chat to see connected MCP servers/tools, or ask *"Call `brain_list_active` from `ai-brain`"*.
     - **Kilo Code:** Start a new session and ask *"Call `brain_list_active` from `ai-brain`"* (or check `~/.config/kilo/kilo.jsonc` under `"mcp"`).
   - **Dockerized Hermes (optional Streamable HTTP):** Only runs while `brain serve --host 0.0.0.0 --allow-docker-bridge` is running. Verify port `8765` is listening:
     ```powershell
     # Windows
     Test-NetConnection 127.0.0.1 -Port 8765
     ```
     ```bash
     # macOS / Linux
     nc -zv 127.0.0.1 8765
     ```

---

## 8. Troubleshooting & Uninstall

### Common Issues

- **Windows `winget` certificate error (`0x8a15005e`)**: Always pass `--source winget` (as `scripts/setup.ps1` does) to bypass the `msstore` source. Example:
  ```powershell
  winget install --id=astral-sh.uv -e --source winget --accept-source-agreements --accept-package-agreements
  ```
- **Offline Ollama / model missing**: `brain reindex`, `brain rescue`, and `brain doctor` keep working in Tier 1 FTS5 + raw-fallback mode when Ollama is offline. Start Ollama (launch the desktop app or run `ollama serve`), run `ollama pull qwen3:8b`, and re-run `brain reindex`.
- **`brain` or `uv` not found right after install**: Open a new terminal so the updated `PATH` loads (`%LOCALAPPDATA%\Microsoft\WinGet\Links` / `%USERPROFILE%\.local\bin` on Windows; `$HOME/.local/bin` on macOS/Linux).
- **`.env` parsing errors on Windows**: `.env` must be saved as **UTF-8 without BOM**. `scripts/setup.ps1` writes it without BOM automatically; if you edit it manually in PowerShell 5.1, avoid `Set-Content -Encoding UTF8` (which adds a BOM).
- **Shell script line endings (`\r` errors on Linux/macOS)**: `.gitattributes` enforces `*.sh text eol=lf` so Windows Git checkouts preserve LF line endings for `scripts/setup.sh`.
- **Docker container cannot reach `host.docker.internal:8765`**: Confirm `brain serve --host 0.0.0.0 --allow-docker-bridge` is running, verify firewall rules allow port `8765` from the Docker bridge, and on Linux add `extra_hosts: ["host.docker.internal:host-gateway"]`.

### Disconnecting Agents & Restoring Backups

To cleanly remove `ai-brain` MCP entries, skills, managed pointer blocks, and lifecycle hooks from every registered agent:

```bash
# Preview removals first
uv run --directory _tools brain disconnect --all --dry-run

# Disconnect all registered agents
uv run --directory _tools brain disconnect --all
```

Before modifying any existing agent configuration file, `brain connect` saves a timestamped backup next to the original file using the pattern `<filename>.bak.<YYYYMMDD-HHMMSS>`. To manually restore a backup:

```bash
# Replace <config> and <timestamp> with the actual backup filename
cp ~/.claude.json.bak.<timestamp> ~/.claude.json
```

(On Windows, use `Copy-Item` in PowerShell or restore the `.bak.*` file in File Explorer.) To completely uninstall `ai-memory-wiki`, disconnect all agents, stop any running `brain serve` process, and remove the cloned repository folder (and optionally delete the pulled Ollama model with `ollama rm qwen3:8b`).
