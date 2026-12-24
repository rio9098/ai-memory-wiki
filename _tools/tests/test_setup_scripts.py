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
    for token in ("--provider", "--base-url", "--skip-ollama", "--skip-connect", "--model", "--dry-run", "BRAIN_LLM_PROVIDER"):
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
    ):
        assert required in gitignore, f".gitignore missing template-mode rule: {required}"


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
