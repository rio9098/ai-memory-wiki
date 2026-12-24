"""Tests verifying cross-platform update scripts (scripts/update.ps1 & scripts/update.sh)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
README_MD = REPO_ROOT / "README.md"
SETUP_MD = REPO_ROOT / "SETUP.md"
UPDATE_PS1 = REPO_ROOT / "scripts" / "update.ps1"
UPDATE_SH = REPO_ROOT / "scripts" / "update.sh"
GIT_BASH_WIN = Path(r"C:\Program Files\Git\bin\bash.exe")


def _bash_exe() -> str | None:
    if sys.platform == "win32":
        return str(GIT_BASH_WIN) if GIT_BASH_WIN.is_file() else None
    return shutil.which("bash")


def _ps_exe() -> str | None:
    if sys.platform != "win32":
        return None
    return shutil.which("powershell.exe") or shutil.which("powershell")


def _git(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        shell=False,
        check=True,
    )
    return proc.stdout.strip()


def _create_mock_update_env(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Build a bare origin repo, a cloned vault with update scripts, and a fake uv shim."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", str(origin))

    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(origin), str(seed))
    _git(seed, "checkout", "-b", "main")

    (seed / "scripts").mkdir(parents=True)
    (seed / "_tools" / "src" / "brain_wiki").mkdir(parents=True)
    (seed / "_schema").mkdir(parents=True)

    (seed / "scripts" / "update.ps1").write_bytes(UPDATE_PS1.read_bytes())
    sh_dst = seed / "scripts" / "update.sh"
    sh_dst.write_bytes(UPDATE_SH.read_bytes())
    if os.name != "nt":
        os.chmod(sh_dst, 0o755)

    (seed / "_tools" / "pyproject.toml").write_text('[project]\nname = "brain-wiki"\nversion = "0.1.0"\n', encoding="utf-8")
    (seed / "_tools" / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (seed / "_tools" / "src" / "brain_wiki" / "connectors.py").write_text("# v1\n", encoding="utf-8")
    (seed / "README.md").write_text("# v1\n", encoding="utf-8")

    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "push", "-u", "origin", "main")
    _git(origin, "symbolic-ref", "HEAD", "refs/heads/main")

    clone = tmp_path / "vault"
    _git(tmp_path, "clone", str(origin), str(clone))
    (clone / "_tools" / ".venv").mkdir(parents=True)

    # Create a fake uv shim that records invocations to uv_log.txt.
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(parents=True)
    log_file = tmp_path / "uv_log.txt"

    if sys.platform == "win32":
        # PowerShell / cmd shim
        (bin_dir / "uv.cmd").write_text(
            f'@echo off\r\necho %*>>"{log_file}"\r\n'
            'echo %* | findstr /C:"--version" >nul && echo brain-wiki 0.1.0\r\n'
            'exit /b 0\r\n',
            encoding="ascii",
        )
    # POSIX / Git Bash shim
    uv_sh = bin_dir / "uv"
    uv_sh.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log_file.as_posix()}"\n'
        'if [[ "$*" == *"--version"* ]]; then echo "brain-wiki 0.1.0"; fi\n'
        "exit 0\n",
        encoding="utf-8",
        newline="\n",
    )
    if os.name != "nt":
        os.chmod(uv_sh, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    return origin, seed, clone, log_file


def test_update_scripts_encoding_flags_and_docs() -> None:
    ps1_bytes = UPDATE_PS1.read_bytes()
    assert not ps1_bytes.startswith(b"\xef\xbb\xbf"), "scripts/update.ps1 must be UTF-8 without BOM"
    ps1_text = ps1_bytes.decode("ascii")
    for token in (
        "$Ref",
        "$ForceSync",
        "$SkipConnect",
        "$ForceConnect",
        "$SkipDoctor",
        "$DryRun",
        "git pull --ff-only",
        "uv sync --locked",
        "--no-sync",
        "Stop-VaultMcpProcesses",
        "PSScriptRoot",
    ):
        assert token in ps1_text, f"scripts/update.ps1 missing required token: {token}"

    sh_bytes = UPDATE_SH.read_bytes()
    assert b"\r\n" not in sh_bytes, "scripts/update.sh must use LF line endings only (no CRLF)"
    sh_text = sh_bytes.decode("utf-8")
    assert sh_text.startswith("#!/usr/bin/env bash\n")
    for token in (
        "--ref",
        "--force-sync",
        "--skip-connect",
        "--force-connect",
        "--skip-doctor",
        "--dry-run",
        "git pull --ff-only",
        "uv sync --locked",
        "--no-sync",
        "|| DOCTOR_EXIT=$?",
    ):
        assert token in sh_text, f"scripts/update.sh missing required token: {token}"

    hardcoded_home_re = re.compile(
        r"(?i)(?:[a-z]:[/\\]users[/\\][^/\\\s\"'<>]+|/users/[^/\s\"'<>]+|/home/[^/\s\"'<>]+)"
    )
    for script in (UPDATE_PS1, UPDATE_SH):
        assert not hardcoded_home_re.search(script.read_text(encoding="utf-8")), (
            f"Hardcoded user path found in {script.name}"
        )

    assert "update.ps1" in README_MD.read_text(encoding="utf-8")
    assert "update.sh" in README_MD.read_text(encoding="utf-8")
    assert "update.ps1" in SETUP_MD.read_text(encoding="utf-8")
    assert "update.sh" in SETUP_MD.read_text(encoding="utf-8")


def test_update_ps1_parses_cleanly_under_powershell() -> None:
    ps_exe = _ps_exe()
    if not ps_exe:
        pytest.skip("PowerShell AST check runs on Windows")

    escaped_path = str(UPDATE_PS1).replace("'", "''")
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
    assert proc.returncode == 0, f"update.ps1 failed AST parse:\n{proc.stdout}\n{proc.stderr}"
    assert "PARSE_OK" in proc.stdout


def test_update_sh_parses_cleanly_under_bash() -> None:
    bash_exe = _bash_exe()
    if not bash_exe:
        pytest.skip("bash not available")

    proc = subprocess.run(
        [bash_exe, "-n", str(UPDATE_SH)],
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    assert proc.returncode == 0, f"update.sh failed bash -n:\n{proc.stdout}\n{proc.stderr}"


def test_update_sh_end_to_end_safety_diff_gating_and_tag_checkout(tmp_path: Path) -> None:
    bash_exe = _bash_exe()
    if not bash_exe:
        pytest.skip("bash not available")

    _origin, seed, clone, log_file = _create_mock_update_env(tmp_path)
    bin_dir = tmp_path / "fake-bin"
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir.as_posix()}:{env.get('PATH', '')}" if sys.platform != "win32" else f"{bin_dir};{env.get('PATH', '')}"

    def run_sh(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [bash_exe, (clone / "scripts" / "update.sh").as_posix(), *args],
            env=env,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
        )

    # 1. Option-injection ref is rejected immediately.
    bad = run_sh("--ref", "--help")
    assert bad.returncode == 2
    assert "must not start with '-'" in bad.stderr

    # 2. Push a docs-only commit to origin; dry-run must not mutate HEAD or invoke uv.
    (seed / "README.md").write_text("# v2\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "docs: update readme")
    _git(seed, "push", "origin", "main")

    head_before = _git(clone, "rev-parse", "HEAD")
    dry = run_sh("--dry-run")
    assert dry.returncode == 0, f"{dry.stdout}\n{dry.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == head_before
    assert not log_file.exists()

    # 3. Untracked .env / personal note must NOT block update; dirty tracked file MUST block.
    (clone / ".env").write_text("BRAIN_HTTP_TOKEN=secret\n", encoding="utf-8")
    (clone / "README.md").write_text("# dirty local edit\n", encoding="utf-8")
    blocked = run_sh()
    assert blocked.returncode != 0
    assert "Uncommitted changes" in blocked.stderr
    assert (clone / "README.md").read_text(encoding="utf-8") == "# dirty local edit\n"
    _git(clone, "checkout", "--", "README.md")

    # 4. Real update with docs-only diff: advances HEAD, skips uv sync & brain connect, runs brain doctor.
    ok1 = run_sh()
    assert ok1.returncode == 0, f"{ok1.stdout}\n{ok1.stderr}"
    assert (clone / "README.md").read_text(encoding="utf-8") == "# v2\n"
    assert (clone / ".env").read_text(encoding="utf-8") == "BRAIN_HTTP_TOKEN=secret\n"
    calls1 = log_file.read_text(encoding="utf-8").splitlines()
    assert not any("sync --locked" in c for c in calls1)
    assert not any("brain connect" in c for c in calls1)
    assert any("brain doctor" in c for c in calls1)

    # 5. Push pyproject.toml + connectors.py change and tag v0.2.0; update to tag triggers sync + connect.
    log_file.unlink()
    (seed / "_tools" / "pyproject.toml").write_text('[project]\nname = "brain-wiki"\nversion = "0.2.0"\n', encoding="utf-8")
    (seed / "_tools" / "src" / "brain_wiki" / "connectors.py").write_text("# v2\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "feat: v0.2.0")
    _git(seed, "tag", "-a", "v0.2.0", "-m", "Release v0.2.0")
    _git(seed, "push", "origin", "main", "--tags")

    ok2 = run_sh("--ref", "v0.2.0")
    assert ok2.returncode == 0, f"{ok2.stdout}\n{ok2.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == _git(seed, "rev-parse", "v0.2.0^{commit}")
    calls2 = log_file.read_text(encoding="utf-8").splitlines()
    assert any("sync --locked" in c for c in calls2)
    assert any("brain connect --auto" in c for c in calls2)
    assert any("brain connect hermes" in c for c in calls2)
    assert any("brain doctor" in c for c in calls2)


def test_update_ps1_end_to_end_safety_diff_gating_and_tag_checkout(tmp_path: Path) -> None:
    ps_exe = _ps_exe()
    if not ps_exe:
        pytest.skip("PowerShell execution test runs on Windows")

    _origin, seed, clone, log_file = _create_mock_update_env(tmp_path)
    bin_dir = tmp_path / "fake-bin"
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir};{env.get('PATH', '')}"

    def run_ps(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                ps_exe,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(clone / "scripts" / "update.ps1"),
                *args,
            ],
            env=env,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
        )

    # 1. Option-injection ref is rejected.
    bad = run_ps("-Ref", "-bad")
    assert bad.returncode != 0
    assert "must not start with '-'" in (bad.stdout + bad.stderr)

    # 2. Docs-only update + dry-run zero-mutation check.
    (seed / "README.md").write_text("# v2\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "docs: update readme")
    _git(seed, "push", "origin", "main")

    head_before = _git(clone, "rev-parse", "HEAD")
    dry = run_ps("-DryRun")
    assert dry.returncode == 0, f"{dry.stdout}\n{dry.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == head_before
    assert not log_file.exists()

    # 3. Dirty tracked file blocks; untracked .env allowed.
    (clone / ".env").write_text("BRAIN_HTTP_TOKEN=secret\n", encoding="utf-8")
    (clone / "README.md").write_text("# dirty\n", encoding="utf-8")
    blocked = run_ps()
    assert blocked.returncode != 0
    assert "Uncommitted changes" in (blocked.stdout + blocked.stderr)
    _git(clone, "checkout", "--", "README.md")

    # 4. Docs-only update skips uv sync and brain connect, preserves .env.
    ok1 = run_ps()
    assert ok1.returncode == 0, f"{ok1.stdout}\n{ok1.stderr}"
    assert (clone / "README.md").read_text(encoding="utf-8") == "# v2\n"
    assert (clone / ".env").read_text(encoding="utf-8") == "BRAIN_HTTP_TOKEN=secret\n"
    calls1 = log_file.read_text(encoding="utf-8").splitlines()
    assert not any("sync --locked" in c for c in calls1)
    assert not any("brain connect" in c for c in calls1)
    assert any("brain doctor" in c for c in calls1)

    # 5. Dependency + connector change tagged v0.2.0 triggers sync + connect.
    log_file.unlink()
    (seed / "_tools" / "pyproject.toml").write_text('[project]\nname = "brain-wiki"\nversion = "0.2.0"\n', encoding="utf-8")
    (seed / "_tools" / "src" / "brain_wiki" / "connectors.py").write_text("# v2\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "feat: v0.2.0")
    _git(seed, "tag", "-a", "v0.2.0", "-m", "Release v0.2.0")
    _git(seed, "push", "origin", "main", "--tags")

    ok2 = run_ps("-Ref", "v0.2.0")
    assert ok2.returncode == 0, f"{ok2.stdout}\n{ok2.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == _git(seed, "rev-parse", "v0.2.0^{commit}")
    calls2 = log_file.read_text(encoding="utf-8").splitlines()
    assert any("sync --locked" in c for c in calls2)
    assert any("brain connect --auto" in c for c in calls2)
    assert any("brain connect hermes" in c for c in calls2)
    assert any("brain doctor" in c for c in calls2)
