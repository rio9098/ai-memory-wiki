"""Tests for the unified 8-tool Brain MCP server (stdio + authenticated HTTP)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from brain_wiki.config import BrainConfig
from brain_wiki.mcp_server import create_http_app, create_mcp_server, main, run_server

EXPECTED_TOOLS = {
    "brain_resume",
    "brain_start_task",
    "brain_checkpoint",
    "brain_complete_task",
    "brain_query",
    "brain_get_note",
    "brain_save_knowledge",
    "brain_list_active",
}


def _extract_payload(result: Any) -> Any:
    """Extract the decoded JSON/text payload from an MCPServer CallToolResult."""
    assert not getattr(result, "is_error", False), f"Tool call returned error: {result}"
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        if isinstance(structured, dict) and set(structured.keys()) == {"result"}:
            return structured["result"]
        return structured
    content = getattr(result, "content", [])
    if len(content) == 1:
        text = content[0].text
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    return [json.loads(block.text) for block in content]


@pytest.mark.asyncio
async def test_mcp_exposes_eight_tools_and_executes_handoff_flow(tmp_vault: Path) -> None:
    config = BrainConfig(vault_path=tmp_vault)
    server = create_mcp_server(config)

    tools = await server.list_tools()
    tool_names = {tool.name for tool in tools}
    assert tool_names == EXPECTED_TOOLS
    assert len(tools) == 8

    # 1. Start task
    started = _extract_payload(
        await server.call_tool(
            "brain_start_task",
            {
                "title": "Build Unified MCP",
                "goal": "Implement stateless 8-tool MCP librarian.",
                "agent": "codex",
                "project": "ai-memory-wiki",
                "repo_path": "/workspace/ai-memory-wiki",
                "tags": ["mcp", "handoff"],
            },
        )
    )
    task_id = started["id"]
    assert started["type"] == "active-task"
    assert started["status"] == "in-progress"
    assert (tmp_vault / "_index" / "ACTIVE.md").is_file()
    assert task_id in (tmp_vault / "_index" / "ACTIVE.md").read_text(encoding="utf-8")

    # 2. List active tasks
    active = _extract_payload(await server.call_tool("brain_list_active", {}))
    assert any(item["id"] == task_id for item in active)

    # 3. Checkpoint task
    checkpointed = _extract_payload(
        await server.call_tool(
            "brain_checkpoint",
            {
                "task_id": task_id,
                "current_state": "Added pure ASGI bearer auth middleware.",
                "next_step": "Verify stdio JSON-RPC handshake.",
                "agent": "codex",
                "decisions": ["Use pure ASGI middleware for streaming compatibility"],
                "files_touched": ["_tools/src/brain_wiki/mcp_server.py"],
                "blockers": [],
                "status": "handoff-ready",
            },
        )
    )
    assert checkpointed["status"] == "handoff-ready"

    # 4. Resume concise handoff
    resume_text = _extract_payload(
        await server.call_tool("brain_resume", {"project": "ai-memory-wiki"})
    )
    assert isinstance(resume_text, str)
    assert task_id in resume_text
    assert "Verify stdio JSON-RPC handshake." in resume_text
    assert len(resume_text) <= 2400

    # 5. Save knowledge (and supersede an older note)
    old_note = _extract_payload(
        await server.call_tool(
            "brain_save_knowledge",
            {
                "title": "Auth Strategy v1",
                "category": "architecture",
                "content": "Initial draft used query parameter tokens for HTTP auth.",
                "agent": "codex",
                "project": "ai-memory-wiki",
                "tags": ["security"],
            },
        )
    )
    new_note = _extract_payload(
        await server.call_tool(
            "brain_save_knowledge",
            {
                "title": "Auth Strategy v2",
                "category": "architecture",
                "content": "Use Authorization Bearer header with hmac compare_digest token validation.",
                "agent": "claude",
                "project": "ai-memory-wiki",
                "links": [f"active/{task_id}"],
                "tags": ["security", "http"],
                "supersedes": old_note["id"],
            },
        )
    )
    assert new_note["supersedes"] == old_note["id"]
    dirty_marker = tmp_vault / "_index" / ".cache" / "graphify.dirty"
    assert dirty_marker.is_file()

    # 6. Immediate Tier 1 discoverability via brain_query
    hits = _extract_payload(
        await server.call_tool(
            "brain_query",
            {"query": "Authorization Bearer compare_digest", "scope": "knowledge", "limit": 5},
        )
    )
    assert isinstance(hits, list) and len(hits) >= 1
    assert hits[0]["note_id"] == new_note["id"]

    superseded_hits = _extract_payload(
        await server.call_tool("brain_query", {"query": "Auth Strategy", "scope": "knowledge"})
    )
    old_hit = next(h for h in superseded_hits if h["note_id"] == old_note["id"])
    assert old_hit["status"] == "superseded"

    # 7. Get note (full and section-scoped)
    fetched = _extract_payload(
        await server.call_tool("brain_get_note", {"path_or_id": new_note["id"]})
    )
    assert fetched["supersedes"] == old_note["id"]
    assert "compare_digest" in fetched["body"]

    section_only = _extract_payload(
        await server.call_tool(
            "brain_get_note", {"path_or_id": new_note["id"], "section": "Content"}
        )
    )
    assert "compare_digest" in section_only["body"]
    assert "## Related" not in section_only["body"]

    # 8. Complete task -> archives task, removes from active, touches graphify.dirty
    dirty_marker.unlink()
    assert not dirty_marker.exists()

    completed = _extract_payload(
        await server.call_tool(
            "brain_complete_task",
            {
                "task_id": task_id,
                "summary": "Delivered unified 8-tool MCP server.",
                "agent": "claude",
                "outcomes": ["Stdio and HTTP transports working"],
                "lessons_learned": ["Pure ASGI avoids BaseHTTPMiddleware buffering"],
            },
        )
    )
    assert completed["type"] == "task"
    assert completed["status"] == "completed"
    assert completed["rel_path"].startswith("tasks/")
    assert dirty_marker.is_file()
    assert not (tmp_vault / "active" / f"{task_id}.md").exists()
    assert (tmp_vault / completed["rel_path"]).is_file()
    assert (tmp_vault / "_index" / "RECENT_TASKS.md").read_text(encoding="utf-8").count(task_id) >= 1

    active_after = _extract_payload(await server.call_tool("brain_list_active", {}))
    assert all(item["id"] != task_id for item in active_after)


def test_http_app_enforces_bearer_token_and_rejects_empty_token(tmp_vault: Path) -> None:
    with pytest.raises(ValueError, match="BRAIN_HTTP_TOKEN"):
        create_http_app(BrainConfig(vault_path=tmp_vault, http_token=None))

    with pytest.raises(ValueError, match="BRAIN_HTTP_TOKEN"):
        create_http_app(BrainConfig(vault_path=tmp_vault, http_token="   "))

    cfg = BrainConfig(vault_path=tmp_vault, http_token="secret-test-token")
    app = create_http_app(cfg)

    with TestClient(app) as client:
        # Missing header -> 401
        missing = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert missing.status_code == 401
        assert missing.json() == {"error": "Unauthorized"}

        # Wrong bearer token -> 401
        wrong = client.post(
            "/mcp",
            headers={"Authorization": "Bearer wrong"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert wrong.status_code == 401
        assert wrong.json() == {"error": "Unauthorized"}

        # Non-Bearer scheme -> 401
        basic = client.post(
            "/mcp",
            headers={"Authorization": "Basic secret-test-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert basic.status_code == 401

        # Empty Bearer token -> 401
        empty_bearer = client.post(
            "/mcp",
            headers={"Authorization": "Bearer "},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert empty_bearer.status_code == 401

        # Valid bearer token -> allowed past auth middleware (!= 401)
        valid = client.post(
            "/mcp",
            headers={"Authorization": "Bearer secret-test-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert valid.status_code != 401

    # Verify full MCP initialize over loopback Host header succeeds cleanly
    loopback_app = create_http_app(cfg)
    with TestClient(loopback_app, base_url="http://127.0.0.1:8765") as loopback_client:
        init_resp = loopback_client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer secret-test-token",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "0.1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        assert "ai-memory-wiki" in init_resp.text

    # Verify Docker bridge host binding accepts host.docker.internal Host header when authenticated
    docker_app = create_http_app(cfg, host="0.0.0.0")
    with TestClient(docker_app, base_url="http://host.docker.internal:8765") as docker_client:
        docker_init = docker_client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer secret-test-token",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "hermes-docker", "version": "0.1.0"},
                },
            },
        )
        assert docker_init.status_code == 200
        assert "ai-memory-wiki" in docker_init.text


def test_run_server_refuses_non_loopback_without_allow_docker_bridge(tmp_vault: Path) -> None:
    cfg = BrainConfig(vault_path=tmp_vault, http_token="secret-test-token")
    with pytest.raises(ValueError, match="allow-docker-bridge"):
        run_server(cfg, transport="http", host="0.0.0.0", allow_docker_bridge=False)

    no_token_cfg = BrainConfig(vault_path=tmp_vault, http_token=None)
    with pytest.raises(ValueError, match="BRAIN_HTTP_TOKEN"):
        run_server(no_token_cfg, transport="http", host="0.0.0.0", allow_docker_bridge=True)


def test_main_exits_nonzero_on_invalid_http_config(tmp_vault: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--transport", "http", "--vault", str(tmp_vault)])
    assert exc_info.value.code != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "BRAIN_HTTP_TOKEN" in captured.err


@pytest.mark.asyncio
async def test_mcp_save_knowledge_protects_raw_immutability(tmp_vault: Path) -> None:
    raw_file = tmp_vault / "raw" / "paper.md"
    original_content = "# Original Paper\n\nDo not modify raw source.\n"
    raw_file.write_text(original_content, encoding="utf-8")

    server = create_mcp_server(BrainConfig(vault_path=tmp_vault))

    # Attempt path traversal into raw/ via category
    with pytest.raises(Exception, match="raw"):
        await server.call_tool(
            "brain_save_knowledge",
            {
                "title": "paper",
                "category": "../raw",
                "content": "Overwritten maliciously.",
                "agent": "codex",
            },
        )
    assert raw_file.read_text(encoding="utf-8") == original_content

    # Attempt superseding a raw/ note directly
    with pytest.raises(Exception, match="raw"):
        await server.call_tool(
            "brain_save_knowledge",
            {
                "title": "Summary of paper",
                "category": "research",
                "content": "Tries to mark raw note superseded.",
                "agent": "codex",
                "supersedes": "raw/paper.md",
            },
        )
    assert raw_file.read_text(encoding="utf-8") == original_content


@pytest.mark.asyncio
async def test_mcp_blocks_reading_or_superseding_env_and_non_content_files(tmp_vault: Path) -> None:
    env_file = tmp_vault / ".env"
    env_original = "BRAIN_HTTP_TOKEN=secret-http-token\nBRAIN_LLM_API_KEY=sk-secret-api-key\n"
    env_file.write_text(env_original, encoding="utf-8")

    server = create_mcp_server(BrainConfig(vault_path=tmp_vault))

    with pytest.raises(Exception, match="Refusing to read"):
        await server.call_tool("brain_get_note", {"path_or_id": "./.env"})

    with pytest.raises(Exception, match="Refusing to read"):
        await server.call_tool(
            "brain_save_knowledge",
            {
                "title": "Corrupt Env",
                "category": "gotchas",
                "content": "Must never touch .env",
                "agent": "hermes",
                "supersedes": "./.env",
            },
        )

    assert env_file.read_text(encoding="utf-8") == env_original


@pytest.mark.asyncio
async def test_mcp_converts_vault_lock_timeout_to_actionable_tool_error(
    tmp_vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager
    from brain_wiki import vault as vault_mod

    @contextmanager
    def fake_timeout_lock(*args: Any, **kwargs: Any):
        raise TimeoutError("timed out waiting for vault lock")
        yield  # pragma: no cover

    monkeypatch.setattr(vault_mod, "vault_lock", fake_timeout_lock)
    server = create_mcp_server(BrainConfig(vault_path=tmp_vault))

    with pytest.raises(Exception, match=r"(?i)vault is busy.*retry"):
        await server.call_tool(
            "brain_start_task",
            {"title": "Contended Task", "goal": "Test timeout mapping", "agent": "claude"},
        )


def test_stdio_transport_clean_handshake(tmp_vault: Path) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-m", "brain_wiki.mcp_server", "--transport", "stdio", "--vault", str(tmp_vault)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        def _send(msg: dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-stdio", "version": "0.1.0"},
                },
            }
        )
        init_line = proc.stdout.readline()
        assert init_line.strip(), f"Empty initialize response; stderr: {proc.stderr.read()}"
        init_msg = json.loads(init_line)
        assert init_msg["id"] == 1
        assert init_msg["result"]["serverInfo"]["name"] == "ai-memory-wiki"

        _send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})

        list_line = proc.stdout.readline()
        assert list_line.strip(), f"Empty tools/list response; stderr: {proc.stderr.read()}"
        list_msg = json.loads(list_line)
        assert list_msg["id"] == 2
        tool_names = {tool["name"] for tool in list_msg["result"]["tools"]}
        assert tool_names == EXPECTED_TOOLS

        proc.stdin.close()
        trailing_stdout = proc.stdout.read()
        stderr = proc.stderr.read()
        returncode = proc.wait(timeout=15)
        assert returncode == 0, f"stderr: {stderr}"
        assert trailing_stdout.strip() == "", f"Unexpected trailing stdout: {trailing_stdout!r}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.asyncio
async def test_concurrent_tool_calls_are_serialized_without_errors(tmp_vault: Path) -> None:
    server = create_mcp_server(BrainConfig(vault_path=tmp_vault))
    count = 6

    start_coros = [
        server.call_tool(
            "brain_start_task",
            {
                "title": f"Concurrent Task {idx}",
                "goal": f"Exercise thread serialization for task {idx}.",
                "agent": f"agent-{idx}",
                "project": "concurrency-check",
                "tags": ["concurrent"],
            },
        )
        for idx in range(count)
    ]
    knowledge_coros = [
        server.call_tool(
            "brain_save_knowledge",
            {
                "title": f"Concurrent Insight {idx}",
                "category": "concurrency",
                "content": f"Serialized knowledge token concurrency_marker_{idx}.",
                "agent": f"agent-{idx}",
                "project": "concurrency-check",
                "tags": ["concurrent"],
            },
        )
        for idx in range(count)
    ]
    query_coros = [
        server.call_tool("brain_query", {"query": "concurrency_marker", "limit": 10})
        for _ in range(count)
    ]
    list_coros = [server.call_tool("brain_list_active", {}) for _ in range(count)]

    results = await asyncio.gather(*start_coros, *knowledge_coros, *query_coros, *list_coros)
    payloads = [_extract_payload(res) for res in results]

    started_ids = {payload["id"] for payload in payloads[:count]}
    saved_ids = {payload["id"] for payload in payloads[count : count * 2]}
    assert len(started_ids) == count
    assert len(saved_ids) == count

    # Final vault, Markdown index, and SQLite FTS5 cache must reflect every write.
    final_active = _extract_payload(await server.call_tool("brain_list_active", {}))
    assert {item["id"] for item in final_active} == started_ids

    active_index = (tmp_vault / "_index" / "ACTIVE.md").read_text(encoding="utf-8")
    for task_id in started_ids:
        assert task_id in active_index

    for idx in range(count):
        hits = _extract_payload(
            await server.call_tool(
                "brain_query",
                {"query": f"concurrency_marker_{idx}", "scope": "knowledge", "limit": 5},
            )
        )
        assert any(hit["note_id"] in saved_ids for hit in hits)


def test_http_app_normalizes_host_for_dns_rebinding_protection(tmp_vault: Path) -> None:
    cfg = BrainConfig(vault_path=tmp_vault, http_token="secret-test-token")
    for raw_host in (" [::1] ", " 127.0.0.1 ", " LOCALHOST "):
        app = create_http_app(cfg, host=raw_host)
        with TestClient(app, base_url="http://host.docker.internal:8765") as client:
            resp = client.post(
                "/mcp",
                headers={
                    "Authorization": "Bearer secret-test-token",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "rebinding-test", "version": "0.1.0"},
                    },
                },
            )
            assert resp.status_code == 421, f"host={raw_host!r} returned {resp.status_code}"

    # Legitimate IPv6 loopback Host header still succeeds.
    ipv6_app = create_http_app(cfg, host=" [::1] ")
    with TestClient(ipv6_app, base_url="http://[::1]:8765") as client:
        ok_resp = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer secret-test-token",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "ipv6-ok", "version": "0.1.0"},
                },
            },
        )
        assert ok_resp.status_code == 200

