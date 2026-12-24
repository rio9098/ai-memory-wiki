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
| Tier 2 Knowledge Graph | **`graphifyy`** + local **Ollama** | Optional semantic extraction, contradiction auditing, and session rescue summaries |

---

## 2. Prerequisites

### Required

- **Git** installed and available on `PATH`.
- **Obsidian** (desktop app) to browse and edit the vault visually.
- **Python 3.12+ via `uv`** (automatically installed by the setup script if missing).
- **Network access** during initial bootstrap to install `uv`, Python packages, and (optionally) Ollama models.

### Optional: Local LLM / Hardware Notes

Ollama is optional — if Ollama is skipped, offline, or the model is not pulled yet, `brain` seamlessly runs in **Tier 1 FTS5 + raw rescue fallback mode**.

| Platform / GPU | Ollama Acceleration Backend | Notes |
| --- | --- | --- |
| **Windows / Linux (AMD GPU)** | ROCm or Vulkan | Supported automatically by current Ollama releases; verify GPU offload with `ollama ps`. |
| **Windows / Linux (NVIDIA GPU)** | CUDA | Ensure up-to-date NVIDIA drivers are installed. |
| **macOS (Apple Silicon)** | Metal | Uses unified memory automatically; install via Homebrew or the official macOS app. |
| **CPU-only / No GPU** | CPU fallback or skip | Use a smaller model (e.g., `-Model qwen3:4b` / `--model qwen3:4b`) or pass `-SkipOllama` / `--skip-ollama`. |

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
| `-SkipOllama` | `--skip-ollama` | Skip Ollama installation and `ollama pull`. |
| `-SkipConnect` | `--skip-connect` | Skip `brain connect --auto` and `brain connect hermes`. |
| `-Model <name>` | `--model <name>` | Target Ollama model written to `BRAIN_OLLAMA_MODEL` when creating `.env` (default: `qwen3:8b`). |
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
