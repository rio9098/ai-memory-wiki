"""Scoped Graphify CLI bridge with mtime hot-reload and hybrid Tier 1 search."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from brain_wiki.config import BrainConfig
from brain_wiki.indexer import Tier1Indexer
from brain_wiki.llm_client import LLMClient, _is_loopback_url
from brain_wiki.models import NoteType, SearchHit

_CONTENT_DIRS: tuple[str, ...] = ("active", "tasks", "projects", "knowledge", "raw")
_FOLDER_TO_TYPE: dict[str, NoteType] = {
    "active": "active-task",
    "tasks": "task",
    "projects": "project",
    "knowledge": "knowledge",
    "raw": "raw",
}
_STAGING_PREFIX = "brain-wiki-graphify-"
# Local models can spend minutes on one request before Graphify splits it and retries.
_DEFAULT_SUBPROCESS_TIMEOUT_S = 1800.0
_STDERR_TAIL_CHARS = 1000
_SNIPPET_MAX_CHARS = 200
_RRF_K = 60
_SUPERSEDED_PENALTY = 0.25
# Graphify packs up to 60k tokens per request by default, which overflows local model context windows.
_LOCAL_TOKEN_BUDGET = 6000

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:/")
_STAGING_DIR_RE = re.compile(r"/brain-wiki-graphify-[^/]+/(.+)$")
_CONTENT_DIR_RE = re.compile(r"(?:^|/)(active|tasks|projects|knowledge|raw)/")
_DATED_BACKUP_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _resolve_graphify_bin() -> str:
    """Locate the ``graphify`` CLI next to the active Python interpreter, then on PATH."""
    py_path = Path(sys.executable)
    for name in ("graphify.exe", "graphify"):
        candidate = py_path.with_name(name)
        if candidate.is_file():
            return str(candidate)

    found = shutil.which("graphify")
    if found:
        return found
    raise FileNotFoundError("Could not locate 'graphify' executable in virtualenv or PATH.")


def _stem_token(token: str) -> str:
    """Apply lightweight suffix stripping so e.g. 'caching' and 'cache' align."""
    low = token.lower()
    for suffix in ("ing", "ed", "es", "s", "e"):
        if low.endswith(suffix) and len(low) - len(suffix) >= 3:
            return low[: -len(suffix)]
    return low


def _tokenize(text: str) -> list[str]:
    seen: set[str] = set()
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        low = raw.lower()
        if low not in seen:
            seen.add(low)
            tokens.append(low)
    return tokens


def _match_field_score(query_tokens: list[str], query_stems: list[str], text: str, weight: float) -> float:
    if not text or not query_tokens:
        return 0.0
    field_tokens = set(_TOKEN_RE.findall(text.lower()))
    if not field_tokens:
        return 0.0
    field_stems = {_stem_token(tok) for tok in field_tokens}

    exact_hits = sum(1 for tok in query_tokens if tok in field_tokens)
    stem_hits = sum(
        1
        for tok, stem in zip(query_tokens, query_stems)
        if tok not in field_tokens and stem in field_stems
    )
    if exact_hits == 0 and stem_hits == 0:
        return 0.0
    return weight * ((exact_hits + 0.7 * stem_hits) / len(query_tokens))


def _infer_note_type(rel_path: str) -> NoteType:
    if not rel_path:
        return "knowledge"
    top = rel_path.split("/", 1)[0].lower()
    return _FOLDER_TO_TYPE.get(top, "knowledge")


def _truncate(text: str, max_chars: int = _SNIPPET_MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def _dedupe_preserve_order(items: list[str], exclude: str = "") -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    excluded = exclude.lower()
    for item in items:
        clean = item.strip()
        if not clean:
            continue
        key = clean.lower()
        if key == excluded or key in seen:
            continue
        seen.add(key)
        result.append(clean)
    return result


def _hit_dedup_key(hit: SearchHit) -> str:
    rel = hit.rel_path.replace("\\", "/").strip().lower()
    return rel if rel else hit.note_id.strip().lower()


def _ensure_superseded_prefix(snippet: str) -> str:
    if snippet.lower().startswith("[superseded]"):
        return snippet
    return f"[superseded] {snippet}" if snippet else "[superseded]"


def _coerce_node_id(value: object) -> str:
    if value is None or isinstance(value, (dict, list, bool)):
        return ""
    return str(value).strip()


class GraphifyBridge:
    """Manages scoped ``graphify extract`` runs and mtime-hot-reloaded ``graph.json`` queries."""

    def __init__(
        self,
        config: BrainConfig,
        ollama: LLMClient,
        subprocess_timeout: float = _DEFAULT_SUBPROCESS_TIMEOUT_S,
    ) -> None:
        self.config = config
        self.ollama = ollama
        self.llm = ollama
        self.subprocess_timeout = subprocess_timeout
        self.graph_path: Path = config.vault_path / "_index" / "graphify-out" / "graph.json"
        self._dirty_marker: Path = config.vault_path / "_index" / ".cache" / "graphify.dirty"

        self._lock = threading.Lock()
        self._cached_sig: tuple[int, int] | None = None
        self._cached_nodes: dict[str, dict[str, Any]] = {}
        self._cached_neighbors: dict[str, set[str]] = {}
        self._cached_edge_count: int = 0

    def _normalize_source_file(self, raw_source: object) -> str:
        if not isinstance(raw_source, str):
            return ""
        normalized = raw_source.strip().replace("\\", "/")
        if not normalized:
            return ""

        is_abs = normalized.startswith("/") or bool(_WIN_DRIVE_RE.match(normalized))
        if not is_abs:
            while normalized.startswith("./"):
                normalized = normalized[2:]
            for folder in _CONTENT_DIRS:
                if normalized.startswith(f"{folder}/"):
                    return normalized

        vault_posix = self.config.vault_path.resolve().as_posix().rstrip("/")
        vault_prefix = vault_posix + "/"
        if normalized[: len(vault_prefix)].lower() == vault_prefix.lower():
            return normalized[len(vault_prefix) :]

        staging_match = _STAGING_DIR_RE.search(normalized)
        if staging_match:
            return staging_match.group(1).lstrip("/")

        matches = list(_CONTENT_DIR_RE.finditer(normalized))
        if matches:
            last = matches[-1]
            return normalized[last.start(1) :]

        return normalized.lstrip("/")

    def _stage_content_dirs(self, staging_root: Path) -> int:
        vault_root = self.config.vault_path.resolve()
        staged_count = 0
        for folder in _CONTENT_DIRS:
            src_dir = vault_root / folder
            if not src_dir.is_dir():
                continue
            for md_path in sorted(src_dir.rglob("*.md")):
                if not md_path.is_file() or ".tmp." in md_path.name:
                    continue
                resolved = md_path.resolve()
                if not resolved.is_relative_to(src_dir.resolve()):
                    continue
                rel = resolved.relative_to(vault_root)
                dest = staging_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(resolved, dest)
                staged_count += 1
        return staged_count

    def _provider(self) -> str:
        raw = getattr(self.llm, "provider", "ollama")
        return str(raw).strip().lower() if isinstance(raw, str) and raw.strip() else "ollama"

    def _is_local_openai(self, provider: str) -> bool:
        """An OpenAI-compatible server on this computer, such as LM Studio or llama.cpp."""
        base_url = getattr(self.llm, "base_url", None) or self.config.llm_base_url
        return provider == "openai" and _is_loopback_url(str(base_url or ""))

    def _token_budget(self, provider: str) -> int | None:
        """Tokens per Graphify request, or None to keep Graphify's own default."""
        if self.config.llm_token_budget is not None:
            return self.config.llm_token_budget
        return _LOCAL_TOKEN_BUDGET if provider == "ollama" or self._is_local_openai(provider) else None

    def _build_subprocess_env(self) -> dict[str, str]:
        env = os.environ.copy()
        provider = self._provider()

        if provider == "ollama":
            raw_host = getattr(self.llm, "host", None) or self.config.ollama_host
            host = str(raw_host).rstrip("/")
            if host.endswith("/v1"):
                ollama_host = host[:-3]
                ollama_base_url = host
            else:
                ollama_host = host
                ollama_base_url = f"{host}/v1"

            keep_alive = getattr(self.llm, "keep_alive", None) or self.config.ollama_keep_alive
            env["OLLAMA_BASE_URL"] = ollama_base_url
            env["OLLAMA_HOST"] = ollama_host
            env["GRAPHIFY_OLLAMA_KEEP_ALIVE"] = str(keep_alive)
            if not env.get("OLLAMA_API_KEY"):
                env["OLLAMA_API_KEY"] = "ollama"
            # Reasoning text eats the output budget and leaves the JSON reply empty.
            env.setdefault("GRAPHIFY_DISABLE_THINKING", "1")
            # A preset hash seed stops Graphify restarting itself, which would drop the launcher's patch.
            env.setdefault("PYTHONHASHSEED", "0")
            return env

        if provider == "openai":
            api_key = getattr(self.llm, "api_key", None) or self.config.llm_api_key
            if api_key:
                env["OPENAI_API_KEY"] = str(api_key)
            if self.llm.model:
                env["OPENAI_MODEL"] = self.llm.model
            base_url = getattr(self.llm, "base_url", None) or self.config.llm_base_url
            cleaned_base = str(base_url).rstrip("/") if base_url else ""
            if cleaned_base and (self.config.llm_base_url or cleaned_base != "https://api.openai.com/v1"):
                env["OPENAI_BASE_URL"] = cleaned_base
            if not env.get("OPENAI_API_KEY") and cleaned_base and _is_loopback_url(cleaned_base):
                env["OPENAI_API_KEY"] = "local"
            return env

        if provider == "anthropic":
            api_key = getattr(self.llm, "api_key", None) or self.config.llm_api_key
            if api_key:
                env["ANTHROPIC_API_KEY"] = str(api_key)
            if self.config.llm_base_url:
                env["ANTHROPIC_BASE_URL"] = self.config.llm_base_url.rstrip("/")
            return env

        if provider == "gemini":
            api_key = getattr(self.llm, "api_key", None) or self.config.llm_api_key
            if api_key:
                env["GEMINI_API_KEY"] = str(api_key)
                env["GOOGLE_API_KEY"] = str(api_key)
            if self.config.llm_base_url:
                env["GEMINI_BASE_URL"] = self.config.llm_base_url.rstrip("/")
            return env

        return env

    def _ensure_loaded(self) -> bool:
        with self._lock:
            try:
                stat = self.graph_path.stat()
            except OSError:
                self._cached_sig = None
                self._cached_nodes = {}
                self._cached_neighbors = {}
                self._cached_edge_count = 0
                return False

            sig = (stat.st_mtime_ns, stat.st_size)
            if sig == self._cached_sig:
                return bool(self._cached_nodes)

            try:
                data = json.loads(self.graph_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                self._cached_sig = sig
                self._cached_nodes = {}
                self._cached_neighbors = {}
                self._cached_edge_count = 0
                return False

            if not isinstance(data, dict) or not isinstance(data.get("nodes"), list):
                self._cached_sig = sig
                self._cached_nodes = {}
                self._cached_neighbors = {}
                self._cached_edge_count = 0
                return False

            raw_edges = data.get("links")
            if not isinstance(raw_edges, list):
                alt_edges = data.get("edges")
                raw_edges = alt_edges if isinstance(alt_edges, list) else []

            nodes_by_id: dict[str, dict[str, Any]] = {}
            for node in data["nodes"]:
                if not isinstance(node, dict):
                    continue
                node_id = _coerce_node_id(node.get("id"))
                if node_id:
                    nodes_by_id[node_id] = node

            neighbors: dict[str, set[str]] = {}
            edge_count = 0
            for edge in raw_edges:
                if not isinstance(edge, dict):
                    continue
                src = _coerce_node_id(edge.get("source"))
                dst = _coerce_node_id(edge.get("target"))
                if not src or not dst:
                    continue
                edge_count += 1
                if src == dst:
                    continue
                neighbors.setdefault(src, set()).add(dst)
                neighbors.setdefault(dst, set()).add(src)

            self._cached_sig = sig
            self._cached_nodes = nodes_by_id
            self._cached_neighbors = neighbors
            self._cached_edge_count = edge_count
            return bool(self._cached_nodes)

    def _cleanup_new_dated_backups(
        self,
        graph_out_dir: Path,
        existing_dated: set[str],
    ) -> None:
        if not graph_out_dir.is_dir():
            return
        for entry in graph_out_dir.iterdir():
            if (
                entry.is_dir()
                and _DATED_BACKUP_DIR_RE.match(entry.name)
                and entry.name not in existing_dated
            ):
                shutil.rmtree(entry, ignore_errors=True)

    def _run_optional_exports(
        self,
        graphify_bin: str,
        out_dir: Path,
        env: dict[str, str],
        existing_dated: set[str] | None = None,
    ) -> list[str]:
        """Regenerate GRAPH_REPORT.md and graph.html as best-effort post-extract steps."""
        if not self.graph_path.is_file():
            return []

        warnings: list[str] = []
        graph_out_dir = self.graph_path.parent
        baseline_dated = (
            existing_dated
            if existing_dated is not None
            else {
                entry.name
                for entry in graph_out_dir.iterdir()
                if entry.is_dir() and _DATED_BACKUP_DIR_RE.match(entry.name)
            }
        )

        cluster_cmd = [
            graphify_bin,
            "cluster-only",
            str(out_dir),
            "--no-label",
            "--no-viz",
            "--graph",
            str(self.graph_path),
        ]
        try:
            proc = subprocess.run(
                cluster_cmd,
                cwd=str(out_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.subprocess_timeout,
                shell=False,
                check=False,
            )
            if proc.returncode != 0:
                tail = (proc.stderr or "")[-_STDERR_TAIL_CHARS:].strip()
                warnings.append(f"cluster-only failed (exit {proc.returncode}): {tail}")
        except (subprocess.TimeoutExpired, OSError) as exc:
            warnings.append(f"cluster-only failed: {str(exc)[-_STDERR_TAIL_CHARS:]}")
        finally:
            self._cleanup_new_dated_backups(graph_out_dir, baseline_dated)

        html_cmd = [
            graphify_bin,
            "export",
            "html",
            "--graph",
            str(self.graph_path),
        ]
        try:
            proc = subprocess.run(
                html_cmd,
                cwd=str(out_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.subprocess_timeout,
                shell=False,
                check=False,
            )
            if proc.returncode != 0:
                tail = (proc.stderr or "")[-_STDERR_TAIL_CHARS:].strip()
                warnings.append(f"export html failed (exit {proc.returncode}): {tail}")
        except (subprocess.TimeoutExpired, OSError) as exc:
            warnings.append(f"export html failed: {str(exc)[-_STDERR_TAIL_CHARS:]}")

        return warnings

    def reindex(self, force: bool = False) -> dict[str, object]:
        """Run scoped ``graphify extract`` over only the 5 Markdown content directories."""
        provider = self._provider()
        if provider == "none":
            return {
                "status": "skipped",
                "reason": "llm_disabled",
                "graph_path": str(self.graph_path),
                "nodes": 0,
                "edges": 0,
                "returncode": None,
                "stderr_tail": "",
            }

        if not self.llm.is_available():
            return {
                "status": "skipped",
                "reason": "ollama_offline" if provider == "ollama" else "llm_unconfigured",
                "graph_path": str(self.graph_path),
                "nodes": 0,
                "edges": 0,
                "returncode": None,
                "stderr_tail": "",
            }

        try:
            graphify_bin = _resolve_graphify_bin()
        except FileNotFoundError as exc:
            return {
                "status": "error",
                "reason": "graphify_not_found",
                "graph_path": str(self.graph_path),
                "nodes": 0,
                "edges": 0,
                "returncode": None,
                "stderr_tail": str(exc)[-_STDERR_TAIL_CHARS:],
            }

        backend_args_map: dict[str, list[str]] = {
            "ollama": ["--backend", "ollama", "--model", self.llm.model, "--max-concurrency", "1"],
            "openai": ["--backend", "openai", "--model", self.llm.model],
            "anthropic": ["--backend", "claude", "--model", self.llm.model],
            "gemini": ["--backend", "gemini", "--model", self.llm.model],
        }
        backend_args = backend_args_map.get(provider)
        if backend_args is None:
            return {
                "status": "error",
                "reason": "unsupported_provider",
                "graph_path": str(self.graph_path),
                "nodes": 0,
                "edges": 0,
                "returncode": None,
                "stderr_tail": f"Unsupported Graphify provider: {provider!r}",
            }

        token_budget = self._token_budget(provider)
        if self._is_local_openai(provider):
            # Local servers queue or split their context across Graphify's four parallel requests.
            backend_args = [*backend_args, "--max-concurrency", "1"]
        if token_budget is not None:
            backend_args = [*backend_args, "--token-budget", str(token_budget)]

        out_dir = self.config.vault_path / "_index"
        graph_out_dir = self.graph_path.parent
        existing_dated = (
            {
                entry.name
                for entry in graph_out_dir.iterdir()
                if entry.is_dir() and _DATED_BACKUP_DIR_RE.match(entry.name)
            }
            if graph_out_dir.is_dir()
            else set()
        )
        env = self._build_subprocess_env()

        with tempfile.TemporaryDirectory(prefix=_STAGING_PREFIX) as tmp_dir:
            staging_root = Path(tmp_dir)
            staged_count = self._stage_content_dirs(staging_root)
            if staged_count == 0:
                return {
                    "status": "skipped",
                    "reason": "no_markdown_files",
                    "graph_path": str(self.graph_path),
                    "nodes": 0,
                    "edges": 0,
                    "returncode": None,
                    "stderr_tail": "",
                }

            # Ollama goes through the launcher, which turns on JSON output mode.
            # -P: without it, -m would import from the caller's working directory first.
            launcher = (
                [sys.executable, "-P", "-m", "brain_wiki.graphify_launcher"] if provider == "ollama" else [graphify_bin]
            )
            cmd = [
                *launcher,
                "extract",
                str(staging_root),
                *backend_args,
                "--out",
                str(out_dir),
            ]
            if force:
                cmd.append("--force")

            try:
                proc = subprocess.run(
                    cmd,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.subprocess_timeout,
                    shell=False,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                return {
                    "status": "error",
                    "reason": "subprocess_failed",
                    "graph_path": str(self.graph_path),
                    "nodes": 0,
                    "edges": 0,
                    "returncode": None,
                    "stderr_tail": str(exc)[-_STDERR_TAIL_CHARS:],
                }

        stderr_tail = (proc.stderr or "")[-_STDERR_TAIL_CHARS:]
        if proc.returncode != 0:
            self._cleanup_new_dated_backups(graph_out_dir, existing_dated)
            return {
                "status": "error",
                "reason": "graphify_failed",
                "graph_path": str(self.graph_path),
                "nodes": 0,
                "edges": 0,
                "returncode": proc.returncode,
                "stderr_tail": stderr_tail,
            }

        if not self.graph_path.exists() or not self._ensure_loaded():
            self._cleanup_new_dated_backups(graph_out_dir, existing_dated)
            return {
                "status": "error",
                "reason": "graph_missing_or_invalid",
                "graph_path": str(self.graph_path),
                "nodes": 0,
                "edges": 0,
                "returncode": proc.returncode,
                "stderr_tail": stderr_tail,
            }

        warnings = self._run_optional_exports(graphify_bin, out_dir, env, existing_dated)
        self._cleanup_new_dated_backups(graph_out_dir, existing_dated)
        self._dirty_marker.unlink(missing_ok=True)
        self._ensure_loaded()
        with self._lock:
            node_count = len(self._cached_nodes)
            edge_count = self._cached_edge_count

        return {
            "status": "ok",
            "graph_path": str(self.graph_path),
            "nodes": node_count,
            "edges": edge_count,
            "returncode": proc.returncode,
            "stderr_tail": stderr_tail,
            "warnings": warnings,
        }

    def query_graph(
        self,
        query: str,
        scope: str | None = None,
        limit: int = 8,
    ) -> list[SearchHit]:
        """Query the hot-reloaded Graphify knowledge graph; return ``[]`` when unavailable."""
        if limit <= 0:
            return []
        query_tokens = _tokenize(query)
        if not query_tokens:
            return []
        query_stems = [_stem_token(tok) for tok in query_tokens]

        if not self._ensure_loaded():
            return []

        scope_clean = scope.strip() if scope and scope.strip() else None

        with self._lock:
            nodes_snapshot = dict(self._cached_nodes)
            neighbors_snapshot = {k: sorted(v) for k, v in self._cached_neighbors.items()}

        hits: list[SearchHit] = []
        for node_id, node in nodes_snapshot.items():
            rel_path = self._normalize_source_file(node.get("source_file"))
            note_type = _infer_note_type(rel_path)
            if scope_clean is not None and note_type != scope_clean:
                continue

            raw_label = node.get("label")
            label = str(raw_label).strip() if raw_label not in (None, "") else node_id
            community = node.get("community")
            community_text = str(community).strip() if community not in (None, "") else ""

            neighbor_ids = [nid for nid in neighbors_snapshot.get(node_id, []) if nid != node_id]
            neighbor_labels = [
                str(nodes_snapshot[nid].get("label") or nid).strip()
                if nid in nodes_snapshot
                else nid
                for nid in neighbor_ids
            ]

            score = (
                _match_field_score(query_tokens, query_stems, label, 2.5)
                + _match_field_score(query_tokens, query_stems, node_id, 1.5)
                + _match_field_score(query_tokens, query_stems, rel_path, 1.0)
                + _match_field_score(query_tokens, query_stems, community_text, 0.5)
                + _match_field_score(query_tokens, query_stems, " ".join(neighbor_labels), 0.35)
                + _match_field_score(query_tokens, query_stems, " ".join(neighbor_ids), 0.25)
            )
            if score <= 0:
                continue

            parts = [label]
            if community_text:
                parts.append(f"(community: {community_text})")
            if neighbor_labels:
                parts.append(f"— neighbors: {', '.join(neighbor_labels[:5])}")
            snippet = _truncate(" ".join(parts))

            raw_status = node.get("status")
            status = (
                str(raw_status).strip().lower()
                if isinstance(raw_status, str) and raw_status.strip()
                else "active"
            )
            if status == "superseded":
                score *= _SUPERSEDED_PENALTY
                snippet = _ensure_superseded_prefix(snippet)

            hits.append(
                SearchHit(
                    note_id=node_id,
                    rel_path=rel_path,
                    title=label,
                    note_type=note_type,
                    status=status,
                    score=round(score, 6),
                    snippet=snippet,
                    source="graphify",
                    links=neighbor_ids,
                )
            )

        hits.sort(key=lambda h: (-h.score, h.note_id))
        return hits[:limit]


class HybridSearchEngine:
    """Merges Tier 1 FTS5/wikilink results with hot-reloaded Graphify hits using RRF."""

    def __init__(self, indexer: Tier1Indexer, graphify: GraphifyBridge) -> None:
        self.indexer = indexer
        self.graphify = graphify

    def _lookup_index_statuses(self, graph_hits: list[SearchHit]) -> tuple[dict[str, str], dict[str, str]]:
        """Look up authoritative note statuses from Tier 1 SQLite cache for Graphify-only hits."""
        cache_path = self.indexer.cache_path
        if not graph_hits or not cache_path.is_file():
            return {}, {}

        rel_keys = sorted(
            {
                h.rel_path.replace("\\", "/").strip().lower()
                for h in graph_hits
                if h.rel_path and h.rel_path.strip()
            }
        )
        id_keys = sorted(
            {
                h.note_id.strip().lower()
                for h in graph_hits
                if h.note_id and h.note_id.strip()
            }
        )
        if not rel_keys and not id_keys:
            return {}, {}

        by_rel: dict[str, str] = {}
        by_id: dict[str, str] = {}
        try:
            with contextlib.closing(sqlite3.connect(str(cache_path))) as conn:
                if rel_keys:
                    placeholders = ", ".join("?" for _ in rel_keys)
                    rows = conn.execute(
                        f"SELECT LOWER(rel_path), status FROM notes_fts WHERE LOWER(rel_path) IN ({placeholders})",
                        rel_keys,
                    ).fetchall()
                    for rel_path, status in rows:
                        if isinstance(rel_path, str) and isinstance(status, str):
                            by_rel[rel_path] = status.strip().lower()
                if id_keys:
                    placeholders = ", ".join("?" for _ in id_keys)
                    rows = conn.execute(
                        f"SELECT LOWER(note_id), status FROM notes_fts WHERE LOWER(note_id) IN ({placeholders})",
                        id_keys,
                    ).fetchall()
                    for note_id, status in rows:
                        if isinstance(note_id, str) and isinstance(status, str):
                            by_id[note_id] = status.strip().lower()
        except (sqlite3.DatabaseError, OSError):
            return {}, {}

        return by_rel, by_id

    def query(
        self,
        query: str,
        scope: str | None = None,
        limit: int = 8,
    ) -> list[SearchHit]:
        """Run Tier 1 + Graphify search with Reciprocal Rank Fusion and superseded downranking."""
        if limit <= 0:
            return []

        fetch_limit = max(limit * 2, 16)
        tier1_hits = self.indexer.search(query, scope=scope, limit=fetch_limit)
        graph_hits = self.graphify.query_graph(query, scope=scope, limit=fetch_limit)

        if not graph_hits:
            return tier1_hits[:limit]

        # Collapse multiple Graphify concept nodes referencing the same note before ranking.
        grouped_graph: dict[str, list[SearchHit]] = {}
        for g_hit in graph_hits:
            grouped_graph.setdefault(_hit_dedup_key(g_hit), []).append(g_hit)

        ranked_graph_keys: list[str] = list(grouped_graph.keys())
        graph_rank_by_key = {key: idx for idx, key in enumerate(ranked_graph_keys, start=1)}
        tier1_rank_by_key = {_hit_dedup_key(hit): idx for idx, hit in enumerate(tier1_hits, start=1)}

        graph_only_hits: list[SearchHit] = []
        for key in ranked_graph_keys:
            if key not in tier1_rank_by_key:
                graph_only_hits.extend(grouped_graph[key])
        statuses_by_rel, statuses_by_id = self._lookup_index_statuses(graph_only_hits)

        merged: list[SearchHit] = []
        seen_keys: set[str] = set()

        for t1_hit in tier1_hits:
            key = _hit_dedup_key(t1_hit)
            seen_keys.add(key)
            t1_rank = tier1_rank_by_key[key]
            rrf_score = 1.0 / (_RRF_K + t1_rank)

            matching_graph = grouped_graph.get(key)
            source = t1_hit.source
            links = list(t1_hit.links)
            if matching_graph:
                g_rank = graph_rank_by_key[key]
                rrf_score += 1.0 / (_RRF_K + g_rank)
                source = "hybrid"
                for g in matching_graph:
                    links.extend(g.links)
                links = _dedupe_preserve_order(links, exclude=t1_hit.note_id)

            snippet = t1_hit.snippet
            if t1_hit.status.lower() == "superseded":
                rrf_score *= _SUPERSEDED_PENALTY
                snippet = _ensure_superseded_prefix(snippet)

            merged.append(
                t1_hit.model_copy(
                    update={
                        "score": round(rrf_score, 6),
                        "source": source,
                        "snippet": snippet,
                        "links": links,
                    }
                )
            )

        for key in ranked_graph_keys:
            if key in seen_keys:
                continue
            g_hits = sorted(grouped_graph[key], key=lambda h: (-h.score, h.note_id))
            best = g_hits[0]
            combined_links: list[str] = []
            for g in g_hits:
                combined_links.extend(g.links)
            deduped_links = _dedupe_preserve_order(combined_links, exclude=best.note_id)

            rrf_score = 1.0 / (_RRF_K + graph_rank_by_key[key])
            rel_key = best.rel_path.replace("\\", "/").strip().lower()
            id_key = best.note_id.strip().lower()
            resolved_status = (
                statuses_by_rel.get(rel_key)
                or statuses_by_id.get(id_key)
                or best.status.lower()
            )
            snippet = best.snippet
            if resolved_status == "superseded":
                rrf_score *= _SUPERSEDED_PENALTY
                snippet = _ensure_superseded_prefix(snippet)

            merged.append(
                best.model_copy(
                    update={
                        "status": resolved_status,
                        "score": round(rrf_score, 6),
                        "snippet": snippet,
                        "links": deduped_links,
                    }
                )
            )

        merged.sort(key=lambda h: (-h.score, h.note_id))
        return merged[:limit]
