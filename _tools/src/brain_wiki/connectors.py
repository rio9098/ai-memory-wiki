"""Declarative multi-agent connector manager driven by ``_schema/agents.yaml``."""

from __future__ import annotations

import json
import os
import re
import shutil
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml

from brain_wiki.config import BrainConfig
from brain_wiki.vault import _replace_with_retry, _unique_temp_path

_SERVER_KEY_DEFAULT = "ai-brain"
_YAML_SERVER_KEY_DEFAULT = "ai_brain"
_MD_START = "<!-- ai-brain:start -->"
_MD_END = "<!-- ai-brain:end -->"
_TOML_START = "# ai-brain:start"
_TOML_END = "# ai-brain:end"
_CLAUDE_HOOK_SIG = "brain hook claude-"
_ANTIGRAVITY_HOOK_KEY = "ai-brain"
_DEFAULT_HTTP_URL = "http://host.docker.internal:8765/mcp"


def _backup_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _backup_file(path: Path) -> Path:
    stamp = _backup_timestamp()
    candidate = path.with_name(f"{path.name}.bak.{stamp}")
    counter = 2
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak.{stamp}-{counter}")
        counter += 1
    shutil.copy2(path, candidate)
    return candidate


def _format_http_url(raw_url: str, port: int) -> str:
    parts = urlsplit(raw_url)
    if not parts.hostname:
        return raw_url
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    auth = ""
    if parts.username is not None:
        auth = parts.username
        if parts.password is not None:
            auth += f":{parts.password}"
        auth += "@"
    return urlunsplit((parts.scheme, f"{auth}{host}:{port}", parts.path, parts.query, parts.fragment))


def _resolve_uv() -> str:
    return shutil.which("uv") or "uv"


def _upsert_managed_block(
    existing: str,
    block: str,
    start_marker: str,
    end_marker: str,
) -> str:
    pattern = re.compile(
        re.escape(start_marker) + r".*?" + re.escape(end_marker),
        re.DOTALL,
    )
    if pattern.search(existing):
        return pattern.sub(lambda _match: block, existing, count=1)

    if not existing.strip():
        return block + "\n"
    sep = "\n\n" if not existing.endswith("\n\n") else ""
    if existing.endswith("\n") and sep:
        sep = "\n"
    return existing + sep + block + "\n"


def _remove_managed_block(
    existing: str,
    start_marker: str,
    end_marker: str,
) -> str:
    pattern = re.compile(
        r"\n?" + re.escape(start_marker) + r".*?" + re.escape(end_marker) + r"\n?",
        re.DOTALL,
    )
    if not pattern.search(existing):
        return existing
    cleaned = pattern.sub("\n", existing)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip("\n")
    return (cleaned + "\n") if cleaned else ""


# ---------------------------------------------------------------------------
# Comment-preserving JSONC balanced-brace helpers
# ---------------------------------------------------------------------------


def _scan_string_end(text: str, start_quote: int) -> int:
    i = start_quote + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            return i + 1
        i += 1
    raise ValueError("Unterminated string literal in JSONC file.")


def _skip_ws_and_comments(text: str, pos: int) -> int:
    i = pos
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                raise ValueError("Unterminated block comment in JSONC file.")
            i = end + 2
            continue
        break
    return i


def _find_matching_delimiter(text: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            i = _scan_string_end(text, i)
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                raise ValueError("Unterminated block comment in JSONC file.")
            i = end + 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError(f"Unbalanced '{open_ch}' delimiter in JSONC file.")


def _scan_jsonc_value_end(text: str, start: int) -> int:
    ch = text[start]
    if ch == "{":
        return _find_matching_delimiter(text, start, "{", "}") + 1
    if ch == "[":
        return _find_matching_delimiter(text, start, "[", "]") + 1
    if ch == '"':
        return _scan_string_end(text, start)
    i = start
    n = len(text)
    while i < n and text[i] not in ",}] \t\r\n/":
        i += 1
    return i


def _parse_jsonc_object_members(
    text: str,
    obj_open: int,
    obj_close: int,
) -> list[tuple[str, int, int, int]]:
    """Return direct object members as ``(key_name, key_start, val_start, val_end)``."""
    members: list[tuple[str, int, int, int]] = []
    pos = _skip_ws_and_comments(text, obj_open + 1)
    while pos < obj_close:
        if text[pos] == ",":
            pos = _skip_ws_and_comments(text, pos + 1)
            continue
        if text[pos] != '"':
            raise ValueError("Expected quoted property key in JSONC object.")
        key_end = _scan_string_end(text, pos)
        key_name = json.loads(text[pos:key_end])
        colon_pos = _skip_ws_and_comments(text, key_end)
        if colon_pos >= obj_close or text[colon_pos] != ":":
            raise ValueError(f"Expected ':' after key {key_name!r} in JSONC object.")
        val_start = _skip_ws_and_comments(text, colon_pos + 1)
        val_end = _scan_jsonc_value_end(text, val_start)
        members.append((key_name, pos, val_start, val_end))
        pos = _skip_ws_and_comments(text, val_end)
        if pos < obj_close and text[pos] == ",":
            pos = _skip_ws_and_comments(text, pos + 1)
    return members


def _find_comma_between(text: str, start: int, end: int) -> int | None:
    pos = _skip_ws_and_comments(text, start)
    if pos < end and text[pos] == ",":
        return pos
    return None


def _line_indent(text: str, pos: int) -> str:
    line_start = text.rfind("\n", 0, pos)
    if line_start == -1:
        line_start = 0
    else:
        line_start += 1
    prefix = text[line_start:pos]
    return prefix if prefix.strip(" \t") == "" else "  "


def _indent_json_block(obj: dict[str, Any], indent: str) -> str:
    raw = json.dumps(obj, indent=2, ensure_ascii=False)
    lines = raw.splitlines()
    if len(lines) <= 1:
        return raw
    return "\n".join([lines[0], *(indent + line for line in lines[1:])])


def _locate_root_and_mcp_object(
    text: str,
    mcp_key: str,
) -> tuple[int, int, list[tuple[str, int, int, int]], tuple[int, int] | None]:
    root_open = _skip_ws_and_comments(text, 0)
    if root_open >= len(text) or text[root_open] != "{":
        raise ValueError("JSONC config root must be a JSON object.")
    root_close = _find_matching_delimiter(text, root_open, "{", "}")
    root_members = _parse_jsonc_object_members(text, root_open, root_close)
    for name, _k_start, val_start, val_end in root_members:
        if name == mcp_key:
            if text[val_start] != "{":
                raise ValueError(f"JSONC key {mcp_key!r} must be an object.")
            return root_open, root_close, root_members, (val_start, val_end - 1)
    return root_open, root_close, root_members, None


def _has_jsonc_mcp(text: str, mcp_key: str, server_name: str) -> bool:
    if not text.strip():
        return False
    try:
        _, _, _, mcp_span = _locate_root_and_mcp_object(text, mcp_key)
        if mcp_span is None:
            return False
        members = _parse_jsonc_object_members(text, mcp_span[0], mcp_span[1])
        return any(name == server_name for name, _, _, _ in members)
    except ValueError:
        return False


def _upsert_jsonc_mcp(
    text: str,
    mcp_key: str,
    server_name: str,
    entry: dict[str, Any],
) -> str:
    if not text.strip():
        return json.dumps({mcp_key: {server_name: entry}}, indent=2, ensure_ascii=False) + "\n"

    root_open, root_close, root_members, mcp_span = _locate_root_and_mcp_object(text, mcp_key)

    if mcp_span is not None:
        obj_open, obj_close = mcp_span
        members = _parse_jsonc_object_members(text, obj_open, obj_close)
        for name, key_start, _val_start, val_end in members:
            if name == server_name:
                member_indent = _line_indent(text, key_start)
                formatted_entry = _indent_json_block(entry, member_indent)
                replacement = f'"{server_name}": {formatted_entry}'
                return text[:key_start] + replacement + text[val_end:]

        parent_indent = _line_indent(text, obj_close)
        if members:
            last_key_start = members[-1][1]
            last_val_end = members[-1][3]
            member_indent = _line_indent(text, last_key_start)
            formatted_entry = _indent_json_block(entry, member_indent)
            insertion_block = f'\n{member_indent}"{server_name}": {formatted_entry}'
            needs_comma = _find_comma_between(text, last_val_end, obj_close) is None
            close_nl = text.rfind("\n", last_val_end, obj_close)
            insert_at = close_nl if close_nl != -1 else obj_close

            updated = text[:insert_at] + insertion_block + text[insert_at:]
            if needs_comma:
                updated = updated[:last_val_end] + "," + updated[last_val_end:]
            return updated

        member_indent = parent_indent + "  "
        formatted_entry = _indent_json_block(entry, member_indent)
        inner = f'\n{member_indent}"{server_name}": {formatted_entry}\n{parent_indent}'
        return text[: obj_open + 1] + inner + text[obj_close:]

    # Top-level `mcp_key` does not exist yet — insert it cleanly into the root object.
    if root_members:
        last_key_start = root_members[-1][1]
        last_val_end = root_members[-1][3]
        top_indent = _line_indent(text, last_key_start)
        nested_block = _indent_json_block({server_name: entry}, top_indent)
        insertion_block = f'\n{top_indent}"{mcp_key}": {nested_block}'
        needs_comma = _find_comma_between(text, last_val_end, root_close) is None
        close_nl = text.rfind("\n", last_val_end, root_close)
        insert_at = close_nl if close_nl != -1 else root_close

        updated = text[:insert_at] + insertion_block + text[insert_at:]
        if needs_comma:
            updated = updated[:last_val_end] + "," + updated[last_val_end:]
        return updated

    nested_block = _indent_json_block({server_name: entry}, "  ")
    inner = f'\n  "{mcp_key}": {nested_block}\n'
    return text[: root_open + 1] + inner + text[root_close:]


def _remove_jsonc_mcp(text: str, mcp_key: str, server_name: str) -> str:
    if not text.strip():
        return text

    _, _, _, mcp_span = _locate_root_and_mcp_object(text, mcp_key)
    if mcp_span is None:
        return text

    obj_open, obj_close = mcp_span
    members = _parse_jsonc_object_members(text, obj_open, obj_close)
    target_idx = next((idx for idx, item in enumerate(members) if item[0] == server_name), None)
    if target_idx is None:
        return text

    _, key_start, _val_start, val_end = members[target_idx]
    trailing_comma = _find_comma_between(text, val_end, obj_close)

    line_start = text.rfind("\n", 0, key_start)
    prefix_is_ws = line_start != -1 and text[line_start + 1 : key_start].strip(" \t") == ""

    if trailing_comma is not None:
        # Non-final member: delete its line span through the trailing comma (and EOL if blank).
        del_start = line_start + 1 if prefix_is_ws else key_start
        del_end = trailing_comma + 1
        after_pos = del_end
        while after_pos < len(text) and text[after_pos] in " \t":
            after_pos += 1
        if after_pos < len(text) and text[after_pos] == "\n":
            del_end = after_pos + 1
        return text[:del_start] + text[del_end:]

    # Final (or only) member: remove its span cleanly, and drop preceding member's comma if present.
    del_start = line_start if prefix_is_ws else key_start
    del_end = val_end
    if not prefix_is_ws:
        after_pos = del_end
        while after_pos < len(text) and text[after_pos] in " \t":
            after_pos += 1
        if after_pos < len(text) and text[after_pos] == "\n":
            del_end = after_pos

    updated = text[:del_start] + text[del_end:]
    if target_idx > 0:
        prev_val_end = members[target_idx - 1][3]
        leading_comma = _find_comma_between(text, prev_val_end, key_start)
        if leading_comma is not None:
            updated = updated[:leading_comma] + updated[leading_comma + 1 :]
    return updated


# ---------------------------------------------------------------------------
# Managed agent connector manager
# ---------------------------------------------------------------------------


class AgentConnectorManager:
    """Declarative connect/disconnect/status manager backed by ``_schema/agents.yaml``."""

    def __init__(self, config: BrainConfig, home_dir: Path | None = None) -> None:
        self.config = config
        self.home_dir = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()

    @property
    def _tools_dir(self) -> Path:
        return (self.config.vault_path / "_tools").resolve()

    @property
    def _protocol_path(self) -> Path:
        return (self.config.vault_path / "_schema" / "BRAIN_PROTOCOL.md").resolve()

    def _load_registry(self) -> dict[str, dict[str, Any]]:
        registry_path = self.config.vault_path / "_schema" / "agents.yaml"
        if not registry_path.is_file():
            raise FileNotFoundError(f"Agent registry not found: {registry_path}")
        raw = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Invalid agent registry format in {registry_path}")
        return {
            str(key): dict(val)
            for key, val in raw.items()
            if isinstance(key, str) and isinstance(val, dict)
        }

    def _expand_path(self, raw_path: str) -> Path:
        text = raw_path.strip()
        xdg_env = os.environ.get("XDG_CONFIG_HOME", "").strip()
        xdg_base = str(Path(xdg_env)) if xdg_env else str(self.home_dir / ".config")
        text = text.replace("${XDG_CONFIG_HOME}", xdg_base)
        text = text.replace("$XDG_CONFIG_HOME", xdg_base)
        if text == "~":
            return self.home_dir
        if text.startswith("~/") or text.startswith("~\\"):
            return self.home_dir / text[2:]
        return Path(text)

    def _write_if_changed(
        self,
        target: Path,
        content: str,
        *,
        dry_run: bool,
        actions: list[dict[str, str]],
        kind: str,
    ) -> bool:
        existed = target.exists()
        if existed:
            current = target.read_text(encoding="utf-8")
            if current == content:
                return False

        action_name = ("would_update" if existed else "would_create") if dry_run else ("updated" if existed else "created")
        entry: dict[str, str] = {"kind": kind, "path": str(target), "action": action_name}
        if not dry_run:
            if existed:
                backup = _backup_file(target)
                entry["backup"] = str(backup)
            write_target = target.resolve() if target.is_symlink() else target
            write_target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = _unique_temp_path(write_target)
            target_existed = write_target.exists()
            try:
                open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                open_mode = 0o600 if target_existed else 0o666
                fd = os.open(tmp_path, open_flags, open_mode)
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                if target_existed:
                    shutil.copymode(write_target, tmp_path)
                _replace_with_retry(tmp_path, write_target)
            except Exception:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                raise
        actions.append(entry)
        return True

    def _remove_file_if_exists(
        self,
        target: Path,
        *,
        dry_run: bool,
        actions: list[dict[str, str]],
        kind: str,
        prune_empty_parent: bool = False,
    ) -> bool:
        if not target.exists():
            return False
        entry: dict[str, str] = {
            "kind": kind,
            "path": str(target),
            "action": "would_remove" if dry_run else "removed",
        }
        if not dry_run:
            target.unlink()
            if prune_empty_parent:
                parent = target.parent
                try:
                    if parent.is_dir() and not any(parent.iterdir()):
                        parent.rmdir()
                except OSError:
                    pass
        actions.append(entry)
        return True

    def _render_pointer_block(self) -> str:
        return "\n".join(
            [
                _MD_START,
                "## Shared AI Memory (`ai-brain`)",
                (
                    "Use the `ai-brain` MCP server for persistent cross-agent memory: call `brain_resume` "
                    "at session start or on handoff, `brain_start_task` for non-trivial work, "
                    "`brain_checkpoint` after meaningful milestones, `brain_query` before assuming past "
                    "decisions, and `brain_complete_task` / `brain_save_knowledge` when finishing. "
                    f"Never overwrite `raw/` or store secrets. Full protocol: `{self._protocol_path}`."
                ),
                _MD_END,
            ]
        )

    def _render_skill_markdown(self) -> str:
        if self._protocol_path.is_file():
            protocol = self._protocol_path.read_text(encoding="utf-8").strip()
        else:
            protocol = (
                "# AI Brain Protocol\n\n"
                "Call `brain_resume` at session start, `brain_checkpoint` at milestones, "
                "and `brain_complete_task` when done."
            )
        return "\n".join(
            [
                "---",
                "name: ai-brain",
                "description: Shared lifelong Obsidian AI memory wiki for cross-agent task handoffs, checkpoints, and knowledge retrieval.",
                "---",
                "",
                protocol,
                "",
            ]
        )

    def _build_mcp_args(self) -> list[str]:
        return [
            "run",
            "--no-sync",
            "--directory",
            str(self._tools_dir),
            "python",
            "-m",
            "brain_wiki.mcp_server",
            "--transport",
            "stdio",
        ]

    def _hook_command(self, event: str) -> str:
        uv_bin = _resolve_uv()
        return f'"{uv_bin}" run --no-sync --directory "{self._tools_dir}" brain hook {event}'

    def _resolved_http_url(self, spec: dict[str, Any]) -> str:
        raw_url = str(spec.get("http_url") or _DEFAULT_HTTP_URL)
        return _format_http_url(raw_url, self.config.http_port)

    def _render_hermes_snippet(self, agent: str, spec: dict[str, Any]) -> str:
        mcp_key = str(spec.get("mcp_key") or "mcp_servers")
        server_name = str(spec.get("server_name") or _YAML_SERVER_KEY_DEFAULT)
        http_url = self._resolved_http_url(spec)
        target_hint = spec.get("mcp_config") or f"~/.{agent}/config.yaml"
        snippet_body = {
            mcp_key: {
                server_name: {
                    "url": http_url,
                    "headers": {
                        "Authorization": "Bearer ${BRAIN_HTTP_TOKEN}",
                    },
                }
            }
        }
        return "\n".join(
            [
                f"# Paste into {target_hint} to connect containerized {spec.get('display_name', agent)}.",
                "# Start the host endpoint with: brain serve --host 0.0.0.0 --allow-docker-bridge",
                "# Ensure BRAIN_HTTP_TOKEN is exported in the container environment (never commit secrets).",
                '# Linux Docker engines: add extra_hosts: ["host.docker.internal:host-gateway"] to compose.yaml.',
                "",
                yaml.safe_dump(snippet_body, sort_keys=False, allow_unicode=True).rstrip(),
                "",
            ]
        )

    def _render_toml_block(self, spec: dict[str, Any]) -> str:
        mcp_key = str(spec.get("mcp_key") or "mcp_servers")
        server_name = str(spec.get("server_name") or _SERVER_KEY_DEFAULT)
        lines = [_TOML_START, f"[{mcp_key}.{server_name}]"]
        if spec.get("transport") == "http":
            url = self._resolved_http_url(spec)
            lines.append(f"url = {json.dumps(url)}")
        else:
            uv_bin = _resolve_uv()
            args = self._build_mcp_args()
            args_toml = ", ".join(json.dumps(arg) for arg in args)
            lines.append(f"command = {json.dumps(uv_bin)}")
            lines.append(f"args = [{args_toml}]")
        lines.append(_TOML_END)
        return "\n".join(lines)

    def _patch_mcp_connect(
        self,
        spec: dict[str, Any],
        *,
        dry_run: bool,
        actions: list[dict[str, str]],
    ) -> None:
        raw_cfg = spec.get("mcp_config")
        if not raw_cfg:
            return
        cfg_path = self._expand_path(str(raw_cfg))
        mcp_format = str(spec.get("mcp_format") or "json_mcpServers")
        transport = str(spec.get("transport") or "stdio")
        uv_bin = _resolve_uv()

        if mcp_format == "json_mcpServers":
            mcp_key = str(spec.get("mcp_key") or "mcpServers")
            server_name = str(spec.get("server_name") or _SERVER_KEY_DEFAULT)
            existing_text = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
            data = json.loads(existing_text) if existing_text.strip() else {}
            if not isinstance(data, dict):
                raise ValueError(f"Expected JSON object in {cfg_path}")
            servers = data.setdefault(mcp_key, {})
            if not isinstance(servers, dict):
                raise ValueError(f"Expected JSON object under {mcp_key!r} in {cfg_path}")
            if transport == "http":
                servers[server_name] = {"url": self._resolved_http_url(spec)}
            else:
                servers[server_name] = {"command": uv_bin, "args": self._build_mcp_args()}
            new_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            self._write_if_changed(cfg_path, new_text, dry_run=dry_run, actions=actions, kind="mcp")
            return

        if mcp_format == "jsonc_mcp":
            mcp_key = str(spec.get("mcp_key") or "mcp")
            server_name = str(spec.get("server_name") or _SERVER_KEY_DEFAULT)
            existing_text = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
            if transport == "http":
                entry: dict[str, Any] = {
                    "type": "remote",
                    "url": self._resolved_http_url(spec),
                    "enabled": True,
                }
            else:
                entry = {
                    "type": "local",
                    "command": [uv_bin, *self._build_mcp_args()],
                    "enabled": True,
                }
            new_text = _upsert_jsonc_mcp(existing_text, mcp_key, server_name, entry)
            self._write_if_changed(cfg_path, new_text, dry_run=dry_run, actions=actions, kind="mcp")
            return

        if mcp_format == "yaml_mcp_servers":
            mcp_key = str(spec.get("mcp_key") or "mcp_servers")
            server_name = str(spec.get("server_name") or _YAML_SERVER_KEY_DEFAULT)
            existing_text = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
            loaded = yaml.safe_load(existing_text) if existing_text.strip() else {}
            data = {} if loaded is None else loaded
            if not isinstance(data, dict):
                raise ValueError(f"Expected YAML mapping in {cfg_path}")
            servers = data.setdefault(mcp_key, {})
            if not isinstance(servers, dict):
                raise ValueError(f"Expected YAML mapping under {mcp_key!r} in {cfg_path}")
            if transport == "http":
                servers[server_name] = {
                    "url": self._resolved_http_url(spec),
                    "headers": {"Authorization": "Bearer ${BRAIN_HTTP_TOKEN}"},
                }
            else:
                servers[server_name] = {"command": uv_bin, "args": self._build_mcp_args()}
            new_text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
            self._write_if_changed(cfg_path, new_text, dry_run=dry_run, actions=actions, kind="mcp")
            return

        if mcp_format == "toml_mcp":
            existing_text = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
            block = self._render_toml_block(spec)
            new_text = _upsert_managed_block(existing_text, block, _TOML_START, _TOML_END)
            self._write_if_changed(cfg_path, new_text, dry_run=dry_run, actions=actions, kind="mcp")
            return

        raise ValueError(f"Unsupported mcp_format {mcp_format!r}")

    def _patch_mcp_disconnect(
        self,
        spec: dict[str, Any],
        *,
        dry_run: bool,
        actions: list[dict[str, str]],
    ) -> None:
        raw_cfg = spec.get("mcp_config")
        if not raw_cfg:
            return
        cfg_path = self._expand_path(str(raw_cfg))
        if not cfg_path.is_file():
            return

        mcp_format = str(spec.get("mcp_format") or "json_mcpServers")
        existing_text = cfg_path.read_text(encoding="utf-8")

        if mcp_format == "json_mcpServers":
            mcp_key = str(spec.get("mcp_key") or "mcpServers")
            server_name = str(spec.get("server_name") or _SERVER_KEY_DEFAULT)
            data = json.loads(existing_text) if existing_text.strip() else {}
            if not isinstance(data, dict):
                return
            servers = data.get(mcp_key)
            if isinstance(servers, dict) and server_name in servers:
                del servers[server_name]
                new_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                self._write_if_changed(cfg_path, new_text, dry_run=dry_run, actions=actions, kind="mcp")
            return

        if mcp_format == "jsonc_mcp":
            mcp_key = str(spec.get("mcp_key") or "mcp")
            server_name = str(spec.get("server_name") or _SERVER_KEY_DEFAULT)
            new_text = _remove_jsonc_mcp(existing_text, mcp_key, server_name)
            self._write_if_changed(cfg_path, new_text, dry_run=dry_run, actions=actions, kind="mcp")
            return

        if mcp_format == "yaml_mcp_servers":
            mcp_key = str(spec.get("mcp_key") or "mcp_servers")
            server_name = str(spec.get("server_name") or _YAML_SERVER_KEY_DEFAULT)
            data = yaml.safe_load(existing_text) if existing_text.strip() else {}
            if not isinstance(data, dict):
                return
            servers = data.get(mcp_key)
            if isinstance(servers, dict) and server_name in servers:
                del servers[server_name]
                new_text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
                self._write_if_changed(cfg_path, new_text, dry_run=dry_run, actions=actions, kind="mcp")
            return

        if mcp_format == "toml_mcp":
            new_text = _remove_managed_block(existing_text, _TOML_START, _TOML_END)
            self._write_if_changed(cfg_path, new_text, dry_run=dry_run, actions=actions, kind="mcp")
            return

        raise ValueError(f"Unsupported mcp_format {mcp_format!r}")

    def _patch_hooks_connect(
        self,
        spec: dict[str, Any],
        *,
        dry_run: bool,
        actions: list[dict[str, str]],
    ) -> None:
        profile = spec.get("hooks_profile")
        raw_hooks_path = spec.get("hooks_config")
        if not profile or not raw_hooks_path:
            return
        hooks_path = self._expand_path(str(raw_hooks_path))
        existing_text = hooks_path.read_text(encoding="utf-8") if hooks_path.exists() else ""
        data = json.loads(existing_text) if existing_text.strip() else {}
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object in {hooks_path}")

        if profile == "claude":
            hooks_root = data.setdefault("hooks", {})
            if not isinstance(hooks_root, dict):
                raise ValueError(f"Expected JSON object under 'hooks' in {hooks_path}")
            event_map = (
                ("SessionStart", "claude-session-start"),
                ("PreCompact", "claude-rescue"),
                ("SessionEnd", "claude-rescue"),
            )
            for event_name, hook_event in event_map:
                cmd = self._hook_command(hook_event)
                desired_group = {
                    "matcher": "",
                    "hooks": [{"type": "command", "command": cmd, "timeout": 10}],
                }
                existing_groups = hooks_root.get(event_name)
                if not isinstance(existing_groups, list):
                    existing_groups = []
                cleaned_groups: list[Any] = []
                for group in existing_groups:
                    if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                        cleaned_groups.append(group)
                        continue
                    filtered = [
                        item
                        for item in group["hooks"]
                        if not (
                            isinstance(item, dict)
                            and isinstance(item.get("command"), str)
                            and _CLAUDE_HOOK_SIG in item["command"]
                        )
                    ]
                    if filtered:
                        updated_group = dict(group)
                        updated_group["hooks"] = filtered
                        cleaned_groups.append(updated_group)
                    elif len(group["hooks"]) == 0:
                        cleaned_groups.append(group)
                cleaned_groups.append(desired_group)
                hooks_root[event_name] = cleaned_groups

            new_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            self._write_if_changed(hooks_path, new_text, dry_run=dry_run, actions=actions, kind="hooks")
            return

        if profile == "antigravity":
            data[_ANTIGRAVITY_HOOK_KEY] = {
                "SessionStart": [
                    {
                        "type": "command",
                        "command": self._hook_command("antigravity-session-start"),
                        "timeout": 10,
                    }
                ],
                "Stop": [
                    {
                        "type": "command",
                        "command": self._hook_command("antigravity-stop"),
                        "timeout": 10,
                    }
                ],
            }
            new_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            self._write_if_changed(hooks_path, new_text, dry_run=dry_run, actions=actions, kind="hooks")
            return

        raise ValueError(f"Unsupported hooks_profile {profile!r}")

    def _patch_hooks_disconnect(
        self,
        spec: dict[str, Any],
        *,
        dry_run: bool,
        actions: list[dict[str, str]],
    ) -> None:
        profile = spec.get("hooks_profile")
        raw_hooks_path = spec.get("hooks_config")
        if not profile or not raw_hooks_path:
            return
        hooks_path = self._expand_path(str(raw_hooks_path))
        if not hooks_path.is_file():
            return

        existing_text = hooks_path.read_text(encoding="utf-8")
        data = json.loads(existing_text) if existing_text.strip() else {}
        if not isinstance(data, dict):
            return

        if profile == "claude":
            hooks_root = data.get("hooks")
            if not isinstance(hooks_root, dict):
                return
            modified = False
            for event_name in list(hooks_root.keys()):
                groups = hooks_root[event_name]
                if not isinstance(groups, list):
                    continue
                new_groups: list[Any] = []
                event_modified = False
                for group in groups:
                    if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                        new_groups.append(group)
                        continue
                    filtered = [
                        item
                        for item in group["hooks"]
                        if not (
                            isinstance(item, dict)
                            and isinstance(item.get("command"), str)
                            and _CLAUDE_HOOK_SIG in item["command"]
                        )
                    ]
                    if len(filtered) != len(group["hooks"]):
                        event_modified = True
                        modified = True
                        if filtered:
                            updated_group = dict(group)
                            updated_group["hooks"] = filtered
                            new_groups.append(updated_group)
                    else:
                        new_groups.append(group)
                if event_modified:
                    if new_groups:
                        hooks_root[event_name] = new_groups
                    else:
                        del hooks_root[event_name]
            if modified:
                new_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                self._write_if_changed(hooks_path, new_text, dry_run=dry_run, actions=actions, kind="hooks")
            return

        if profile == "antigravity":
            if _ANTIGRAVITY_HOOK_KEY in data:
                del data[_ANTIGRAVITY_HOOK_KEY]
                new_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                self._write_if_changed(hooks_path, new_text, dry_run=dry_run, actions=actions, kind="hooks")

    def _is_mcp_connected(self, agent: str, spec: dict[str, Any]) -> bool:
        if spec.get("snippet_only"):
            snippet_path = self.config.vault_path / "_schema" / "connectors" / agent / "config-snippet.yaml"
            return snippet_path.is_file()

        raw_cfg = spec.get("mcp_config")
        if not raw_cfg:
            return False
        cfg_path = self._expand_path(str(raw_cfg))
        if not cfg_path.is_file():
            return False
        text = cfg_path.read_text(encoding="utf-8")
        mcp_format = str(spec.get("mcp_format") or "json_mcpServers")

        try:
            if mcp_format == "json_mcpServers":
                mcp_key = str(spec.get("mcp_key") or "mcpServers")
                server_name = str(spec.get("server_name") or _SERVER_KEY_DEFAULT)
                data = json.loads(text)
                servers = data.get(mcp_key) if isinstance(data, dict) else None
                return isinstance(servers, dict) and server_name in servers

            if mcp_format == "jsonc_mcp":
                mcp_key = str(spec.get("mcp_key") or "mcp")
                server_name = str(spec.get("server_name") or _SERVER_KEY_DEFAULT)
                return _has_jsonc_mcp(text, mcp_key, server_name)

            if mcp_format == "yaml_mcp_servers":
                mcp_key = str(spec.get("mcp_key") or "mcp_servers")
                server_name = str(spec.get("server_name") or _YAML_SERVER_KEY_DEFAULT)
                data = yaml.safe_load(text)
                servers = data.get(mcp_key) if isinstance(data, dict) else None
                return isinstance(servers, dict) and server_name in servers

            if mcp_format == "toml_mcp":
                mcp_key = str(spec.get("mcp_key") or "mcp_servers")
                server_name = str(spec.get("server_name") or _SERVER_KEY_DEFAULT)
                data = tomllib.loads(text)
                servers = data.get(mcp_key)
                return isinstance(servers, dict) and server_name in servers
        except (ValueError, yaml.YAMLError, tomllib.TOMLDecodeError, OSError):
            return False
        return False

    def _is_hooks_connected(self, spec: dict[str, Any]) -> bool:
        profile = spec.get("hooks_profile")
        raw_hooks_path = spec.get("hooks_config")
        if not profile or not raw_hooks_path:
            return False
        hooks_path = self._expand_path(str(raw_hooks_path))
        if not hooks_path.is_file():
            return False
        try:
            data = json.loads(hooks_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return False
        if not isinstance(data, dict):
            return False

        if profile == "claude":
            hooks_root = data.get("hooks")
            if not isinstance(hooks_root, dict):
                return False
            for groups in hooks_root.values():
                if not isinstance(groups, list):
                    continue
                for group in groups:
                    if not isinstance(group, dict):
                        continue
                    for item in group.get("hooks", []):
                        if (
                            isinstance(item, dict)
                            and isinstance(item.get("command"), str)
                            and _CLAUDE_HOOK_SIG in item["command"]
                        ):
                            return True
            return False

        if profile == "antigravity":
            return _ANTIGRAVITY_HOOK_KEY in data

        return False

    def _generic_snippets(self) -> dict[str, object]:
        uv_bin = _resolve_uv()
        args = self._build_mcp_args()
        http_url = _format_http_url(_DEFAULT_HTTP_URL, self.config.http_port)
        json_snippet = json.dumps(
            {"mcpServers": {_SERVER_KEY_DEFAULT: {"command": uv_bin, "args": args}}},
            indent=2,
            ensure_ascii=False,
        )
        yaml_snippet = yaml.safe_dump(
            {
                "mcp_servers": {
                    _YAML_SERVER_KEY_DEFAULT: {
                        "url": http_url,
                        "headers": {"Authorization": "Bearer ${BRAIN_HTTP_TOKEN}"},
                    }
                }
            },
            sort_keys=False,
            allow_unicode=True,
        ).rstrip()
        toml_snippet = self._render_toml_block(
            {"mcp_key": "mcp_servers", "server_name": _SERVER_KEY_DEFAULT, "transport": "stdio"}
        )
        return {
            "agent": "generic",
            "protocol_path": str(self._protocol_path),
            "json_snippet": json_snippet,
            "yaml_snippet": yaml_snippet,
            "toml_snippet": toml_snippet,
            "actions": [],
        }

    def detect_installed(self) -> list[str]:
        """Return agent keys from ``_schema/agents.yaml`` whose detect paths exist."""
        registry = self._load_registry()
        installed: list[str] = []
        for agent, spec in registry.items():
            detect_paths = spec.get("detect_paths")
            if not isinstance(detect_paths, list):
                continue
            if any(
                isinstance(raw, str) and self._expand_path(raw).exists()
                for raw in detect_paths
            ):
                installed.append(agent)
        return installed

    def connect(
        self,
        agent: str,
        dry_run: bool = False,
        install_hooks: bool = True,
    ) -> dict[str, object]:
        """Connect one registered agent, ``'auto'`` (all detected), or ``'generic'``."""
        target = agent.strip().lower()
        if target == "generic":
            return self._generic_snippets()

        if target == "auto":
            detected = self.detect_installed()
            results = {
                name: self.connect(name, dry_run=dry_run, install_hooks=install_hooks)
                for name in detected
            }
            return {
                "agent": "auto",
                "dry_run": dry_run,
                "connected": detected,
                "results": results,
            }

        registry = self._load_registry()
        if target not in registry:
            known = ", ".join(sorted(registry.keys()))
            raise ValueError(f"Unknown agent {agent!r}. Known agents: {known}, auto, generic")

        spec = registry[target]
        actions: list[dict[str, str]] = []

        if spec.get("snippet_only"):
            connector_dir = self.config.vault_path / "_schema" / "connectors" / target
            snippet_path = connector_dir / "config-snippet.yaml"
            skill_path = connector_dir / "SKILL.md"
            self._write_if_changed(
                snippet_path,
                self._render_hermes_snippet(target, spec),
                dry_run=dry_run,
                actions=actions,
                kind="snippet",
            )
            self._write_if_changed(
                skill_path,
                self._render_skill_markdown(),
                dry_run=dry_run,
                actions=actions,
                kind="skill",
            )
            return {
                "agent": target,
                "dry_run": dry_run,
                "snippet_only": True,
                "actions": actions,
            }

        self._patch_mcp_connect(spec, dry_run=dry_run, actions=actions)

        raw_skill = spec.get("skill_path")
        if raw_skill:
            skill_path = self._expand_path(str(raw_skill))
            self._write_if_changed(
                skill_path,
                self._render_skill_markdown(),
                dry_run=dry_run,
                actions=actions,
                kind="skill",
            )

        raw_instruction = spec.get("instruction_file")
        if raw_instruction:
            instruction_path = self._expand_path(str(raw_instruction))
            existing = instruction_path.read_text(encoding="utf-8") if instruction_path.exists() else ""
            updated = _upsert_managed_block(existing, self._render_pointer_block(), _MD_START, _MD_END)
            self._write_if_changed(
                instruction_path,
                updated,
                dry_run=dry_run,
                actions=actions,
                kind="instruction",
            )

        if install_hooks:
            self._patch_hooks_connect(spec, dry_run=dry_run, actions=actions)

        return {
            "agent": target,
            "dry_run": dry_run,
            "snippet_only": False,
            "actions": actions,
        }

    def disconnect(self, agent: str, dry_run: bool = False) -> dict[str, object]:
        """Symmetrically remove ``ai-brain`` entries for one agent or ``'all'``."""
        target = agent.strip().lower()
        registry = self._load_registry()

        if target == "all":
            results = {name: self.disconnect(name, dry_run=dry_run) for name in registry}
            return {
                "agent": "all",
                "dry_run": dry_run,
                "results": results,
            }

        if target not in registry:
            known = ", ".join(sorted(registry.keys()))
            raise ValueError(f"Unknown agent {agent!r}. Known agents: {known}, all")

        spec = registry[target]
        actions: list[dict[str, str]] = []

        if spec.get("snippet_only"):
            connector_dir = self.config.vault_path / "_schema" / "connectors" / target
            self._remove_file_if_exists(
                connector_dir / "config-snippet.yaml",
                dry_run=dry_run,
                actions=actions,
                kind="snippet",
            )
            self._remove_file_if_exists(
                connector_dir / "SKILL.md",
                dry_run=dry_run,
                actions=actions,
                kind="skill",
            )
            return {"agent": target, "dry_run": dry_run, "actions": actions}

        self._patch_mcp_disconnect(spec, dry_run=dry_run, actions=actions)

        raw_skill = spec.get("skill_path")
        if raw_skill:
            self._remove_file_if_exists(
                self._expand_path(str(raw_skill)),
                dry_run=dry_run,
                actions=actions,
                kind="skill",
                prune_empty_parent=True,
            )

        raw_instruction = spec.get("instruction_file")
        if raw_instruction:
            instruction_path = self._expand_path(str(raw_instruction))
            if instruction_path.is_file():
                existing = instruction_path.read_text(encoding="utf-8")
                cleaned = _remove_managed_block(existing, _MD_START, _MD_END)
                if cleaned != existing:
                    if not cleaned and instruction_path.name.lower() == "ai-brain.md":
                        self._remove_file_if_exists(
                            instruction_path,
                            dry_run=dry_run,
                            actions=actions,
                            kind="instruction",
                        )
                    else:
                        self._write_if_changed(
                            instruction_path,
                            cleaned,
                            dry_run=dry_run,
                            actions=actions,
                            kind="instruction",
                        )

        self._patch_hooks_disconnect(spec, dry_run=dry_run, actions=actions)

        return {"agent": target, "dry_run": dry_run, "actions": actions}

    def status(self) -> dict[str, dict[str, bool]]:
        """Report ``installed``, ``mcp_connected``, and ``hooks_connected`` per registered agent."""
        registry = self._load_registry()
        installed = set(self.detect_installed())
        report: dict[str, dict[str, bool]] = {}
        for agent, spec in registry.items():
            report[agent] = {
                "installed": agent in installed,
                "mcp_connected": self._is_mcp_connected(agent, spec),
                "hooks_connected": self._is_hooks_connected(spec),
            }
        return report
