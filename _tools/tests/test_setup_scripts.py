"""Tests verifying cross-platform setup guide, bootstrap scripts, and path portability."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SETUP_MD = REPO_ROOT / "SETUP.md"
SETUP_PS1 = REPO_ROOT / "scripts" / "setup.ps1"
SETUP_SH = REPO_ROOT / "scripts" / "setup.sh"
GITATTRIBUTES = REPO_ROOT / ".gitattributes"
SRC_DIR = REPO_ROOT / "_tools" / "src"
GIT_BASH_WIN = Path(r"C:\Program Files\Git\bin\bash.exe")


def test_setup_docs_and_scripts_exist_with_required_sections_and_flags() -> None:
    setup_md = SETUP_MD.read_text(encoding="utf-8")
    for token in (
        "Tech Stack",
        "Prerequisites",
        "Windows",
        "macOS",
        "Linux",
        "Migration",
        "Hermes",
        "Troubleshooting",
        "agents.yaml",
        "Choosing Your LLM Provider",
        "OpenRouter",
        "BRAIN_LLM_PROVIDER",
    ):
        assert token in setup_md, f"SETUP.md missing required section/reference: {token}"

    ps1_bytes = SETUP_PS1.read_bytes()
    assert not ps1_bytes.startswith(b"\xef\xbb\xbf"), "scripts/setup.ps1 must be UTF-8 without BOM"
    ps1_text = ps1_bytes.decode("ascii")  # enforces pure ASCII compatibility for PS 5.1
    for token in (
        "-Provider",
        "-BaseUrl",
        "-SkipOllama",
        "-SkipConnect",
        "-Model",
        "-DryRun",
        "--source winget",
        "PSScriptRoot",
        "RandomNumberGenerator",
        "UTF8Encoding",
        "BRAIN_LLM_PROVIDER",
    ):
        assert token in ps1_text, f"scripts/setup.ps1 missing required token: {token}"
    # Param block exposes named switches/parameters without relying on hyphenated names.
    for param_token in ("$Provider", "$BaseUrl", "$SkipOllama", "$SkipConnect", "$Model", "$DryRun"):
        assert param_token in ps1_text, f"scripts/setup.ps1 missing parameter: {param_token}"

    sh_bytes = SETUP_SH.read_bytes()
    assert b"\r\n" not in sh_bytes, "scripts/setup.sh must use LF line endings only (no CRLF)"
    sh_text = sh_bytes.decode("utf-8")
    assert sh_text.startswith("#!/usr/bin/env bash\n"), "scripts/setup.sh must start with #!/usr/bin/env bash"
    for token in ("--provider", "--base-url", "--skip-ollama", "--skip-connect", "--model", "--dry-run", "BRAIN_LLM_PROVIDER", "umask 077"):
        assert token in sh_text, f"scripts/setup.sh missing required flag: {token}"
    assert "|| DOCTOR_EXIT=$?" in sh_text, "scripts/setup.sh must preserve brain doctor exit code with || DOCTOR_EXIT=$?"
    assert "if ! uv run --directory \"${TOOLS_DIR}\" brain doctor" not in sh_text, (
        "scripts/setup.sh must not negate brain doctor with `if ! ...` before capturing $?"
    )

    gitattributes_text = GITATTRIBUTES.read_text(encoding="utf-8")
    assert "*.sh text eol=lf" in gitattributes_text, ".gitattributes must enforce *.sh text eol=lf"


def test_no_hardcoded_user_or_windows_paths_in_source_or_scripts() -> None:
    hardcoded_home_re = re.compile(
        r"(?i)(?:[a-z]:[/\\]users[/\\][^/\\\s\"'<>]+|/users/[^/\s\"'<>]+|/home/[^/\s\"'<>]+)"
    )
    targets = sorted(SRC_DIR.rglob("*.py")) + [SETUP_PS1, SETUP_SH]
    assert targets, "Expected source files and setup scripts to scan"

    offenders: list[str] = []
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for match in hardcoded_home_re.finditer(text):
            offenders.append(f"{path.relative_to(REPO_ROOT)} contains {match.group(0)!r}")

    assert not offenders, "Hardcoded user paths found:\n" + "\n".join(offenders)


def test_gitignore_template_mode_ignores_personal_memory_but_keeps_structure() -> None:
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    for required in (
        "active/*",
        "!active/.gitkeep",
        "tasks/*",
        "!tasks/.gitkeep",
        "projects/*",
        "!projects/.gitkeep",
        "knowledge/*",
        "!knowledge/.gitkeep",
        "raw/*",
        "!raw/.gitkeep",
        "_index/*.md",
        "_index/graphify-out/*",
        "!_index/graphify-out/.gitkeep",
        ".env",
        ".env.*",
        "!.env.example",
        "*.db",
        "*.sqlite",
    ):
        assert required in gitignore, f".gitignore missing template-mode rule: {required}"
    assert "docs/superpowers/" not in gitignore


def test_setup_ps1_parses_cleanly_under_powershell() -> None:
    if sys.platform != "win32":
        pytest.skip("PowerShell AST parser check runs on Windows")

    ps_exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if not ps_exe:
        pytest.skip("powershell.exe not available")

    escaped_path = str(SETUP_PS1).replace("'", "''")
    parse_cmd = (
        "$tokens = $null; $errors = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{escaped_path}', [ref]$tokens, [ref]$errors); "
        "if ($errors -and $errors.Count -gt 0) { "
        "$errors | ForEach-Object { Write-Output $_.Message }; exit 1 "
        "} "
        "Write-Output 'PARSE_OK'"
    )
    proc = subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-Command", parse_cmd],
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    assert proc.returncode == 0, f"setup.ps1 failed PowerShell AST parse:\n{proc.stdout}\n{proc.stderr}"
    assert "PARSE_OK" in proc.stdout


def test_setup_sh_parses_cleanly_under_bash() -> None:
    bash_exe: str | None
    if sys.platform == "win32":
        bash_exe = str(GIT_BASH_WIN) if GIT_BASH_WIN.is_file() else None
    else:
        bash_exe = shutil.which("bash")

    if not bash_exe:
        pytest.skip("Git Bash (or POSIX bash) not available")

    proc = subprocess.run(
        [bash_exe, "-n", str(SETUP_SH)],
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    assert proc.returncode == 0, f"setup.sh failed bash -n:\n{proc.stdout}\n{proc.stderr}"


def _assert_generated_openai_env(env_bytes: bytes, *, expected_model: str | None) -> None:
    assert not env_bytes.startswith(b"\xef\xbb\xbf"), "Generated .env must not have UTF-8 BOM"
    lines = env_bytes.decode("utf-8").splitlines()

    assert lines.count("BRAIN_LLM_PROVIDER=openai") == 1
    assert lines.count("BRAIN_LLM_BASE_URL=https://openrouter.ai/api/v1") == 1

    assert sum(1 for ln in lines if ln.startswith("BRAIN_LLM_PROVIDER=")) == 1
    assert sum(1 for ln in lines if ln.startswith("BRAIN_LLM_BASE_URL=")) == 1

    if expected_model is not None:
        assert lines.count(f"BRAIN_LLM_MODEL={expected_model}") == 1
        assert sum(1 for ln in lines if ln.startswith("BRAIN_LLM_MODEL=")) == 1
    else:
        assert sum(1 for ln in lines if ln.startswith("BRAIN_LLM_MODEL=")) == 0
        assert "# BRAIN_LLM_MODEL=" in lines

    # Indented commented example lines from .env.example remain completely untouched.
    assert "#   BRAIN_LLM_MODEL=gpt-5.4-mini" in lines
    assert "#   BRAIN_LLM_MODEL=meta/llama-3.3-70b-instruct" in lines
    assert "#   BRAIN_LLM_MODEL=claude-haiku-5-5" in lines
    assert "#   BRAIN_LLM_BASE_URL=https://openrouter.ai/api/v1" in lines
    assert "#   BRAIN_LLM_BASE_URL=https://integrate.api.nvidia.com/v1" in lines
    assert "#   BRAIN_LLM_BASE_URL=http://127.0.0.1:1234/v1" in lines


def _run_ps1_env_step(tmp_path: Path, *, provider: str, base_url: str, model: str, name: str) -> bytes:
    ps_exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if not ps_exe:
        pytest.skip("powershell.exe not available")

    env_example = tmp_path / f"{name}.env.example"
    env_file = tmp_path / f"{name}.env"
    env_example.write_bytes((REPO_ROOT / ".env.example").read_bytes())

    ps1_text = SETUP_PS1.read_text(encoding="utf-8")
    model_init_start = ps1_text.index("$EffectiveModel = $Model")
    model_init_end = ps1_text.index("$VaultRoot = Split-Path")
    model_init_block = ps1_text[model_init_start:model_init_end]

    step3_start = ps1_text.index("# Step 3: Initialize .env")
    step3_end = ps1_text.index("# Step 4:")
    step3_block = ps1_text[step3_start:step3_end]

    helper_start = ps1_text.index("function New-HexSecret")
    helper_end = ps1_text.index('Write-Host "ai-memory-wiki bootstrap')
    new_hex_fn = ps1_text[helper_start:helper_end]

    def _ps_quote(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    harness = "\n".join(
        [
            "Set-StrictMode -Version Latest",
            "$ErrorActionPreference = 'Stop'",
            f"$EnvExample = {_ps_quote(str(env_example))}",
            f"$EnvFile = {_ps_quote(str(env_file))}",
            "$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)",
            f"$Provider = {_ps_quote(provider)}",
            f"$BaseUrl = {_ps_quote(base_url)}",
            f"$Model = {_ps_quote(model)}",
            "$DryRun = $false",
            model_init_block,
            "function Write-Step { param([string]$Message) }",
            new_hex_fn,
            step3_block,
        ]
    )
    script_path = tmp_path / f"run_{name}.ps1"
    script_path.write_text(harness, encoding="ascii")

    proc = subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    assert proc.returncode == 0, f"setup.ps1 Step 3 failed:\n{proc.stdout}\n{proc.stderr}"
    return env_file.read_bytes()


def test_setup_ps1_generates_single_cloud_env_entries_and_keeps_examples_commented(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("PowerShell execution test runs on Windows")

    explicit = _run_ps1_env_step(
        tmp_path,
        provider="openai",
        base_url="https://openrouter.ai/api/v1",
        model="openai/gpt-5.4-mini",
        name="ps_explicit",
    )
    _assert_generated_openai_env(explicit, expected_model="openai/gpt-5.4-mini")

    omitted = _run_ps1_env_step(
        tmp_path,
        provider="openai",
        base_url="https://openrouter.ai/api/v1",
        model="",
        name="ps_omitted",
    )
    _assert_generated_openai_env(omitted, expected_model=None)


def _run_sh_env_step(tmp_path: Path, *, provider: str, base_url: str, model: str, name: str) -> bytes:
    bash_exe: str | None
    if sys.platform == "win32":
        bash_exe = str(GIT_BASH_WIN) if GIT_BASH_WIN.is_file() else None
    else:
        bash_exe = shutil.which("bash")

    if not bash_exe:
        pytest.skip("Git Bash (or POSIX bash) not available")

    env_example = tmp_path / f"{name}.env.example"
    env_file = tmp_path / f"{name}.env"
    env_example.write_bytes((REPO_ROOT / ".env.example").read_bytes())

    sh_text = SETUP_SH.read_text(encoding="utf-8")
    model_init_start = sh_text.index('if [[ -z "${MODEL}" && "${PROVIDER}" == "ollama" ]]; then')
    model_init_end = sh_text.index("log_step() {")
    model_init_block = sh_text[model_init_start:model_init_end]

    fn_start = sh_text.index("write_env_file() {")
    fn_end = sh_text.index('echo "ai-memory-wiki bootstrap')
    write_env_fn = sh_text[fn_start:fn_end]

    # Use forward slashes for Git Bash compatibility on Windows and define a
    # python3 function so Windows' Microsoft Store python3 alias is bypassed.
    ex_posix = env_example.as_posix()
    tgt_posix = env_file.as_posix()
    py_posix = Path(sys.executable).as_posix()
    harness = "\n".join(
        [
            "set -euo pipefail",
            f'python3() {{ "{py_posix}" "$@"; }}',
            f'ENV_EXAMPLE="{ex_posix}"',
            f'ENV_FILE="{tgt_posix}"',
            f'PROVIDER="{provider}"',
            f'BASE_URL="{base_url}"',
            f'MODEL="{model}"',
            model_init_block,
            'generate_hex_token() { printf "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\\n"; }',
            write_env_fn,
            "write_env_file",
        ]
    )
    proc = subprocess.run(
        [bash_exe, "-c", harness],
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    assert proc.returncode == 0, f"setup.sh write_env_file failed:\n{proc.stdout}\n{proc.stderr}"
    return env_file.read_bytes()


def test_setup_sh_generates_single_cloud_env_entries_and_keeps_examples_commented(tmp_path: Path) -> None:
    explicit = _run_sh_env_step(
        tmp_path,
        provider="openai",
        base_url="https://openrouter.ai/api/v1",
        model="openai/gpt-5.4-mini",
        name="sh_explicit",
    )
    _assert_generated_openai_env(explicit, expected_model="openai/gpt-5.4-mini")

    omitted = _run_sh_env_step(
        tmp_path,
        provider="openai",
        base_url="https://openrouter.ai/api/v1",
        model="",
        name="sh_omitted",
    )
    _assert_generated_openai_env(omitted, expected_model=None)
