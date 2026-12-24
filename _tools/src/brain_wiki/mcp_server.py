"""Stateless unified 8-tool MCP server supporting stdio and bearer-authenticated HTTP."""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast, get_args

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from brain_wiki.config import BrainConfig
from brain_wiki.graphify_bridge import GraphifyBridge, HybridSearchEngine
from brain_wiki.indexer import Tier1Indexer
from brain_wiki.llm_client import create_llm_client
from brain_wiki.models import NoteRecord, TaskStatus
from brain_wiki.vault import VaultStore

_SERVER_NAME = "ai-memory-wiki"
_SERVER_INSTRUCTIONS = (
    "Shared AI memory wiki backed by Obsidian Markdown notes. "
    "Call brain_resume at session start, brain_query before rediscovering facts, "
    "brain_checkpoint at meaningful milestones, brain_save_knowledge for reusable insights, "
    "and brain_complete_task when finishing a task."
)
_VALID_STATUSES: set[str] = set(get_args(TaskStatus))
_DEFAULT_HTTP_HOST = "127.0.0.1"
_RESUME_MAX_CHARS = 2400
_UNAUTHORIZED_BODY = b'{"error": "Unauthorized"}'


def _format_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _note_summary(
    record: NoteRecord,
    *,
    include_supersedes: bool = False,
    graphify_dirty: bool | None = None,
) -> dict[str, Any]:
    fm = record.frontmatter
    payload: dict[str, Any] = {
        "id": fm.id,
        "rel_path": record.rel_path,
        "title": fm.title,
        "type": fm.type,
        "status": fm.status,
        "project": fm.project,
        "repo_path": fm.repo_path,
        "agents": list(fm.agents),
        "tags": list(fm.tags),
        "updated": _format_ts(fm.updated),
    }
    if include_supersedes and fm.supersedes is not None:
        payload["supersedes"] = fm.supersedes
    if graphify_dirty is not None:
        payload["graphify_dirty"] = graphify_dirty
    return payload


def _note_detail(record: NoteRecord) -> dict[str, Any]:
    fm = record.frontmatter
    return {
        "id": fm.id,
        "rel_path": record.rel_path,
        "title": fm.title,
        "type": fm.type,
        "status": fm.status,
        "project": fm.project,
        "repo_path": fm.repo_path,
        "agents": list(fm.agents),
        "tags": list(fm.tags),
        "created": _format_ts(fm.created),
        "updated": _format_ts(fm.updated),
        "supersedes": fm.supersedes,
        "superseded_by": fm.superseded_by,
        "rescued_from": fm.rescued_from,
        "body": record.body,
    }


def _require_http_token(config: BrainConfig) -> str:
    token = (config.http_token or "").strip()
    if not token:
        raise ValueError(
            "Refusing to start HTTP MCP server without BRAIN_HTTP_TOKEN. "
            "Set BRAIN_HTTP_TOKEN in <vault>/.env or the environment before using HTTP transport."
        )
    return token


def _normalize_host(host: str) -> str:
    return host.strip().strip("[]").lower()


def _is_loopback_host(host: str) -> bool:
    cleaned = _normalize_host(host)
    if cleaned == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


class _BearerAuthMiddleware:
    """Pure ASGI Bearer-token middleware preserving streaming responses and lifespan events."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._expected_token = token.encode("utf-8")

    def _is_authorized(self, scope: dict[str, Any]) -> bool:
        auth_values = [
            value for name, value in scope.get("headers", ()) if name.lower() == b"authorization"
        ]
        if len(auth_values) != 1:
            return False
        scheme, sep, presented = auth_values[0].partition(b" ")
        if sep != b" " or scheme.lower() != b"bearer" or not presented:
            return False
        return hmac.compare_digest(presented, self._expected_token)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        if not self._is_authorized(scope):
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", b"Bearer"),
                        (b"content-length", str(len(_UNAUTHORIZED_BODY)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": _UNAUTHORIZED_BODY})
            return

        await self.app(scope, receive, send)


def create_mcp_server(config: BrainConfig) -> MCPServer:
    """Build the stateless 8-tool MCP server bound directly to ``config.vault_path``."""
    vault = VaultStore(config.vault_path)
    indexer = Tier1Indexer(vault)
    llm = create_llm_client(config)
    graphify = GraphifyBridge(config, llm)
    search_engine = HybridSearchEngine(indexer, graphify)
    dirty_marker = config.vault_path / "_index" / ".cache" / "graphify.dirty"
    lock = threading.RLock()

    def _sync_tier1() -> None:
        indexer.rebuild_markdown_indexes()
        indexer.sync_cache()

    def _mark_graphify_dirty() -> None:
        dirty_marker.parent.mkdir(parents=True, exist_ok=True)
        dirty_marker.touch()

    server = MCPServer(
        name=_SERVER_NAME,
        instructions=_SERVER_INSTRUCTIONS,
        log_level="WARNING",
    )

    @server.tool()
    def brain_resume(
        project: str | None = None,
        task_id: str | None = None,
        repo_path: str | None = None,
    ) -> str:
        """Return a concise handoff summary for matching active task(s)."""
        try:
            with lock:
                return vault.resume_context(
                    project=project,
                    task_id=task_id,
                    repo_path=repo_path,
                    max_chars=_RESUME_MAX_CHARS,
                )
        except TimeoutError as exc:
            raise ToolError("Vault is busy (lock timeout); please retry.") from exc
        except (PermissionError, FileNotFoundError, KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def brain_start_task(
        title: str,
        goal: str,
        agent: str,
        project: str | None = None,
        repo_path: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a new active task note and refresh Tier 1 indexes."""
        try:
            with lock:
                record = vault.start_task(
                    title=title,
                    goal=goal,
                    agent=agent,
                    project=project,
                    repo_path=repo_path,
                    tags=tags,
                )
                _sync_tier1()
                return _note_summary(record)
        except TimeoutError as exc:
            raise ToolError("Vault is busy (lock timeout); please retry.") from exc
        except (PermissionError, FileNotFoundError, KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def brain_checkpoint(
        task_id: str,
        current_state: str,
        next_step: str,
        agent: str,
        decisions: list[str] | None = None,
        files_touched: list[str] | None = None,
        blockers: list[str] | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        """Update an active task's handoff state and refresh Tier 1 indexes."""
        try:
            validated_status: TaskStatus | None = None
            if status is not None:
                cleaned_status = status.strip()
                if cleaned_status not in _VALID_STATUSES:
                    allowed = ", ".join(sorted(_VALID_STATUSES))
                    raise ValueError(f"Invalid status {status!r}. Allowed values: {allowed}")
                validated_status = cast(TaskStatus, cleaned_status)

            with lock:
                record = vault.checkpoint_task(
                    task_id=task_id,
                    current_state=current_state,
                    next_step=next_step,
                    agent=agent,
                    decisions=decisions,
                    files_touched=files_touched,
                    blockers=blockers,
                    status=validated_status,
                )
                _sync_tier1()
                return _note_summary(record)
        except TimeoutError as exc:
            raise ToolError("Vault is busy (lock timeout); please retry.") from exc
        except (PermissionError, FileNotFoundError, KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def brain_complete_task(
        task_id: str,
        summary: str,
        agent: str,
        outcomes: list[str] | None = None,
        lessons_learned: list[str] | None = None,
    ) -> dict[str, Any]:
        """Archive a completed task, refresh Tier 1 indexes, and mark Graphify dirty."""
        try:
            with lock:
                record = vault.complete_task(
                    task_id=task_id,
                    summary=summary,
                    agent=agent,
                    outcomes=outcomes,
                    lessons_learned=lessons_learned,
                )
                _sync_tier1()
                _mark_graphify_dirty()
                return _note_summary(record, graphify_dirty=True)
        except TimeoutError as exc:
            raise ToolError("Vault is busy (lock timeout); please retry.") from exc
        except (PermissionError, FileNotFoundError, KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def brain_query(
        query: str,
        scope: str | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Search the wiki with hybrid Tier 1 FTS5 and hot-reloaded Graphify ranking."""
        try:
            with lock:
                hits = search_engine.query(query=query, scope=scope, limit=limit)
                return [hit.model_dump(mode="json") for hit in hits]
        except TimeoutError as exc:
            raise ToolError("Vault is busy (lock timeout); please retry.") from exc
        except (PermissionError, FileNotFoundError, KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def brain_get_note(
        path_or_id: str,
        section: str | None = None,
    ) -> dict[str, Any]:
        """Fetch a note's metadata and body (or a single ``##`` section)."""
        try:
            with lock:
                record = vault.get_note(path_or_id=path_or_id, section=section)
                return _note_detail(record)
        except TimeoutError as exc:
            raise ToolError("Vault is busy (lock timeout); please retry.") from exc
        except (PermissionError, FileNotFoundError, KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def brain_save_knowledge(
        title: str,
        category: str,
        content: str,
        agent: str,
        project: str | None = None,
        links: list[str] | None = None,
        tags: list[str] | None = None,
        supersedes: str | None = None,
    ) -> dict[str, Any]:
        """Save an evergreen knowledge note, refresh Tier 1 indexes, and mark Graphify dirty."""
        try:
            with lock:
                record = vault.save_knowledge(
                    title=title,
                    category=category,
                    content=content,
                    agent=agent,
                    project=project,
                    links=links,
                    tags=tags,
                    supersedes=supersedes,
                )
                _sync_tier1()
                _mark_graphify_dirty()
                return _note_summary(record, include_supersedes=True, graphify_dirty=True)
        except TimeoutError as exc:
            raise ToolError("Vault is busy (lock timeout); please retry.") from exc
        except (PermissionError, FileNotFoundError, KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def brain_list_active() -> list[dict[str, Any]]:
        """List active tasks with compact metadata (no full note bodies)."""
        try:
            with lock:
                return [_note_summary(record) for record in vault.list_active()]
        except TimeoutError as exc:
            raise ToolError("Vault is busy (lock timeout); please retry.") from exc
        except (PermissionError, FileNotFoundError, KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    return server


def create_http_app(config: BrainConfig, *, host: str = _DEFAULT_HTTP_HOST) -> Any:
    """Return a Streamable HTTP ASGI app protected by constant-time Bearer token auth."""
    normalized_host = _normalize_host(host)
    token = _require_http_token(config)
    server = create_mcp_server(config)
    inner_app = server.streamable_http_app(stateless_http=True, host=normalized_host)
    return _BearerAuthMiddleware(inner_app, token=token)


def run_server(
    config: BrainConfig,
    transport: Literal["stdio", "http"] = "stdio",
    host: str = _DEFAULT_HTTP_HOST,
    port: int | None = None,
    allow_docker_bridge: bool = False,
) -> None:
    """Run the Brain MCP server over stdio or authenticated Streamable HTTP."""
    if transport == "stdio":
        server = create_mcp_server(config)
        server.run(transport="stdio")
        return

    if transport != "http":
        raise ValueError(f"Unsupported transport {transport!r}. Expected 'stdio' or 'http'.")

    normalized_host = _normalize_host(host)
    _require_http_token(config)
    if not _is_loopback_host(normalized_host) and not allow_docker_bridge:
        raise ValueError(
            f"Refusing to bind HTTP MCP server to non-loopback host {host!r} without "
            "--allow-docker-bridge."
        )

    resolved_port = config.http_port if port is None else port
    if not (1 <= resolved_port <= 65535):
        raise ValueError(f"Invalid HTTP port {resolved_port}. Expected 1..65535.")

    import uvicorn

    app = create_http_app(config, host=normalized_host)
    uvicorn.run(app, host=normalized_host, port=resolved_port, log_level="warning", access_log=False)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brain-mcp",
        description="Unified stateless MCP server for ai-memory-wiki.",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default="stdio",
        help="Transport protocol to serve (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default=_DEFAULT_HTTP_HOST,
        help="Bind host for HTTP transport (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port for HTTP transport (defaults to BRAIN_HTTP_PORT or 8765).",
    )
    parser.add_argument(
        "--allow-docker-bridge",
        action="store_true",
        default=False,
        help="Explicitly allow non-loopback HTTP binding (requires BRAIN_HTTP_TOKEN).",
    )
    parser.add_argument(
        "--vault",
        type=Path,
        default=None,
        help="Override vault root directory.",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    """Console entry point for ``brain-mcp``."""
    args = _build_parser().parse_args(argv)
    config = BrainConfig.from_env(vault_override=args.vault)
    try:
        run_server(
            config=config,
            transport=args.transport,
            host=args.host,
            port=args.port,
            allow_docker_bridge=args.allow_docker_bridge,
        )
    except ValueError as exc:
        print(f"brain-mcp error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
