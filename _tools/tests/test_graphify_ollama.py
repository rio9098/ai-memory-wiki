"""Unit tests for on-demand OllamaClient, GraphifyBridge, and HybridSearchEngine."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx

from brain_wiki.config import BrainConfig
from brain_wiki.graphify_bridge import GraphifyBridge, HybridSearchEngine
from brain_wiki.indexer import Tier1Indexer
from brain_wiki.ollama_client import OllamaClient
from brain_wiki.vault import VaultStore


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("GET", "http://127.0.0.1:11434/api/test")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=request, response=response)

    def json(self) -> dict[str, Any]:
        return self._payload


def test_ollama_client_always_sends_keep_alive_and_handles_offline(monkeypatch) -> None:
    captured_posts: list[dict[str, Any]] = []
    captured_gets: list[dict[str, Any]] = []

    def fake_post(url: str, *, json: dict[str, Any], timeout: float) -> _FakeResponse:
        captured_posts.append({"url": url, "json": json, "timeout": timeout})
        return _FakeResponse(200, {"response": '{"ok": true}'})

    def fake_get(url: str, *, timeout: float) -> _FakeResponse:
        captured_gets.append({"url": url, "timeout": timeout})
        return _FakeResponse(200, {"models": [{"name": "qwen3:8b"}, {"name": "nomic-embed-text:latest"}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", fake_get)

    client = OllamaClient(host="http://127.0.0.1:11434/", model="qwen3:8b")
    assert client.is_available() is True
    assert client.model_installed() is True
    assert captured_gets[0]["url"] == "http://127.0.0.1:11434/api/tags"
    assert captured_gets[0]["timeout"] <= 3.0

    # Also recognizes `<model>:latest` when tag is omitted.
    untagged_client = OllamaClient(host="http://127.0.0.1:11434", model="nomic-embed-text")
    assert untagged_client.model_installed() is True

    missing_client = OllamaClient(host="http://127.0.0.1:11434", model="llama99:70b")
    assert missing_client.model_installed() is False

    result = client.generate("Extract entities", system="Return JSON", json_mode=True)
    assert result == '{"ok": true}'
    assert len(captured_posts) == 1
    post = captured_posts[0]
    assert post["url"] == "http://127.0.0.1:11434/api/generate"
    assert post["json"]["model"] == "qwen3:8b"
    assert post["json"]["stream"] is False
    assert post["json"]["keep_alive"] == "5m"
    assert post["json"]["format"] == "json"
    assert post["json"]["think"] is False
    assert post["json"]["system"] == "Return JSON"

    # Non-JSON mode still sends keep_alive and omits format and think.
    client.generate("Summarize")
    assert captured_posts[1]["json"]["keep_alive"] == "5m"
    assert "format" not in captured_posts[1]["json"]
    assert "think" not in captured_posts[1]["json"]

    # Explicit think overrides default cleanly.
    client.generate("Reason carefully", json_mode=True, think=True)
    assert captured_posts[2]["json"]["think"] is True

    # HTTP 400 from an older Ollama that rejects "think" retries once without "think".
    retry_posts: list[dict[str, Any]] = []

    def fake_post_400_once(url: str, *, json: dict[str, Any], timeout: float) -> _FakeResponse:
        retry_posts.append(dict(json))
        if len(retry_posts) == 1:
            return _FakeResponse(400, {"error": "unknown field think"})
        return _FakeResponse(200, {"response": '{"retried": true}'})

    monkeypatch.setattr(httpx, "post", fake_post_400_once)
    assert client.generate("Extract", json_mode=True) == '{"retried": true}'
    assert len(retry_posts) == 2
    assert retry_posts[0]["think"] is False
    assert "think" not in retry_posts[1]

    # Offline / connection error degrades gracefully without raising.
    def fail_connect(*args: Any, **kwargs: Any) -> _FakeResponse:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "post", fail_connect)
    monkeypatch.setattr(httpx, "get", fail_connect)

    assert client.generate("Will fail") is None
    assert client.is_available() is False
    assert client.model_installed() is False

    # HTTP 500 degrades gracefully without raising.
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _FakeResponse(500, {"error": "boom"}))
    assert client.generate("Server error") is None


def test_hybrid_search_falls_back_when_graph_missing_or_corrupt_and_hot_reloads(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    note = store.save_knowledge(
        title="Redis Cache",
        category="infra",
        content="Use Redis session cache with TTL eviction.",
        agent="claude",
        tags=["redis", "cache"],
    )
    indexer = Tier1Indexer(store)
    indexer.sync_cache()

    config = BrainConfig(vault_path=tmp_vault)
    ollama = OllamaClient(host=config.ollama_host, model=config.ollama_model)
    bridge = GraphifyBridge(config, ollama)
    hybrid = HybridSearchEngine(indexer, bridge)

    # Missing graph.json falls back cleanly to Tier 1.
    assert not bridge.graph_path.exists()
    missing_hits = hybrid.query("session cache")
    assert len(missing_hits) == 1
    assert missing_hits[0].note_id == note.frontmatter.id
    assert missing_hits[0].source == "tier1"

    # Corrupt graph.json falls back cleanly to Tier 1 without raising.
    bridge.graph_path.parent.mkdir(parents=True, exist_ok=True)
    bridge.graph_path.write_text("{corrupt json", encoding="utf-8")
    corrupt_mtime = bridge.graph_path.stat().st_mtime
    corrupt_hits = hybrid.query("session cache")
    assert len(corrupt_hits) == 1
    assert corrupt_hits[0].note_id == note.frontmatter.id
    assert corrupt_hits[0].source == "tier1"
    assert bridge.query_graph("caching") == []

    # Writing valid graph.json with newer mtime hot-reloads automatically.
    valid_graph = {
        "nodes": [
            {
                "id": "redis_caching",
                "label": "Redis Caching Layer",
                "source_file": f"/tmp/brain-wiki-graphify-xyz/{note.rel_path}",
                "community": "Caching",
            },
            {
                "id": "ttl_policy",
                "label": "TTL Eviction Policy",
                "source_file": "knowledge/infra/ttl-policy.md",
                "community": "Caching",
            },
        ],
        "links": [
            {"source": "redis_caching", "target": "ttl_policy", "relation": "uses"},
        ],
    }
    bridge.graph_path.write_text(json.dumps(valid_graph), encoding="utf-8")
    os.utime(bridge.graph_path, (corrupt_mtime + 5, corrupt_mtime + 5))

    graph_hits = bridge.query_graph("caching")
    assert len(graph_hits) >= 1
    redis_hit = next(h for h in graph_hits if h.note_id == "redis_caching")
    assert redis_hit.source == "graphify"
    assert redis_hit.rel_path == note.rel_path
    assert "ttl_policy" in redis_hit.links

    # Also hot-reloads NetworkX `edges` format when mtime advances again.
    edges_graph = {
        "nodes": [
            {
                "id": "session_store",
                "label": "Session Store",
                "source_file": "knowledge/infra/session-store.md",
                "community": "Auth",
            },
            {
                "id": "cookie_signer",
                "label": "Cookie Signer",
                "source_file": "knowledge/infra/cookie-signer.md",
                "community": "Auth",
            },
        ],
        "edges": [
            {"source": "session_store", "target": "cookie_signer"},
        ],
    }
    newer_mtime = corrupt_mtime + 10
    bridge.graph_path.write_text(json.dumps(edges_graph), encoding="utf-8")
    os.utime(bridge.graph_path, (newer_mtime, newer_mtime))

    edge_hits = bridge.query_graph("session store")
    assert len(edge_hits) >= 1
    store_hit = next(h for h in edge_hits if h.note_id == "session_store")
    assert "cookie_signer" in store_hit.links


def test_graphify_reindex_skips_cleanly_when_ollama_offline(tmp_vault: Path, monkeypatch) -> None:
    config = BrainConfig(vault_path=tmp_vault)
    ollama = OllamaClient(host=config.ollama_host, model=config.ollama_model)
    bridge = GraphifyBridge(config, ollama)

    monkeypatch.setattr(ollama, "is_available", lambda: False)

    called = False

    def fail_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        raise AssertionError("subprocess.run must not be called when Ollama is offline")

    monkeypatch.setattr(subprocess, "run", fail_run)

    result = bridge.reindex()
    assert result["status"] == "skipped"
    assert result["reason"] == "ollama_offline"
    assert called is False


def test_graphify_reindex_stages_only_markdown_content_dirs_and_passes_ollama_args(
    tmp_vault: Path, monkeypatch
) -> None:
    store = VaultStore(tmp_vault)
    note = store.save_knowledge(
        title="Graphify Scope Check",
        category="architecture",
        content="Only markdown content dirs should be staged.",
        agent="claude",
    )
    # Create non-content directories and files that must NEVER be staged.
    tools_file = tmp_vault / "_tools" / "secret_code.py"
    tools_file.parent.mkdir(parents=True, exist_ok=True)
    tools_file.write_text("SECRET = 'should-not-be-indexed'\n", encoding="utf-8")

    docs_file = tmp_vault / "docs" / "plan.md"
    docs_file.parent.mkdir(parents=True, exist_ok=True)
    docs_file.write_text("# Internal plan\n", encoding="utf-8")

    dirty_marker = tmp_vault / "_index" / ".cache" / "graphify.dirty"
    dirty_marker.parent.mkdir(parents=True, exist_ok=True)
    dirty_marker.write_text("dirty\n", encoding="utf-8")

    config = BrainConfig(
        vault_path=tmp_vault,
        ollama_host="http://127.0.0.1:11434",
        ollama_model="qwen3:8b",
        ollama_keep_alive="5m",
    )
    ollama = OllamaClient(
        host=config.ollama_host,
        model=config.ollama_model,
        keep_alive=config.ollama_keep_alive,
    )
    bridge = GraphifyBridge(config, ollama)

    monkeypatch.setattr(ollama, "is_available", lambda: True)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.delenv("GRAPHIFY_DISABLE_THINKING", raising=False)
    monkeypatch.delenv("PYTHONHASHSEED", raising=False)

    preexisting_backup = tmp_vault / "_index" / "graphify-out" / "2020-01-01"
    preexisting_backup.mkdir(parents=True, exist_ok=True)

    observed: dict[str, Any] = {"cmds": [], "calls": []}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        observed["cmds"].append(cmd)
        observed["calls"].append(kwargs)
        subcmd = "extract" if "extract" in cmd else cmd[1]
        if subcmd == "extract":
            observed["cmd"] = cmd
            observed["kwargs"] = kwargs
            staged_dir = Path(cmd[cmd.index("extract") + 1])
            observed["staged_files"] = sorted(
                p.relative_to(staged_dir).as_posix() for p in staged_dir.rglob("*") if p.is_file()
            )
            observed["staged_dir"] = staged_dir

            out_idx = cmd.index("--out")
            out_dir = Path(cmd[out_idx + 1])
            graph_out = out_dir / "graphify-out" / "graph.json"
            graph_out.parent.mkdir(parents=True, exist_ok=True)
            # Simulate `graphify extract` itself creating a dated backup dir.
            (graph_out.parent / "2026-12-23").mkdir(parents=True, exist_ok=True)
            graph_out.write_text(
                json.dumps(
                    {
                        "nodes": [
                            {
                                "id": "scope_node",
                                "label": "Graphify Scope Check",
                                "source_file": note.rel_path,
                                "community": "Arch",
                            }
                        ],
                        "links": [],
                    }
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")
        if subcmd == "cluster-only":
            graph_path = Path(cmd[cmd.index("--graph") + 1])
            (graph_path.parent / "2026-12-24").mkdir(parents=True, exist_ok=True)
            (graph_path.parent / "GRAPH_REPORT.md").write_text("# Report\n", encoding="utf-8")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")
        if subcmd == "export":
            graph_path = Path(cmd[cmd.index("--graph") + 1])
            (graph_path.parent / "graph.html").write_text("<html></html>\n", encoding="utf-8")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")
        raise AssertionError(f"Unexpected graphify subcommand: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = bridge.reindex(force=True)
    assert result["status"] == "ok"
    assert result["returncode"] == 0
    assert result["nodes"] == 1
    assert result["edges"] == 0
    assert result["warnings"] == []
    assert not dirty_marker.exists()

    assert [c[1] for c in observed["cmds"][1:]] == ["cluster-only", "export"]
    cluster_cmd = observed["cmds"][1]
    assert Path(cluster_cmd[2]) == tmp_vault / "_index"
    assert "--no-label" in cluster_cmd and "--no-viz" in cluster_cmd
    assert Path(cluster_cmd[cluster_cmd.index("--graph") + 1]) == bridge.graph_path
    html_cmd = observed["cmds"][2]
    assert html_cmd[2] == "html"
    assert Path(html_cmd[html_cmd.index("--graph") + 1]) == bridge.graph_path

    # Generated report/HTML exist; new dated backup dirs from extract & cluster-only are cleaned up.
    assert (bridge.graph_path.parent / "GRAPH_REPORT.md").is_file()
    assert (bridge.graph_path.parent / "graph.html").is_file()
    assert not (bridge.graph_path.parent / "2026-12-23").exists()
    assert not (bridge.graph_path.parent / "2026-12-24").exists()
    assert preexisting_backup.is_dir()

    cmd = observed["cmd"]
    # Ollama extraction goes through the launcher that turns on JSON mode.
    # -P keeps the caller's working directory off the import path.
    assert cmd[:5] == [sys.executable, "-P", "-m", "brain_wiki.graphify_launcher", "extract"]
    assert "--backend" in cmd and cmd[cmd.index("--backend") + 1] == "ollama"
    assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "qwen3:8b"
    assert "--max-concurrency" in cmd and cmd[cmd.index("--max-concurrency") + 1] == "1"
    assert "--out" in cmd and Path(cmd[cmd.index("--out") + 1]) == tmp_vault / "_index"
    assert "--force" in cmd
    # Small chunks keep prompt plus reply inside a local model's context window.
    assert "--token-budget" in cmd and cmd[cmd.index("--token-budget") + 1] == "6000"

    assert observed["staged_files"] == [note.rel_path]
    assert not observed["staged_dir"].exists()  # temp staging dir cleaned up

    for call_kwargs in observed["calls"]:
        assert call_kwargs["shell"] is False
        assert call_kwargs["encoding"] == "utf-8"
        assert call_kwargs["errors"] == "replace"
        assert call_kwargs["timeout"] == bridge.subprocess_timeout
        assert call_kwargs["env"]["OLLAMA_BASE_URL"] == "http://127.0.0.1:11434/v1"
        assert call_kwargs["env"]["OLLAMA_HOST"] == "http://127.0.0.1:11434"
        assert call_kwargs["env"]["GRAPHIFY_OLLAMA_KEEP_ALIVE"] == "5m"
        assert call_kwargs["env"]["OLLAMA_API_KEY"] == "ollama"
        assert call_kwargs["env"]["GRAPHIFY_DISABLE_THINKING"] == "1"
        # Without a fixed hash seed Graphify restarts itself and loses the patch.
        assert call_kwargs["env"]["PYTHONHASHSEED"] == "0"


def test_graphify_env_keeps_thinking_and_hash_seed_the_user_already_set(tmp_vault: Path, monkeypatch) -> None:
    monkeypatch.setenv("GRAPHIFY_DISABLE_THINKING", "0")
    monkeypatch.setenv("PYTHONHASHSEED", "42")
    config = BrainConfig(vault_path=tmp_vault)
    bridge = GraphifyBridge(config, OllamaClient(host=config.ollama_host, model=config.ollama_model))

    env = bridge._build_subprocess_env()

    assert env["GRAPHIFY_DISABLE_THINKING"] == "0"
    assert env["PYTHONHASHSEED"] == "42"


def test_graphify_reindex_treats_export_failures_as_non_fatal_warnings(
    tmp_vault: Path, monkeypatch
) -> None:
    store = VaultStore(tmp_vault)
    note = store.save_knowledge(
        title="Nonfatal Export",
        category="architecture",
        content="Export failure should not fail reindex.",
        agent="claude",
    )
    config = BrainConfig(vault_path=tmp_vault)
    ollama = OllamaClient(host=config.ollama_host, model=config.ollama_model)
    bridge = GraphifyBridge(config, ollama)
    monkeypatch.setattr(ollama, "is_available", lambda: True)

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "extract" in cmd:
            out_dir = Path(cmd[cmd.index("--out") + 1])
            graph_out = out_dir / "graphify-out" / "graph.json"
            graph_out.parent.mkdir(parents=True, exist_ok=True)
            graph_out.write_text(
                json.dumps(
                    {
                        "nodes": [{"id": "n1", "label": "N1", "source_file": note.rel_path}],
                        "links": [],
                    }
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        if cmd[1] == "cluster-only":
            graph_path = Path(cmd[cmd.index("--graph") + 1])
            (graph_path.parent / "2026-12-24").mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="cluster boom")
        if cmd[1] == "export":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = bridge.reindex()
    assert result["status"] == "ok"
    assert result["nodes"] == 1
    assert not (bridge.graph_path.parent / "2026-12-24").exists()
    warnings = result["warnings"]
    assert isinstance(warnings, list) and len(warnings) == 2
    assert any("cluster-only failed" in w for w in warnings)
    assert any("export html failed" in w for w in warnings)


def test_hybrid_search_merges_and_deduplicates_tier1_and_graphify_hits(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    note = store.save_knowledge(
        title="Token Rotation",
        category="auth",
        content="OAuth token rotation guide linked to [[oauth-service]].",
        agent="claude",
        tags=["oauth", "tokens"],
    )
    old_note = store.save_knowledge(
        title="Legacy Token Rotation",
        category="auth",
        content="Deprecated token rotation approach.",
        agent="claude",
    )
    current_note = store.save_knowledge(
        title="Modern Token Rotation",
        category="auth",
        content="Current token rotation standard.",
        agent="claude",
        supersedes=old_note.frontmatter.id,
    )

    indexer = Tier1Indexer(store)
    indexer.sync_cache()

    config = BrainConfig(vault_path=tmp_vault)
    ollama = OllamaClient(host=config.ollama_host, model=config.ollama_model)
    bridge = GraphifyBridge(config, ollama)

    bridge.graph_path.parent.mkdir(parents=True, exist_ok=True)
    bridge.graph_path.write_text(
        json.dumps(
            {
                "nodes": [
                    {
                        "id": "token_rotation_concept",
                        "label": "Token Rotation Flow",
                        "source_file": note.rel_path,
                        "community": "Auth",
                    },
                    {
                        "id": "pkce_guard",
                        "label": "PKCE Guard",
                        "source_file": "knowledge/auth/pkce-guard.md",
                        "community": "Auth",
                    },
                    {
                        "id": "legacy_token_node",
                        "label": "Legacy Token Rotation",
                        "source_file": old_note.rel_path,
                        "community": "Auth",
                    },
                ],
                "links": [
                    {"source": "token_rotation_concept", "target": "pkce_guard"},
                ],
            }
        ),
        encoding="utf-8",
    )

    hybrid = HybridSearchEngine(indexer, bridge)
    merged = hybrid.query("token rotation", limit=8)

    matching_note_hits = [h for h in merged if h.rel_path == note.rel_path]
    assert len(matching_note_hits) == 1
    hit = matching_note_hits[0]
    current_hit = next(h for h in merged if h.rel_path == current_note.rel_path)
    assert hit.note_id == note.frontmatter.id
    assert hit.source == "hybrid"
    # RRF dual match strictly outranks single-source Tier 1 hit in the same merged result.
    assert hit.score > current_hit.score
    assert hit.score == round((1 / 61) + (1 / 61), 6) or hit.score > (1 / 61)
    assert "oauth-service" in hit.links
    assert "pkce_guard" in hit.links

    # Superseded status, snippet label, and downranking are preserved after RRF fusion.
    old_hit = next(h for h in merged if h.rel_path == old_note.rel_path)
    assert old_hit.status == "superseded"
    assert "[superseded]" in old_hit.snippet.lower()
    assert old_hit.score < current_hit.score < hit.score
    assert merged.index(old_hit) > merged.index(current_hit)


def test_normalize_source_file_strips_windows_vault_prefix_with_nested_content_dir(
    tmp_vault: Path,
) -> None:
    config = BrainConfig(vault_path=tmp_vault)
    ollama = OllamaClient(host=config.ollama_host, model=config.ollama_model)
    bridge = GraphifyBridge(config, ollama)

    nested_rel = "knowledge/guides/active/foo.md"
    win_abs = str(tmp_vault.resolve() / "knowledge" / "guides" / "active" / "foo.md").replace("/", "\\")
    assert bridge._normalize_source_file(win_abs) == nested_rel
    # Also handle uppercase/lowercase drive-letter and path casing differences.
    assert bridge._normalize_source_file(win_abs.lower()) == nested_rel


def test_hybrid_rrf_scale_and_superseded_graphify_hits(tmp_vault: Path) -> None:
    store = VaultStore(tmp_vault)
    strong_tier1_note = store.save_knowledge(
        title="Cache Invalidation Strategy",
        category="infra",
        content="Detailed cache invalidation guide with Redis pubsub.",
        agent="claude",
    )
    old_graph_only = store.save_knowledge(
        title="Old Queue",
        category="infra",
        content="Obsolete polling mechanism.",
        agent="claude",
    )
    store.save_knowledge(
        title="New Queue",
        category="infra",
        content="Modern event queue.",
        agent="claude",
        supersedes=old_graph_only.frontmatter.id,
    )

    indexer = Tier1Indexer(store)
    indexer.sync_cache()

    config = BrainConfig(vault_path=tmp_vault)
    ollama = OllamaClient(host=config.ollama_host, model=config.ollama_model)
    bridge = GraphifyBridge(config, ollama)

    bridge.graph_path.parent.mkdir(parents=True, exist_ok=True)
    bridge.graph_path.write_text(
        json.dumps(
            {
                "nodes": [
                    {
                        "id": "cache_node",
                        "label": "Cache Invalidation",
                        "source_file": "knowledge/infra/other-cache.md",
                        "community": "Infra",
                    },
                    {
                        # No match in Tier 1 query for "invalidation"; status comes from Tier 1 DB.
                        "id": "old_queue_node",
                        "label": "Cache Invalidation Legacy Queue",
                        "source_file": old_graph_only.rel_path,
                        "community": "Infra",
                    },
                    {
                        # Superseded status directly on the Graphify node (not in vault).
                        "id": "deprecated_cache_node",
                        "label": "Cache Invalidation V0",
                        "source_file": "knowledge/infra/cache-v0.md",
                        "community": "Infra",
                        "status": "superseded",
                    },
                ],
                "links": [],
            }
        ),
        encoding="utf-8",
    )

    # Direct query_graph() penalizes and prefixes nodes marked superseded in graph.json.
    graph_hits = bridge.query_graph("cache invalidation", limit=8)
    v0_graph = next(h for h in graph_hits if h.note_id == "deprecated_cache_node")
    active_graph = next(h for h in graph_hits if h.note_id == "cache_node")
    assert v0_graph.status == "superseded"
    assert v0_graph.snippet.lower().startswith("[superseded] ")
    assert v0_graph.score < active_graph.score

    # Hybrid RRF keeps single-source Tier 1 rank-1 competitive with Graphify rank-1
    # (not crushed by Graphify's raw 0..6.1 scale) and penalizes both superseded Graphify-only hits.
    hybrid = HybridSearchEngine(indexer, bridge)
    merged = hybrid.query("cache invalidation", limit=8)

    t1_hit = next(h for h in merged if h.note_id == strong_tier1_note.frontmatter.id)
    g_active = next(h for h in merged if h.note_id == "cache_node")
    g_db_superseded = next(h for h in merged if h.note_id == "old_queue_node")
    g_node_superseded = next(h for h in merged if h.note_id == "deprecated_cache_node")

    assert t1_hit.score == round(1 / 61, 6)
    assert g_active.score == round(1 / 61, 6)

    for sup_hit in (g_db_superseded, g_node_superseded):
        assert sup_hit.status == "superseded"
        assert sup_hit.snippet.lower().startswith("[superseded] ")
        assert sup_hit.score < t1_hit.score
        assert sup_hit.score < g_active.score
        assert merged.index(sup_hit) > merged.index(t1_hit)
        assert merged.index(sup_hit) > merged.index(g_active)


def test_graphify_reindex_preserves_dirty_when_graph_missing_or_invalid_and_empty_api_key(
    tmp_vault: Path, monkeypatch
) -> None:
    store = VaultStore(tmp_vault)
    store.save_knowledge("Dirty Check", "ops", "Verify graph.json check.", agent="claude")

    dirty_marker = tmp_vault / "_index" / ".cache" / "graphify.dirty"
    dirty_marker.parent.mkdir(parents=True, exist_ok=True)
    dirty_marker.write_text("dirty\n", encoding="utf-8")

    config = BrainConfig(vault_path=tmp_vault)
    ollama = OllamaClient(host=config.ollama_host, model=config.ollama_model)
    bridge = GraphifyBridge(config, ollama)
    monkeypatch.setattr(ollama, "is_available", lambda: True)
    monkeypatch.setenv("OLLAMA_API_KEY", "")

    observed_api_keys: list[str] = []

    def fake_missing_graph(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        observed_api_keys.append(kwargs["env"]["OLLAMA_API_KEY"])
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_missing_graph)
    missing_res = bridge.reindex()
    assert missing_res["status"] == "error"
    assert missing_res["reason"] == "graph_missing_or_invalid"
    assert dirty_marker.exists()
    assert observed_api_keys == ["ollama"]

    def fake_invalid_graph(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        out_dir = Path(cmd[cmd.index("--out") + 1])
        graph_out = out_dir / "graphify-out" / "graph.json"
        graph_out.parent.mkdir(parents=True, exist_ok=True)
        graph_out.write_text("{corrupt json", encoding="utf-8")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_invalid_graph)
    invalid_res = bridge.reindex()
    assert invalid_res["status"] == "error"
    assert invalid_res["reason"] == "graph_missing_or_invalid"
    assert dirty_marker.exists()


def test_cli_reindex_echoes_graphify_export_warnings(
    tmp_vault: Path, monkeypatch
) -> None:
    from typer.testing import CliRunner

    from brain_wiki.cli import app

    monkeypatch.setenv("BRAIN_VAULT_PATH", str(tmp_vault))
    monkeypatch.setattr(
        GraphifyBridge,
        "reindex",
        lambda self, force=False: {
            "status": "ok",
            "nodes": 2,
            "edges": 1,
            "warnings": ["cluster-only failed (exit 1): boom", "export html failed: timeout"],
        },
    )

    res = CliRunner().invoke(app, ["reindex"])
    assert res.exit_code == 0, res.output
    assert "Tier 2 Graphify rebuilt (2 nodes, 1 edges)." in res.output
    assert "cluster-only failed (exit 1): boom" in res.output
    assert "export html failed: timeout" in res.output
