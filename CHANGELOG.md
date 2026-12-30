# Changelog

All notable changes to `ai-memory-wiki` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). See [RELEASING.md](RELEASING.md) for version bump rules and the release checklist.

## [Unreleased]

## [1.1.0] - 2026-12-30

### Added
- The `anthropic` package is installed with the wiki, so `brain reindex` works with `BRAIN_LLM_PROVIDER=anthropic`.
- `BRAIN_LLM_TOKEN_BUDGET` sets how many tokens of notes go into each graph request.

### Changed
- An `openai` provider pointing at this computer (LM Studio, vLLM, llama.cpp) now gets 6,000-token chunks and one request at a time, as Ollama does.

### Fixed
- `brain reindex` with Ollama no longer fails on local models: Graphify requests are limited to 6,000-token chunks and model thinking is turned off (to override, set `GRAPHIFY_DISABLE_THINKING` in the shell environment; `.env` is not read for it). Requests also use Ollama's JSON mode, so a half-written reply no longer drops its notes. The rebuild time limit is now 30 minutes (was 10).

## [1.0.0] - 2026-12-26

### Added
- **Cross-platform Obsidian + Graphify + MCP vault template** (`active/`, `tasks/`, `projects/`, `knowledge/`, immutable `raw/`, `_schema/`, `_tools/`) working on Windows, macOS, and Linux with zero hardcoded paths.
- **Unified 8-tool MCP server (`brain-mcp`) & CLI (`brain`)**: `stdio` transport for local agents (Claude Code, Antigravity, Kilo Code) and bearer-authenticated Streamable HTTP (`brain serve`) for Dockerized Hermes, backed by Tier 1 SQLite FTS5 + `[[wikilink]]` search and optional Tier 2 Graphify semantic graphs.
- **Pluggable LLM providers & zero-LLM mode**: local Ollama (`keep_alive: "5m"`), OpenAI-compatible APIs (OpenAI, OpenRouter, NVIDIA NIM, Groq, DeepSeek, LM Studio, vLLM), Anthropic, Google Gemini, or `none` (zero-LLM Tier 1 FTS5 + raw rescue fallback).
- **Declarative agent connectors (`_schema/agents.yaml`)**: auto-detects and connects agents with timestamped config backups, lifecycle hooks, and clean `brain disconnect --all`.
- **Security hardening & cross-platform CI**: vault path allowlist, HTTPS enforcement for non-loopback cloud API keys, cross-process locking, atomic connector writes, regex secret redaction, prompt-injection fencing, and 3-OS GitHub Actions CI (`ubuntu-latest`, `macos-latest`, `windows-latest`).
- **Version-first cross-platform setup & update scripts** (`scripts/setup.{ps1,sh}`, `scripts/update.{ps1,sh}`): safe detached-HEAD release upgrades, same-major auto-updates with breaking-major notices, unpushed local-commit protection for Private Sync Mode / `brain snapshot`, Windows MCP lock avoidance, and idempotent `uv sync --locked` + `brain doctor` verification.
- **Tag-driven GitHub Release pipeline** (`.github/workflows/release.yml`, `scripts/verify_release.py`, `RELEASING.md`): validates tag/version/`uv.lock`/`CHANGELOG.md`/branch ancestry and gates GitHub Release publishing on the 3-OS pytest suite.
