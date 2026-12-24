"""Companion Typer CLI for ai-memory-wiki (``brain``)."""

from __future__ import annotations

import importlib.metadata
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, Optional, cast

import typer

from brain_wiki import mcp_server
from brain_wiki.config import BrainConfig
from brain_wiki.connectors import AgentConnectorManager
from brain_wiki.graphify_bridge import GraphifyBridge
from brain_wiki.hooks import HookEvent, handle_hook
from brain_wiki.indexer import Tier1Indexer
from brain_wiki.linter import VaultLinter
from brain_wiki.llm_client import LLMClient, create_llm_client
from brain_wiki.rescue import RescuePipeline, default_adapters
from brain_wiki.vault import VaultStore

app = typer.Typer(
    name="brain",
    help="Companion CLI for the lifelong AI memory wiki.",
    no_args_is_help=True,
)


def _package_version() -> str:
    try:
        return importlib.metadata.version("brain-wiki")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0+unknown"


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"brain-wiki {_package_version()}")
        raise typer.Exit()


@app.callback()
def _main_callback(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show the installed brain-wiki version and exit.",
        ),
    ] = False,
) -> None:
    """Companion CLI for the lifelong AI memory wiki."""

_EXPECTED_VAULT_PATHS: tuple[str, ...] = (
    "active",
    "tasks",
    "projects",
    "knowledge",
    "raw",
    "_index",
    "_schema/agents.yaml",
    "_schema/BRAIN_PROTOCOL.md",
)
_SNAPSHOT_CANDIDATES: tuple[str, ...] = (
    "active",
    "tasks",
    "projects",
    "knowledge",
    "raw",
    "_schema",
    "_index/ACTIVE.md",
    "_index/RECENT_TASKS.md",
    "_index/PROJECTS.md",
    "_index/LINT_REPORT.md",
    "_index/graphify-out/GRAPH_REPORT.md",
)
_EXPECTED_MCP_TOOLS: frozenset[str] = frozenset(
    {
        "brain_resume",
        "brain_start_task",
        "brain_checkpoint",
        "brain_complete_task",
        "brain_query",
        "brain_get_note",
        "brain_save_knowledge",
        "brain_list_active",
    }
)
_VALID_HOOK_EVENTS: frozenset[str] = frozenset(
    {
        "claude-session-start",
        "claude-rescue",
        "antigravity-session-start",
        "antigravity-stop",
    }
)


def _load_config(vault: Path | None = None) -> BrainConfig:
    return BrainConfig.from_env(vault_override=vault)


def _build_llm(config: BrainConfig) -> LLMClient:
    return create_llm_client(config)


def _format_mtime(path: Path) -> str:
    dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).replace(microsecond=0)
    return dt.isoformat().replace("+00:00", "Z")


def _probe_stdio_mcp(config: BrainConfig, timeout_s: float = 15.0) -> tuple[bool, str]:
    """Perform a live stdio JSON-RPC handshake and verify all 8 MCP tools are registered."""
    cmd = [
        sys.executable,
        "-m",
        "brain_wiki.mcp_server",
        "--transport",
        "stdio",
        "--vault",
        str(config.vault_path),
    ]
    env = os.environ.copy()
    env["BRAIN_VAULT_PATH"] = str(config.vault_path)

    proc: subprocess.Popen[str] | None = None
    lines: queue.Queue[str | None] = queue.Queue()

    def _reader() -> None:
        assert proc is not None and proc.stdout is not None
        try:
            for line in proc.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    def _read_response(expected_id: int) -> dict[str, Any]:
        while True:
            try:
                raw = lines.get(timeout=timeout_s)
            except queue.Empty as exc:
                raise TimeoutError(f"Timed out waiting for MCP response id={expected_id}") from exc
            if raw is None:
                raise RuntimeError("MCP stdio server exited before responding")
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and payload.get("id") == expected_id:
                return payload

    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            shell=False,
        )
        reader = threading.Thread(target=_reader, daemon=True)
        reader.start()

        assert proc.stdin is not None
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "brain-doctor", "version": "0.1.0"},
            },
        }
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.flush()
        init_resp = _read_response(1)
        if "result" not in init_resp:
            return False, f"initialize failed: {init_resp}"

        notif = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        proc.stdin.write(json.dumps(notif) + "\n")
        proc.stdin.flush()

        list_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        proc.stdin.write(json.dumps(list_req) + "\n")
        proc.stdin.flush()
        list_resp = _read_response(2)
        tools = list_resp.get("result", {}).get("tools", [])
        names = {t.get("name") for t in tools if isinstance(t, dict)}
        missing = sorted(_EXPECTED_MCP_TOOLS - names)
        if missing:
            return False, f"missing MCP tools: {', '.join(missing)}"
        return True, f"{len(names)} tools registered"
    except Exception as exc:
        return False, str(exc)
    finally:
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait(timeout=3)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass


def _print_connector_actions(result: dict[str, object]) -> None:
    if result.get("agent") == "generic":
        typer.echo(f"Protocol: {result['protocol_path']}")
        typer.echo("\nJSON (mcpServers):")
        typer.echo(str(result["json_snippet"]))
        typer.echo("\nYAML (mcp_servers HTTP):")
        typer.echo(str(result["yaml_snippet"]))
        typer.echo("\nTOML (mcp_servers):")
        typer.echo(str(result["toml_snippet"]))
        return

    if result.get("agent") in {"auto", "all"}:
        results = result.get("results", {})
        if isinstance(results, dict):
            if not results:
                typer.echo("No matching agents found.")
                return
            for name, sub in results.items():
                typer.echo(f"[{name}]")
                if isinstance(sub, dict):
                    _print_connector_actions(sub)
        return

    actions = result.get("actions", [])
    if not isinstance(actions, list) or not actions:
        typer.echo(f"{result.get('agent')}: no changes needed.")
        return

    for item in actions:
        if not isinstance(item, dict):
            continue
        backup = f" (backup: {item['backup']})" if "backup" in item else ""
        typer.echo(f"  {item.get('action')}: [{item.get('kind')}] {item.get('path')}{backup}")


@app.command()
def status(
    vault: Annotated[Optional[Path], typer.Option("--vault", help="Override vault root path.")] = None,
) -> None:
    """Show active tasks, LLM provider status, Graphify index, and connected agents."""
    config = _load_config(vault)
    store = VaultStore(config.vault_path)
    llm = _build_llm(config)
    connectors = AgentConnectorManager(config)

    typer.echo(f"Vault: {config.vault_path}")

    active = store.list_active()
    typer.echo(f"\nActive tasks ({len(active)}):")
    if not active:
        typer.echo("  (none)")
    for note in active:
        fm = note.frontmatter
        typer.echo(f"  - [{fm.status}] {fm.id} — {fm.title}")

    if config.llm_provider == "ollama":
        ollama_up = llm.is_available()
        model_ok = llm.model_installed() if ollama_up else False
        if ollama_up and model_ok:
            ollama_state = f"reachable ({llm.model} installed, keep_alive={config.ollama_keep_alive})"
        elif ollama_up:
            ollama_state = f"reachable ({llm.model} missing)"
        else:
            ollama_state = f"offline (fallback mode active; host={config.ollama_host})"
        typer.echo(f"\nOllama: {ollama_state}")
    else:
        _, llm_detail = llm.status_summary()
        typer.echo(f"\nLLM ({llm.provider}): {llm_detail}")

    graph_path = config.vault_path / "_index" / "graphify-out" / "graph.json"
    dirty_marker = config.vault_path / "_index" / ".cache" / "graphify.dirty"
    if graph_path.is_file():
        dirty_label = " [dirty]" if dirty_marker.is_file() else ""
        typer.echo(f"Graphify: built {_format_mtime(graph_path)}{dirty_label}")
    else:
        typer.echo("Graphify: not built yet (Tier 1 search active)")

    typer.echo("\nAgents:")
    for name, info in connectors.status().items():
        typer.echo(
            f"  - {name}: installed={'yes' if info['installed'] else 'no'}, "
            f"mcp={'yes' if info['mcp_connected'] else 'no'}, "
            f"hooks={'yes' if info['hooks_connected'] else 'no'}"
        )


@app.command()
def doctor(
    vault: Annotated[Optional[Path], typer.Option("--vault", help="Override vault root path.")] = None,
) -> None:
    """Run a portable full-environment self-check."""
    config = _load_config(vault)
    has_failure = False

    def _emit(level: Literal["PASS", "WARN", "FAIL"], label: str, detail: str) -> None:
        nonlocal has_failure
        if level == "FAIL":
            has_failure = True
        typer.echo(f"[{level}] {label}: {detail}")

    uv_bin = shutil.which("uv")
    if uv_bin:
        _emit("PASS", "uv", uv_bin)
    else:
        _emit("WARN", "uv", "not found on PATH (using active Python executable fallback)")

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 12):
        _emit("PASS", "python", py_ver)
    else:
        _emit("FAIL", "python", f"{py_ver} (requires >=3.12)")

    missing = [rel for rel in _EXPECTED_VAULT_PATHS if not (config.vault_path / rel).exists()]
    if not missing:
        _emit("PASS", "vault", str(config.vault_path))
    else:
        _emit("FAIL", "vault", f"missing required paths: {', '.join(missing)}")

    env_path = config.vault_path / ".env"
    if env_path.is_file():
        token_note = "BRAIN_HTTP_TOKEN set" if config.http_token else "BRAIN_HTTP_TOKEN unset"
        _emit("PASS", "dotenv", f"{env_path} ({token_note})")
    else:
        _emit("WARN", "dotenv", f"{env_path} not found (defaults active; HTTP auth disabled)")

    llm = _build_llm(config)
    llm_level, llm_detail = llm.status_summary()
    llm_label = "ollama" if llm.provider == "ollama" else "llm"
    _emit(llm_level, llm_label, llm_detail)

    graph_path = config.vault_path / "_index" / "graphify-out" / "graph.json"
    if graph_path.is_file():
        try:
            data = json.loads(graph_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("nodes"), list):
                dirty = (config.vault_path / "_index" / ".cache" / "graphify.dirty").is_file()
                suffix = " (dirty)" if dirty else ""
                _emit("PASS", "graphify", f"{len(data['nodes'])} nodes, built {_format_mtime(graph_path)}{suffix}")
            else:
                _emit("WARN", "graphify", "graph.json exists but has unexpected schema")
        except (ValueError, OSError) as exc:
            _emit("WARN", "graphify", f"graph.json unreadable: {exc}")
    else:
        _emit("WARN", "graphify", "not built yet (run `brain reindex` when your LLM provider is ready)")

    try:
        statuses = AgentConnectorManager(config).status()
        installed = [name for name, info in statuses.items() if info["installed"]]
        connected = [name for name, info in statuses.items() if info["mcp_connected"]]
        if installed:
            _emit("PASS", "agents", f"installed={','.join(installed)} connected={','.join(connected) or 'none'}")
        else:
            _emit("WARN", "agents", "no registered agents detected on this machine")
    except Exception as exc:
        _emit("WARN", "agents", f"could not inspect agents.yaml: {exc}")

    mcp_ok, mcp_detail = _probe_stdio_mcp(config)
    _emit("PASS" if mcp_ok else "FAIL", "mcp-stdio", mcp_detail)

    if has_failure:
        raise typer.Exit(code=1)


@app.command()
def rescue(
    agent: Annotated[str, typer.Argument(help="auto | claude | antigravity | kilocode")] = "auto",
    project: Annotated[Optional[str], typer.Option("--project", help="Filter session by project hint.")] = None,
    transcript: Annotated[
        Optional[Path], typer.Option("--transcript", help="Explicit transcript file path.")
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview without writing to active/.")] = False,
    vault: Annotated[Optional[Path], typer.Option("--vault", help="Override vault root path.")] = None,
) -> None:
    """Rescue an interrupted agent session into an active handoff-ready note."""
    config = _load_config(vault)
    store = VaultStore(config.vault_path)
    indexer = Tier1Indexer(store)
    llm = _build_llm(config)
    pipeline = RescuePipeline(store, indexer, llm, default_adapters())
    try:
        result = pipeline.rescue(
            agent=agent,
            project=project,
            transcript_path=transcript,
            dry_run=dry_run,
        )
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if result["status"] == "not_found":
        typer.echo("No matching session found to rescue.")
        raise typer.Exit(code=1)

    prefix = "[dry-run] " if dry_run else ""
    typer.echo(
        f"{prefix}Rescued {result['agent']} session -> {result['note_id']} "
        f"(mode={result['mode']}, redactions={result['redactions_count']})"
    )
    typer.echo(f"Path: {result['note_path']}")
    if result["summary_preview"]:
        typer.echo(f"Preview: {result['summary_preview']}")


@app.command()
def lint(
    semantic: Annotated[
        bool, typer.Option("--semantic", help="Run optional LLM contradiction audit.")
    ] = False,
    stale_days: Annotated[
        int, typer.Option("--stale-days", help="Days before an active task is flagged stale.")
    ] = 7,
    write_report: Annotated[
        bool, typer.Option("--write-report", help="Write report to _index/LINT_REPORT.md.")
    ] = False,
    vault: Annotated[Optional[Path], typer.Option("--vault", help="Override vault root path.")] = None,
) -> None:
    """Audit the vault for broken links, orphans, stale tasks, and optional contradictions."""
    config = _load_config(vault)
    store = VaultStore(config.vault_path)
    llm = _build_llm(config) if semantic else None
    report = VaultLinter(store, ollama=llm).lint(
        stale_days=stale_days,
        semantic=semantic,
        write_report=write_report,
    )
    typer.echo(
        f"Checked {report.checked_notes} notes "
        f"(semantic={'yes' if report.semantic_checked else 'no'}, issues={len(report.issues)})."
    )
    for issue in report.issues:
        typer.echo(f"  [{issue.severity.upper()}] [{issue.code}] {issue.path} — {issue.message}")
    if write_report:
        typer.echo(f"Report written: {config.vault_path / '_index' / 'LINT_REPORT.md'}")
    if any(issue.severity == "error" for issue in report.issues):
        raise typer.Exit(code=1)


@app.command()
def hook(
    event: Annotated[str, typer.Argument(help="Hook event name.")],
    vault: Annotated[Optional[Path], typer.Option("--vault", help="Override vault root path.")] = None,
) -> None:
    """Fail-open stdin/stdout dispatcher for Claude Code and Antigravity hooks."""
    try:
        stdin_buffer = getattr(sys.stdin, "buffer", None)
        if stdin_buffer is not None:
            raw_stdin = stdin_buffer.read().decode("utf-8", errors="replace")
        else:
            raw_stdin = sys.stdin.read()
        parsed = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(parsed, dict) or event not in _VALID_HOOK_EVENTS:
            typer.echo("{}")
            return
        config = _load_config(vault)
        result = handle_hook(cast(HookEvent, event), parsed, config)
        typer.echo(json.dumps(result))
    except Exception:
        typer.echo("{}")


@app.command()
def reindex(
    force: Annotated[bool, typer.Option("--force", help="Force full Tier 2 Graphify extraction.")] = False,
    vault: Annotated[Optional[Path], typer.Option("--vault", help="Override vault root path.")] = None,
) -> None:
    """Rebuild Tier 1 Markdown/SQLite indexes and run Tier 2 Graphify extraction."""
    config = _load_config(vault)
    store = VaultStore(config.vault_path)
    indexer = Tier1Indexer(store)
    indexer.rebuild_markdown_indexes()
    note_count = indexer.sync_cache()
    typer.echo(f"Tier 1 index rebuilt ({note_count} notes).")

    llm = _build_llm(config)
    result = GraphifyBridge(config, llm).reindex(force=force)
    status_val = result.get("status")
    if status_val == "ok":
        typer.echo(f"Tier 2 Graphify rebuilt ({result.get('nodes')} nodes, {result.get('edges')} edges).")
        warnings = result.get("warnings")
        if isinstance(warnings, list):
            for warning in warnings:
                typer.echo(f"Warning: {warning}", err=True)
        return
    if status_val == "skipped":
        typer.echo(f"Tier 2 Graphify skipped ({result.get('reason')}).")
        return
    typer.echo(f"Tier 2 Graphify failed ({result.get('reason')}): {result.get('stderr_tail')}", err=True)
    raise typer.Exit(code=1)


@app.command()
def serve(
    host: Annotated[str, typer.Option("--host", help="Bind host address.")] = "127.0.0.1",
    port: Annotated[Optional[int], typer.Option("--port", help="Bind HTTP port.")] = None,
    allow_docker_bridge: Annotated[
        bool,
        typer.Option("--allow-docker-bridge", help="Allow non-loopback binding (requires BRAIN_HTTP_TOKEN)."),
    ] = False,
    vault: Annotated[Optional[Path], typer.Option("--vault", help="Override vault root path.")] = None,
) -> None:
    """Run the authenticated Streamable HTTP MCP server."""
    config = _load_config(vault)
    try:
        mcp_server.run_server(
            config=config,
            transport="http",
            host=host,
            port=port,
            allow_docker_bridge=allow_docker_bridge,
        )
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@app.command()
def connect(
    agent: Annotated[Optional[str], typer.Argument(help="Agent key, 'auto', or 'generic'.")] = None,
    auto: Annotated[bool, typer.Option("--auto", help="Auto-detect and connect all installed agents.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview changes without writing files.")] = False,
    no_hooks: Annotated[bool, typer.Option("--no-hooks", help="Skip lifecycle hook installation.")] = False,
    vault: Annotated[Optional[Path], typer.Option("--vault", help="Override vault root path.")] = None,
) -> None:
    """Connect an agent (or all detected agents with --auto) to ai-brain."""
    positional = (agent or "").strip()
    if auto and positional:
        typer.echo("Error: specify either an agent name or '--auto', not both.", err=True)
        raise typer.Exit(code=2)
    target = "auto" if auto else positional
    if not target:
        typer.echo("Error: specify an agent name, 'generic', or '--auto'.", err=True)
        raise typer.Exit(code=2)
    config = _load_config(vault)
    try:
        result = AgentConnectorManager(config).connect(
            target,
            dry_run=dry_run,
            install_hooks=not no_hooks,
        )
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    _print_connector_actions(result)


@app.command()
def disconnect(
    agent: Annotated[Optional[str], typer.Argument(help="Agent key or 'all'.")] = None,
    all_agents: Annotated[bool, typer.Option("--all", help="Disconnect all registered agents.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview removals without writing files.")] = False,
    vault: Annotated[Optional[Path], typer.Option("--vault", help="Override vault root path.")] = None,
) -> None:
    """Symmetrically remove ai-brain MCP, skill, pointer block, and hook entries."""
    positional = (agent or "").strip()
    if all_agents and positional:
        typer.echo("Error: specify either an agent name or '--all', not both.", err=True)
        raise typer.Exit(code=2)
    target = "all" if all_agents else positional
    if not target:
        typer.echo("Error: specify an agent name or '--all'.", err=True)
        raise typer.Exit(code=2)
    config = _load_config(vault)
    try:
        result = AgentConnectorManager(config).disconnect(target, dry_run=dry_run)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    _print_connector_actions(result)


@app.command()
def snapshot(
    message: Annotated[Optional[str], typer.Option("--message", "-m", help="Custom Git commit message.")] = None,
    vault: Annotated[Optional[Path], typer.Option("--vault", help="Override vault root path.")] = None,
) -> None:
    """Stage vault Markdown/schema/index files and commit locally (never pushes)."""
    config = _load_config(vault)
    if not (config.vault_path / ".git").exists():
        typer.echo(f"Error: {config.vault_path} is not a Git repository.", err=True)
        raise typer.Exit(code=1)

    stage_paths = [rel for rel in _SNAPSHOT_CANDIDATES if (config.vault_path / rel).exists()]
    if not stage_paths:
        typer.echo("No vault paths found to snapshot.")
        return

    add_proc = subprocess.run(
        ["git", "add", "-A", "--", *stage_paths],
        cwd=config.vault_path,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    if add_proc.returncode != 0:
        typer.echo(f"Error staging snapshot: {add_proc.stderr.strip()}", err=True)
        raise typer.Exit(code=add_proc.returncode)

    diff_proc = subprocess.run(
        ["git", "--literal-pathspecs", "diff", "-z", "--cached", "--name-only", "--no-renames", "--", *stage_paths],
        cwd=config.vault_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        shell=False,
        check=False,
    )
    changed_files = [entry for entry in diff_proc.stdout.split("\0") if entry]
    if not changed_files:
        typer.echo("No vault changes to snapshot.")
        return

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    commit_msg = (message or "").strip() or f"snapshot: vault update ({len(changed_files)} files, {stamp})"
    commit_proc = subprocess.run(
        ["git", "--literal-pathspecs", "commit", "--only", "-m", commit_msg, "--", *changed_files],
        cwd=config.vault_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        shell=False,
        check=False,
    )
    if commit_proc.returncode != 0:
        typer.echo(f"Error committing snapshot: {commit_proc.stderr.strip()}", err=True)
        raise typer.Exit(code=commit_proc.returncode)

    typer.echo(f"Snapshot committed ({len(changed_files)} files): {commit_msg}")


if __name__ == "__main__":
    app()
