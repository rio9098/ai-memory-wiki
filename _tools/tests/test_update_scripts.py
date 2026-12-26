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


def _create_mock_update_env(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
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

    # Create a fake uv shim backed by Python so argument parsing and exit codes
    # behave identically across Windows cmd/PowerShell, Git Bash, macOS, and Linux.
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(parents=True)
    log_file = tmp_path / "uv_log.txt"
    outdated_flag = tmp_path / "uv_outdated.flag"
    fake_uv_py = bin_dir / "fake_uv.py"
    fake_uv_py.write_text(
        "import pathlib, sys\n"
        f"log_file = pathlib.Path({str(log_file)!r})\n"
        f"outdated_flag = pathlib.Path({str(outdated_flag)!r})\n"
        "args = sys.argv[1:]\n"
        "with log_file.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(' '.join(args) + '\\n')\n"
        "if 'sync' in args and '--check' in args:\n"
        "    raise SystemExit(1 if outdated_flag.exists() else 0)\n"
        "if 'sync' in args and '--locked' in args:\n"
        "    outdated_flag.unlink(missing_ok=True)\n"
        "    raise SystemExit(0)\n"
        "if '--version' in args:\n"
        "    print('brain-wiki 0.1.0')\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
        newline="\n",
    )

    if sys.platform == "win32":
        (bin_dir / "uv.cmd").write_text(
            "@echo off\r\n"
            f'"{sys.executable}" "{fake_uv_py}" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n",
            encoding="ascii",
        )

    uv_sh = bin_dir / "uv"
    py_posix = Path(sys.executable).as_posix()
    fake_uv_posix = fake_uv_py.as_posix()
    uv_sh.write_text(
        "#!/usr/bin/env bash\n"
        f'exec "{py_posix}" "{fake_uv_posix}" "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    if os.name != "nt":
        os.chmod(uv_sh, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    return origin, seed, clone, log_file, outdated_flag


def test_update_scripts_encoding_flags_and_docs() -> None:
    ps1_bytes = UPDATE_PS1.read_bytes()
    assert not ps1_bytes.startswith(b"\xef\xbb\xbf"), "scripts/update.ps1 must be UTF-8 without BOM"
    ps1_text = ps1_bytes.decode("ascii")
    for token in (
        "$Ref",
        "$ForceSync",
        "$SkipConnect",
        "$SkipDoctor",
        "$DryRun",
        "rev-list",
        "merge",
        "switch",
        "uv sync --locked",
        "--check",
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
        "--skip-doctor",
        "--dry-run",
        "rev-list",
        "merge --ff-only",
        "switch --detach",
        "uv sync --locked",
        "--check",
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

    readme_text = README_MD.read_text(encoding="utf-8")
    setup_text = SETUP_MD.read_text(encoding="utf-8")
    assert "update.ps1" in readme_text and "update.sh" in readme_text
    assert "detached HEAD" in readme_text
    assert "update.ps1" in setup_text and "update.sh" in setup_text
    assert "switch --detach" in setup_text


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


def test_update_sh_end_to_end_safety_venv_check_and_tag_switch(tmp_path: Path) -> None:
    bash_exe = _bash_exe()
    if not bash_exe:
        pytest.skip("bash not available")

    _origin, seed, clone, log_file, outdated_flag = _create_mock_update_env(tmp_path)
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

    # 2. Push a docs-only commit to origin (no release tags yet):
    #    dry-run must not mutate HEAD or invoke uv; plain update with zero tags directs to --ref main.
    (seed / "README.md").write_text("# v2\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "docs: update readme")
    _git(seed, "push", "origin", "main")

    head_before = _git(clone, "rev-parse", "HEAD")
    dry = run_sh("--dry-run")
    assert dry.returncode == 0, f"{dry.stdout}\n{dry.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == head_before
    assert not log_file.exists()

    no_tags = run_sh()
    assert no_tags.returncode != 0
    assert "--ref main" in (no_tags.stdout + no_tags.stderr)

    # 3. Untracked .env must NOT block update; dirty tracked file MUST block.
    (clone / ".env").write_text("BRAIN_HTTP_TOKEN=secret\n", encoding="utf-8")
    (clone / "README.md").write_text("# dirty local edit\n", encoding="utf-8")
    blocked = run_sh("--ref", "main")
    assert blocked.returncode != 0
    assert "Uncommitted changes" in blocked.stderr
    assert (clone / "README.md").read_text(encoding="utf-8") == "# dirty local edit\n"
    _git(clone, "checkout", "--", "README.md")

    # 4. Explicit --ref main advances branch, runs `--check` (passes -> skips `sync --locked`),
    #    and runs idempotent connect + doctor.
    ok1 = run_sh("--ref", "main")
    assert ok1.returncode == 0, f"{ok1.stdout}\n{ok1.stderr}"
    assert (clone / "README.md").read_text(encoding="utf-8") == "# v2\n"
    assert (clone / ".env").read_text(encoding="utf-8") == "BRAIN_HTTP_TOKEN=secret\n"
    calls1 = log_file.read_text(encoding="utf-8").splitlines()
    assert any("sync --locked --check" in c for c in calls1)
    assert not any(c.strip() == "sync --locked" for c in calls1)
    assert any("brain connect --auto" in c for c in calls1)
    assert any("brain connect hermes" in c for c in calls1)
    assert any("brain doctor" in c for c in calls1)

    # 5. Stale venv even when Git is already up to date (manual `git pull` / failed prior sync):
    #    `--check` fails -> updater MUST run `uv sync --locked` automatically.
    log_file.unlink()
    outdated_flag.write_text("stale\n", encoding="utf-8")
    ok_stale = run_sh("--ref", "main", "--skip-connect")
    assert ok_stale.returncode == 0, f"{ok_stale.stdout}\n{ok_stale.stderr}"
    calls_stale = log_file.read_text(encoding="utf-8").splitlines()
    assert any("sync --locked --check" in c for c in calls_stale)
    assert any(c.strip() == "sync --locked" for c in calls_stale)
    assert not any("brain connect" in c for c in calls_stale)
    assert not outdated_flag.exists()

    # 6. Tag checkout enters detached HEAD cleanly via `git switch --detach`;
    #    plain run stays cleanly on latest release (not an error); `--ref main` returns to main.
    log_file.unlink()
    (seed / "_tools" / "pyproject.toml").write_text('[project]\nname = "brain-wiki"\nversion = "1.0.0"\n', encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "chore(release): v1.0.0")
    _git(seed, "tag", "-a", "v1.0.0", "-m", "Release v1.0.0")
    _git(seed, "push", "origin", "main", "--tags")

    ok_tag = run_sh("--ref", "v1.0.0")
    assert ok_tag.returncode == 0, f"{ok_tag.stdout}\n{ok_tag.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == _git(seed, "rev-parse", "v1.0.0^{commit}")

    detached_plain = run_sh("--skip-connect", "--skip-doctor")
    assert detached_plain.returncode == 0, f"{detached_plain.stdout}\n{detached_plain.stderr}"
    assert "v1.0.0" in detached_plain.stdout

    back_main = run_sh("--ref", "main", "--skip-connect", "--skip-doctor")
    assert back_main.returncode == 0, f"{back_main.stdout}\n{back_main.stderr}"
    assert _git(clone, "symbolic-ref", "--short", "HEAD") == "main"


def test_update_sh_semver_release_flow(tmp_path: Path) -> None:
    bash_exe = _bash_exe()
    if not bash_exe:
        pytest.skip("bash not available")

    _origin, seed, clone, log_file, _outdated_flag = _create_mock_update_env(tmp_path)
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

    def publish_tag(pyproject_ver: str, tag: str) -> str:
        (seed / "_tools" / "pyproject.toml").write_text(
            f'[project]\nname = "brain-wiki"\nversion = "{pyproject_ver}"\n',
            encoding="utf-8",
        )
        (seed / "README.md").write_text(f"# {tag}\n", encoding="utf-8")
        _git(seed, "add", ".")
        _git(seed, "commit", "-m", f"chore(release): {tag}")
        _git(seed, "tag", "-a", tag, "-m", f"Release {tag}")
        _git(seed, "push", "origin", "main", "--tags")
        return _git(seed, "rev-parse", f"{tag}^{{commit}}")

    # 1. Existing 0.1.0 install migrates smoothly to v1.0.0 (0.x exempted from major guard).
    #    Before tags are fetched locally, --dry-run succeeds with a note instead of failing.
    sha_100 = publish_tag("1.0.0", "v1.0.0")
    head_before_100 = _git(clone, "rev-parse", "HEAD")
    dry = run_sh("--dry-run")
    assert dry.returncode == 0, f"{dry.stdout}\n{dry.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == head_before_100
    assert "not have been fetched" in (dry.stdout + dry.stderr).lower()
    assert not log_file.exists()

    up_100 = run_sh("--skip-connect", "--skip-doctor")
    assert up_100.returncode == 0, f"{up_100.stdout}\n{up_100.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_100

    # 2. Numeric SemVer sorting (v1.10.0 beats v1.9.0) and prerelease skipping (v1.11.0-rc.1 ignored).
    publish_tag("1.9.0", "v1.9.0")
    sha_1100 = publish_tag("1.10.0", "v1.10.0")
    publish_tag("1.11.0rc1", "v1.11.0-rc.1")

    up_1100 = run_sh("--skip-connect", "--skip-doctor")
    assert up_1100.returncode == 0, f"{up_1100.stdout}\n{up_1100.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1100

    # 3. Extra non-SemVer tag pointing at HEAD must not confuse installed-version detection.
    _git(clone, "tag", "backup-2026")
    steady = run_sh("--skip-connect", "--skip-doctor")
    assert steady.returncode == 0, f"{steady.stdout}\n{steady.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1100
    assert "v1.10.0" in steady.stdout

    # 4. Within-major update alongside newer major: upgrades v1.10.0 -> v1.10.1 AND notices v2.0.0.
    sha_1101 = publish_tag("1.10.1", "v1.10.1")
    sha_200 = publish_tag("2.0.0", "v2.0.0")

    # Dry-run with locally fetched tags prints the resolved tag and major warning without mutating HEAD.
    _git(clone, "fetch", "--tags", "origin")
    dry_resolved = run_sh("--dry-run")
    assert dry_resolved.returncode == 0, f"{dry_resolved.stdout}\n{dry_resolved.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1100
    dry_combined = dry_resolved.stdout + dry_resolved.stderr
    assert "v1.10.1" in dry_combined
    assert "v2.0.0" in dry_combined

    up_1101 = run_sh("--skip-connect", "--skip-doctor")
    assert up_1101.returncode == 0, f"{up_1101.stdout}\n{up_1101.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1101
    combined_1101 = up_1101.stdout + up_1101.stderr
    assert "v2.0.0" in combined_1101
    assert "--ref v2.0.0" in combined_1101

    # 5. Already on highest v1.x while v2.0.0 exists: exits 0 and prints v2.0.0 notice.
    stay_1101 = run_sh("--skip-connect", "--skip-doctor")
    assert stay_1101.returncode == 0, f"{stay_1101.stdout}\n{stay_1101.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1101
    assert "v2.0.0" in (stay_1101.stdout + stay_1101.stderr)

    # 6. Explicit major upgrade (--ref v2.0.0) and explicit rollback (--ref v1.10.1).
    up_200 = run_sh("--ref", "v2.0.0", "--skip-connect", "--skip-doctor")
    assert up_200.returncode == 0, f"{up_200.stdout}\n{up_200.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_200

    rollback = run_sh("--ref", "v1.10.1", "--skip-connect", "--skip-doctor")
    assert rollback.returncode == 0, f"{rollback.stdout}\n{rollback.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1101

    # 7. No silent downgrade when on prerelease ahead of latest stable tag,
    #    and SemVer prerelease numeric ordering (rc.10 > rc.2).
    sha_210rc10 = publish_tag("2.1.0rc10", "v2.1.0-rc.10")
    to_rc = run_sh("--ref", "v2.1.0-rc.10", "--skip-connect", "--skip-doctor")
    assert to_rc.returncode == 0, f"{to_rc.stdout}\n{to_rc.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_210rc10
    _git(clone, "tag", "v2.1.0-rc.2")

    no_downgrade = run_sh("--skip-connect", "--skip-doctor")
    assert no_downgrade.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == sha_210rc10
    assert "v2.1.0-rc.10" in (no_downgrade.stdout + no_downgrade.stderr)
    assert "--ref" in (no_downgrade.stdout + no_downgrade.stderr)

    dry_downgrade = run_sh("--dry-run")
    assert dry_downgrade.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == sha_210rc10
    assert "--ref" in (dry_downgrade.stdout + dry_downgrade.stderr)

    # 8. Unreleased commit on main after latest stable tag (pyproject.toml unchanged):
    #    plain update must NOT silently downgrade back to v2.0.0.
    back_main_pre = run_sh("--ref", "main", "--skip-connect", "--skip-doctor")
    assert back_main_pre.returncode == 0
    (seed / "README.md").write_text("# post-v2.0.0 unreleased\n", encoding="utf-8")
    (seed / "_tools" / "pyproject.toml").write_text(
        '[project]\nname = "brain-wiki"\nversion = "2.0.0"\n',
        encoding="utf-8",
    )
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "feat: post-v2.0.0 unreleased commit")
    _git(seed, "push", "origin", "main")
    up_main = run_sh("--ref", "main", "--skip-connect", "--skip-doctor")
    assert up_main.returncode == 0
    unreleased_head = _git(clone, "rev-parse", "HEAD")

    no_silent_revert = run_sh("--skip-connect", "--skip-doctor")
    assert no_silent_revert.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == unreleased_head
    assert "--ref" in (no_silent_revert.stdout + no_silent_revert.stderr)

    dry_ahead = run_sh("--dry-run")
    assert dry_ahead.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == unreleased_head
    assert "--ref" in (dry_ahead.stdout + dry_ahead.stderr)

    # 9. Local-commit safety guard (Private Sync Mode / brain snapshot): refuse to detach
    #    in both live runs and --dry-run.
    (clone / "local-note.md").write_text("# personal snapshot\n", encoding="utf-8")
    _git(clone, "add", "local-note.md")
    _git(clone, "commit", "-m", "snapshot: personal notes")
    local_head = _git(clone, "rev-parse", "HEAD")

    dry_local_plain = run_sh("--dry-run")
    assert dry_local_plain.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == local_head
    assert "local commit" in (dry_local_plain.stdout + dry_local_plain.stderr).lower()

    dry_local_tag = run_sh("--ref", "v1.10.1", "--dry-run")
    assert dry_local_tag.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == local_head
    assert "local commit" in (dry_local_tag.stdout + dry_local_tag.stderr).lower()

    blocked_plain = run_sh("--skip-connect", "--skip-doctor")
    assert blocked_plain.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == local_head
    assert "local commit" in (blocked_plain.stdout + blocked_plain.stderr).lower()

    blocked_tag = run_sh("--ref", "v1.10.1", "--skip-connect", "--skip-doctor")
    assert blocked_tag.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == local_head
    assert "local commit" in (blocked_tag.stdout + blocked_tag.stderr).lower()

    # 10. Local-commit safety guard must fail CLOSED if `git rev-list` fails.
    _git(clone, "reset", "--hard", unreleased_head)
    real_git = shutil.which("git")
    assert real_git is not None
    fail_git_dir = tmp_path / "fail-git-sh"
    fail_git_dir.mkdir()
    real_git_posix = Path(real_git).as_posix()
    fail_git_sh = fail_git_dir / "git"
    fail_git_sh.write_text(
        "#!/usr/bin/env bash\n"
        'for arg in "$@"; do\n'
        '  if [[ "$arg" == "rev-list" ]]; then\n'
        '    echo "fatal: simulated rev-list failure" >&2\n'
        '    exit 128\n'
        '  fi\n'
        'done\n'
        f'exec "{real_git_posix}" "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    if os.name != "nt":
        os.chmod(fail_git_sh, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    fail_closed = subprocess.run(
        [
            bash_exe,
            "-c",
            f'FAIL_DIR="$(cd "{fail_git_dir.as_posix()}" && pwd)"; '
            f'export PATH="${{FAIL_DIR}}:$PATH"; '
            f'bash "{(clone / "scripts" / "update.sh").as_posix()}" '
            "--ref v1.10.1 --skip-connect --skip-doctor",
        ],
        env=env,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    assert fail_closed.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == unreleased_head
    assert "rev-list" in (fail_closed.stdout + fail_closed.stderr).lower()

    # 11. Benign git stderr warning during `rev-list` must NOT trip the guard when exit code is 0.
    warn_git_dir = tmp_path / "warn-git-sh"
    warn_git_dir.mkdir()
    warn_git_sh = warn_git_dir / "git"
    warn_git_sh.write_text(
        "#!/usr/bin/env bash\n"
        'for arg in "$@"; do\n'
        '  if [[ "$arg" == "rev-list" ]]; then\n'
        '    echo "warning: simulated git advice on stderr" >&2\n'
        '    break\n'
        '  fi\n'
        'done\n'
        f'exec "{real_git_posix}" "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    if os.name != "nt":
        os.chmod(warn_git_sh, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    warn_ok = subprocess.run(
        [
            bash_exe,
            "-c",
            f'WARN_DIR="$(cd "{warn_git_dir.as_posix()}" && pwd)"; '
            f'export PATH="${{WARN_DIR}}:$PATH"; '
            f'bash "{(clone / "scripts" / "update.sh").as_posix()}" '
            "--ref v1.10.1 --skip-connect --skip-doctor",
        ],
        env=env,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    assert warn_ok.returncode == 0, f"{warn_ok.stdout}\n{warn_ok.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1101


def test_update_ps1_end_to_end_safety_venv_check_and_tag_switch(tmp_path: Path) -> None:
    ps_exe = _ps_exe()
    if not ps_exe:
        pytest.skip("PowerShell execution test runs on Windows")

    _origin, seed, clone, log_file, outdated_flag = _create_mock_update_env(tmp_path)
    bin_dir = tmp_path / "fake-bin"
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir};{env.get('PATH', '')}"

    def run_ps(script_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                ps_exe,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
                *args,
            ],
            env=env,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
        )

    clone_ps1 = clone / "scripts" / "update.ps1"

    # 0. Running outside a Git repo shows friendly error (not PS 5.1 NativeCommandError).
    non_repo = tmp_path / "not-a-repo"
    (non_repo / "scripts").mkdir(parents=True)
    non_repo_ps1 = non_repo / "scripts" / "update.ps1"
    non_repo_ps1.write_bytes(UPDATE_PS1.read_bytes())
    no_git = run_ps(non_repo_ps1)
    assert no_git.returncode != 0
    assert "Not a Git repository" in (no_git.stdout + no_git.stderr)

    # 1. Option-injection ref is rejected.
    bad = run_ps(clone_ps1, "-Ref", "-bad")
    assert bad.returncode != 0
    assert "must not start with '-'" in (bad.stdout + bad.stderr)

    # 2. Docs-only update + dry-run zero-mutation check; zero release tags directs to -Ref main.
    (seed / "README.md").write_text("# v2\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "docs: update readme")
    _git(seed, "push", "origin", "main")

    head_before = _git(clone, "rev-parse", "HEAD")
    dry = run_ps(clone_ps1, "-DryRun")
    assert dry.returncode == 0, f"{dry.stdout}\n{dry.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == head_before
    assert not log_file.exists()

    no_tags = run_ps(clone_ps1)
    assert no_tags.returncode != 0
    assert "-Ref main" in (no_tags.stdout + no_tags.stderr)

    # 3. Dirty tracked file blocks; untracked .env allowed.
    (clone / ".env").write_text("BRAIN_HTTP_TOKEN=secret\n", encoding="utf-8")
    (clone / "README.md").write_text("# dirty\n", encoding="utf-8")
    blocked = run_ps(clone_ps1, "-Ref", "main")
    assert blocked.returncode != 0
    assert "Uncommitted changes" in (blocked.stdout + blocked.stderr)
    _git(clone, "checkout", "--", "README.md")

    # 4. Explicit -Ref main advances branch; already-synced venv skips `sync --locked`,
    #    runs idempotent connect + doctor.
    ok1 = run_ps(clone_ps1, "-Ref", "main")
    assert ok1.returncode == 0, f"{ok1.stdout}\n{ok1.stderr}"
    assert (clone / "README.md").read_text(encoding="utf-8") == "# v2\n"
    assert (clone / ".env").read_text(encoding="utf-8") == "BRAIN_HTTP_TOKEN=secret\n"
    calls1 = log_file.read_text(encoding="utf-8").splitlines()
    assert any("sync --locked --check" in c for c in calls1)
    assert not any(c.strip() == "sync --locked" for c in calls1)
    assert any("brain connect --auto" in c for c in calls1)
    assert any("brain connect hermes" in c for c in calls1)
    assert any("brain doctor" in c for c in calls1)

    # 5. Stale venv even when HEAD is unchanged (e.g. manual `git pull` / failed prior sync):
    #    `--check` fails -> updater runs `uv sync --locked` automatically.
    log_file.unlink()
    outdated_flag.write_text("stale\n", encoding="utf-8")
    ok_stale = run_ps(clone_ps1, "-Ref", "main", "-SkipConnect")
    assert ok_stale.returncode == 0, f"{ok_stale.stdout}\n{ok_stale.stderr}"
    calls_stale = log_file.read_text(encoding="utf-8").splitlines()
    assert any("sync --locked --check" in c for c in calls_stale)
    assert any(c.strip() == "sync --locked" for c in calls_stale)
    assert not any("brain connect" in c for c in calls_stale)
    assert not outdated_flag.exists()

    # 6. Tag checkout uses `git switch --detach`; plain run stays cleanly on latest release;
    #    `-Ref main` returns to main.
    log_file.unlink()
    (seed / "_tools" / "pyproject.toml").write_text('[project]\nname = "brain-wiki"\nversion = "1.0.0"\n', encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "chore(release): v1.0.0")
    _git(seed, "tag", "-a", "v1.0.0", "-m", "Release v1.0.0")
    _git(seed, "push", "origin", "main", "--tags")

    ok_tag = run_ps(clone_ps1, "-Ref", "v1.0.0")
    assert ok_tag.returncode == 0, f"{ok_tag.stdout}\n{ok_tag.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == _git(seed, "rev-parse", "v1.0.0^{commit}")

    detached_plain = run_ps(clone_ps1, "-SkipConnect", "-SkipDoctor")
    assert detached_plain.returncode == 0, f"{detached_plain.stdout}\n{detached_plain.stderr}"
    assert "v1.0.0" in detached_plain.stdout

    back_main = run_ps(clone_ps1, "-Ref", "main", "-SkipConnect", "-SkipDoctor")
    assert back_main.returncode == 0, f"{back_main.stdout}\n{back_main.stderr}"
    assert _git(clone, "symbolic-ref", "--short", "HEAD") == "main"


def test_update_ps1_semver_release_flow(tmp_path: Path) -> None:
    ps_exe = _ps_exe()
    if not ps_exe:
        pytest.skip("PowerShell execution test runs on Windows")

    _origin, seed, clone, log_file, _outdated_flag = _create_mock_update_env(tmp_path)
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

    def publish_tag(pyproject_ver: str, tag: str) -> str:
        (seed / "_tools" / "pyproject.toml").write_text(
            f'[project]\nname = "brain-wiki"\nversion = "{pyproject_ver}"\n',
            encoding="utf-8",
        )
        (seed / "README.md").write_text(f"# {tag}\n", encoding="utf-8")
        _git(seed, "add", ".")
        _git(seed, "commit", "-m", f"chore(release): {tag}")
        _git(seed, "tag", "-a", tag, "-m", f"Release {tag}")
        _git(seed, "push", "origin", "main", "--tags")
        return _git(seed, "rev-parse", f"{tag}^{{commit}}")

    # 1. Existing 0.1.0 install migrates smoothly to v1.0.0 (0.x exempted from major guard).
    #    Before tags are fetched locally, -DryRun succeeds with a note instead of failing.
    sha_100 = publish_tag("1.0.0", "v1.0.0")
    head_before_100 = _git(clone, "rev-parse", "HEAD")
    dry = run_ps("-DryRun")
    assert dry.returncode == 0, f"{dry.stdout}\n{dry.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == head_before_100
    assert "not have been fetched" in (dry.stdout + dry.stderr).lower()
    assert not log_file.exists()

    up_100 = run_ps("-SkipConnect", "-SkipDoctor")
    assert up_100.returncode == 0, f"{up_100.stdout}\n{up_100.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_100

    # 2. Numeric SemVer sorting (v1.10.0 beats v1.9.0) and prerelease skipping (v1.11.0-rc.1 ignored).
    publish_tag("1.9.0", "v1.9.0")
    sha_1100 = publish_tag("1.10.0", "v1.10.0")
    publish_tag("1.11.0rc1", "v1.11.0-rc.1")

    up_1100 = run_ps("-SkipConnect", "-SkipDoctor")
    assert up_1100.returncode == 0, f"{up_1100.stdout}\n{up_1100.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1100

    # 3. Extra non-SemVer tag pointing at HEAD must not confuse installed-version detection.
    _git(clone, "tag", "backup-2026")
    steady = run_ps("-SkipConnect", "-SkipDoctor")
    assert steady.returncode == 0, f"{steady.stdout}\n{steady.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1100
    assert "v1.10.0" in steady.stdout

    # 4. Within-major update alongside newer major: upgrades v1.10.0 -> v1.10.1 AND notices v2.0.0.
    sha_1101 = publish_tag("1.10.1", "v1.10.1")
    sha_200 = publish_tag("2.0.0", "v2.0.0")

    # Dry-run with locally fetched tags prints the resolved tag and major warning without mutating HEAD.
    _git(clone, "fetch", "--tags", "origin")
    dry_resolved = run_ps("-DryRun")
    assert dry_resolved.returncode == 0, f"{dry_resolved.stdout}\n{dry_resolved.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1100
    dry_combined = dry_resolved.stdout + dry_resolved.stderr
    assert "v1.10.1" in dry_combined
    assert "v2.0.0" in dry_combined

    up_1101 = run_ps("-SkipConnect", "-SkipDoctor")
    assert up_1101.returncode == 0, f"{up_1101.stdout}\n{up_1101.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1101
    combined_1101 = up_1101.stdout + up_1101.stderr
    assert "v2.0.0" in combined_1101
    assert "-Ref v2.0.0" in combined_1101

    # 5. Already on highest v1.x while v2.0.0 exists: exits 0 and prints v2.0.0 notice.
    stay_1101 = run_ps("-SkipConnect", "-SkipDoctor")
    assert stay_1101.returncode == 0, f"{stay_1101.stdout}\n{stay_1101.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1101
    assert "v2.0.0" in (stay_1101.stdout + stay_1101.stderr)

    # 6. Explicit major upgrade (-Ref v2.0.0) and explicit rollback (-Ref v1.10.1).
    up_200 = run_ps("-Ref", "v2.0.0", "-SkipConnect", "-SkipDoctor")
    assert up_200.returncode == 0, f"{up_200.stdout}\n{up_200.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_200

    rollback = run_ps("-Ref", "v1.10.1", "-SkipConnect", "-SkipDoctor")
    assert rollback.returncode == 0, f"{rollback.stdout}\n{rollback.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1101

    # 7. No silent downgrade when on prerelease ahead of latest stable tag,
    #    and SemVer prerelease numeric ordering (rc.10 > rc.2).
    sha_210rc10 = publish_tag("2.1.0rc10", "v2.1.0-rc.10")
    to_rc = run_ps("-Ref", "v2.1.0-rc.10", "-SkipConnect", "-SkipDoctor")
    assert to_rc.returncode == 0, f"{to_rc.stdout}\n{to_rc.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_210rc10
    _git(clone, "tag", "v2.1.0-rc.2")

    no_downgrade = run_ps("-SkipConnect", "-SkipDoctor")
    assert no_downgrade.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == sha_210rc10
    assert "v2.1.0-rc.10" in (no_downgrade.stdout + no_downgrade.stderr)
    assert "-Ref" in (no_downgrade.stdout + no_downgrade.stderr)

    dry_downgrade = run_ps("-DryRun")
    assert dry_downgrade.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == sha_210rc10
    assert "-Ref" in (dry_downgrade.stdout + dry_downgrade.stderr)

    # 8. Unreleased commit on main after latest stable tag (pyproject.toml unchanged):
    #    plain update must NOT silently downgrade back to v2.0.0.
    back_main_pre = run_ps("-Ref", "main", "-SkipConnect", "-SkipDoctor")
    assert back_main_pre.returncode == 0
    (seed / "README.md").write_text("# post-v2.0.0 unreleased\n", encoding="utf-8")
    (seed / "_tools" / "pyproject.toml").write_text(
        '[project]\nname = "brain-wiki"\nversion = "2.0.0"\n',
        encoding="utf-8",
    )
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "feat: post-v2.0.0 unreleased commit")
    _git(seed, "push", "origin", "main")
    up_main = run_ps("-Ref", "main", "-SkipConnect", "-SkipDoctor")
    assert up_main.returncode == 0
    unreleased_head = _git(clone, "rev-parse", "HEAD")

    no_silent_revert = run_ps("-SkipConnect", "-SkipDoctor")
    assert no_silent_revert.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == unreleased_head
    assert "-Ref" in (no_silent_revert.stdout + no_silent_revert.stderr)

    dry_ahead = run_ps("-DryRun")
    assert dry_ahead.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == unreleased_head
    assert "-Ref" in (dry_ahead.stdout + dry_ahead.stderr)

    # 9. Local-commit safety guard (Private Sync Mode / brain snapshot): refuse to detach
    #    in both live runs and -DryRun.
    (clone / "local-note.md").write_text("# personal snapshot\n", encoding="utf-8")
    _git(clone, "add", "local-note.md")
    _git(clone, "commit", "-m", "snapshot: personal notes")
    local_head = _git(clone, "rev-parse", "HEAD")

    dry_local_plain = run_ps("-DryRun")
    assert dry_local_plain.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == local_head
    assert "local commit" in (dry_local_plain.stdout + dry_local_plain.stderr).lower()

    dry_local_tag = run_ps("-Ref", "v1.10.1", "-DryRun")
    assert dry_local_tag.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == local_head
    assert "local commit" in (dry_local_tag.stdout + dry_local_tag.stderr).lower()

    blocked_plain = run_ps("-SkipConnect", "-SkipDoctor")
    assert blocked_plain.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == local_head
    assert "local commit" in (blocked_plain.stdout + blocked_plain.stderr).lower()

    blocked_tag = run_ps("-Ref", "v1.10.1", "-SkipConnect", "-SkipDoctor")
    assert blocked_tag.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == local_head
    assert "local commit" in (blocked_tag.stdout + blocked_tag.stderr).lower()

    # 10. Local-commit safety guard must fail CLOSED if `git rev-list` fails.
    _git(clone, "reset", "--hard", unreleased_head)
    real_git = shutil.which("git")
    assert real_git is not None
    fail_git_dir = tmp_path / "fail-git-ps"
    fail_git_dir.mkdir()
    fail_git_py = fail_git_dir / "fail_git.py"
    fail_git_py.write_text(
        "import subprocess, sys\n"
        "if 'rev-list' in sys.argv[1:]:\n"
        "    sys.stderr.write('fatal: simulated rev-list failure\\n')\n"
        "    raise SystemExit(128)\n"
        f"raise SystemExit(subprocess.run([{real_git!r}, *sys.argv[1:]]).returncode)\n",
        encoding="utf-8",
    )
    (fail_git_dir / "git.cmd").write_text(
        "@echo off\r\n"
        f'"{sys.executable}" "{fail_git_py}" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n",
        encoding="ascii",
    )
    fail_env = env.copy()
    fail_env["PATH"] = f"{fail_git_dir};{fail_env['PATH']}"
    fail_closed = subprocess.run(
        [
            ps_exe,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(clone / "scripts" / "update.ps1"),
            "-Ref",
            "v1.10.1",
            "-SkipConnect",
            "-SkipDoctor",
        ],
        env=fail_env,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    assert fail_closed.returncode != 0
    assert _git(clone, "rev-parse", "HEAD") == unreleased_head
    assert "rev-list" in (fail_closed.stdout + fail_closed.stderr).lower()

    # 11. Benign git stderr warning during `rev-list` must NOT trip the guard when exit code is 0.
    warn_git_dir = tmp_path / "warn-git-ps"
    warn_git_dir.mkdir()
    warn_git_py = warn_git_dir / "warn_git.py"
    warn_git_py.write_text(
        "import subprocess, sys\n"
        "args = [a.replace('{commit}', '^{commit}') if ('{commit}' in a and '^{commit}' not in a) else a for a in sys.argv[1:]]\n"
        "if 'rev-list' in args:\n"
        "    sys.stderr.write('warning: simulated git advice on stderr\\n')\n"
        f"raise SystemExit(subprocess.run([{real_git!r}, *args]).returncode)\n",
        encoding="utf-8",
    )
    (warn_git_dir / "git.cmd").write_text(
        "@echo off\r\n"
        f'"{sys.executable}" "{warn_git_py}" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n",
        encoding="ascii",
    )
    warn_env = env.copy()
    warn_env["PATH"] = f"{warn_git_dir};{warn_env['PATH']}"
    warn_ok = subprocess.run(
        [
            ps_exe,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(clone / "scripts" / "update.ps1"),
            "-Ref",
            "v1.10.1",
            "-SkipConnect",
            "-SkipDoctor",
        ],
        env=warn_env,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    assert warn_ok.returncode == 0, f"{warn_ok.stdout}\n{warn_ok.stderr}"
    assert _git(clone, "rev-parse", "HEAD") == sha_1101
