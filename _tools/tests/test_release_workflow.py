"""Tests for scripts/verify_release.py and .github/workflows/release.yml."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify_release.py"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _run_verify(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(VERIFY_SCRIPT), *args],
        cwd=cwd or REPO_ROOT,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )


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


def _seed_release_repo(root: Path, version: str, changelog_text: str) -> None:
    (root / "_tools").mkdir(parents=True, exist_ok=True)
    (root / "_tools" / "pyproject.toml").write_text(
        f'[project]\nname = "brain-wiki"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (root / "CHANGELOG.md").write_text(changelog_text, encoding="utf-8")


def test_verify_release_valid_stable_tag_and_notes_output(tmp_path: Path) -> None:
    assert VERIFY_SCRIPT.is_file(), "scripts/verify_release.py must exist"
    _seed_release_repo(
        tmp_path,
        version="1.0.0",
        changelog_text=(
            "# Changelog\n\n"
            "## [Unreleased]\n\n"
            "## [1.0.0] - 2026-12-26\n\n"
            "### Added\n"
            "- Initial stable cross-platform release.\n"
            "- Version-first update scripts.\n"
        ),
    )
    notes_out = tmp_path / "release-notes.md"
    proc = _run_verify(
        "--tag",
        "v1.0.0",
        "--repo-root",
        str(tmp_path),
        "--notes-out",
        str(notes_out),
        "--skip-git-ancestor",
        "--skip-uv-lock-check",
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "is_prerelease=false" in proc.stdout
    notes = notes_out.read_text(encoding="utf-8")
    assert "Initial stable cross-platform release." in notes
    assert "git clone --branch v1.0.0" in notes
    assert r".\scripts\update.ps1 -Ref v1.0.0" in notes
    assert "./scripts/update.sh --ref v1.0.0" in notes


def test_verify_release_valid_prerelease_pep440_mapping(tmp_path: Path) -> None:
    assert VERIFY_SCRIPT.is_file(), "scripts/verify_release.py must exist"
    cases = [
        ("v1.1.0-rc.1", "1.1.0rc1", "1.1.0-rc.1"),
        ("v1.1.0-alpha.2", "1.1.0a2", "1.1.0-alpha.2"),
        ("v1.1.0-beta.1", "1.1.0b1", "1.1.0-beta.1"),
    ]
    for idx, (tag, pep440_ver, changelog_ver) in enumerate(cases):
        case_dir = tmp_path / f"case-{idx}"
        _seed_release_repo(
            case_dir,
            version=pep440_ver,
            changelog_text=(
                "# Changelog\n\n"
                f"## [{changelog_ver}] - 2026-12-27\n\n"
                "- Preview candidate build.\n"
            ),
        )
        proc = _run_verify(
            "--tag",
            tag,
            "--repo-root",
            str(case_dir),
            "--skip-git-ancestor",
            "--skip-uv-lock-check",
        )
        assert proc.returncode == 0, f"Failed for {tag}: {proc.stdout}\n{proc.stderr}"
        assert "is_prerelease=true" in proc.stdout


def test_verify_release_rejects_bad_tag_mismatch_and_empty_changelog(tmp_path: Path) -> None:
    assert VERIFY_SCRIPT.is_file(), "scripts/verify_release.py must exist"
    _seed_release_repo(
        tmp_path,
        version="1.0.0",
        changelog_text=(
            "# Changelog\n\n"
            "## [1.0.0] - 2026-12-26\n\n"
            "- Real release note.\n"
        ),
    )

    # 1. Missing leading 'v'
    bad_tag = _run_verify(
        "--tag",
        "1.0.0",
        "--repo-root",
        str(tmp_path),
        "--skip-git-ancestor",
        "--skip-uv-lock-check",
    )
    assert bad_tag.returncode != 0

    # 2. Tag / pyproject version mismatch
    mismatch = _run_verify(
        "--tag",
        "v1.0.1",
        "--repo-root",
        str(tmp_path),
        "--skip-git-ancestor",
        "--skip-uv-lock-check",
    )
    assert mismatch.returncode != 0

    # 3. Missing CHANGELOG section
    missing_dir = tmp_path / "missing-changelog-section"
    _seed_release_repo(
        missing_dir,
        version="1.0.0",
        changelog_text="# Changelog\n\n## [Unreleased]\n\n- Something.\n",
    )
    missing_res = _run_verify(
        "--tag",
        "v1.0.0",
        "--repo-root",
        str(missing_dir),
        "--skip-git-ancestor",
        "--skip-uv-lock-check",
    )
    assert missing_res.returncode != 0

    # 4. Empty CHANGELOG section
    empty_dir = tmp_path / "empty-changelog-section"
    _seed_release_repo(
        empty_dir,
        version="1.0.0",
        changelog_text=(
            "# Changelog\n\n"
            "## [1.0.0] - 2026-12-26\n\n"
            "## [0.1.0] - 2026-12-24\n\n"
            "- Older release.\n"
        ),
    )
    empty_res = _run_verify(
        "--tag",
        "v1.0.0",
        "--repo-root",
        str(empty_dir),
        "--skip-git-ancestor",
        "--skip-uv-lock-check",
    )
    assert empty_res.returncode != 0


def test_verify_release_git_ancestor_check(tmp_path: Path) -> None:
    assert VERIFY_SCRIPT.is_file(), "scripts/verify_release.py must exist"
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", str(origin))

    repo = tmp_path / "repo"
    _git(tmp_path, "clone", str(origin), str(repo))
    _git(repo, "checkout", "-b", "main")
    _seed_release_repo(
        repo,
        version="1.0.0",
        changelog_text="# Changelog\n\n## [1.0.0] - 2026-12-26\n\n- Release 1.0.0.\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore(release): v1.0.0")
    _git(repo, "push", "-u", "origin", "main")

    # On origin/main -> passes ancestor check
    ok = _run_verify(
        "--tag",
        "v1.0.0",
        "--repo-root",
        str(repo),
        "--skip-uv-lock-check",
    )
    assert ok.returncode == 0, f"{ok.stdout}\n{ok.stderr}"

    # Diverged unmerged branch -> fails ancestor check
    _git(repo, "switch", "-c", "feat/unmerged")
    (repo / "extra.txt").write_text("unmerged\n", encoding="utf-8")
    _git(repo, "add", "extra.txt")
    _git(repo, "commit", "-m", "feat: unmerged commit")
    bad = _run_verify(
        "--tag",
        "v1.0.0",
        "--repo-root",
        str(repo),
        "--skip-uv-lock-check",
    )
    assert bad.returncode != 0
    assert "origin/main" in (bad.stdout + bad.stderr)


def test_release_workflow_yaml_structure_and_pinning() -> None:
    assert RELEASE_WORKFLOW.is_file(), ".github/workflows/release.yml must exist"
    wf = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    ci = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))

    on_cfg = wf.get("on") or wf.get(True)
    assert isinstance(on_cfg, dict)
    tags = on_cfg.get("push", {}).get("tags", [])
    assert "v*.*.*" in tags

    jobs = wf.get("jobs", {})
    assert set(jobs.keys()) >= {"verify", "test", "publish"}

    assert jobs["verify"].get("permissions") == {"contents": "read"}
    assert jobs["test"].get("permissions") == {"contents": "read"}
    assert jobs["publish"].get("permissions") == {"contents": "write"}

    assert jobs["test"].get("needs") == "verify" or jobs["test"].get("needs") == ["verify"]
    matrix_os = jobs["test"]["strategy"]["matrix"]["os"]
    assert set(matrix_os) == {"ubuntu-latest", "macos-latest", "windows-latest"}

    publish_needs = jobs["publish"].get("needs")
    assert set(publish_needs) == {"verify", "test"}

    # Collect SHA-pinned action refs from ci.yml so release.yml reuses exact pins.
    ci_uses = {
        step["uses"].split("@")[0]: step["uses"]
        for job in ci["jobs"].values()
        for step in job.get("steps", [])
        if "uses" in step
    }

    sha_pin_re = re.compile(r"^[^@]+@[0-9a-f]{40}$")
    found_gh_release = False
    for job_name, job in jobs.items():
        for step in job.get("steps", []):
            if "uses" in step:
                ref = step["uses"]
                assert sha_pin_re.match(ref), f"Action in job {job_name} must be pinned to 40-hex SHA: {ref}"
                action_name = ref.split("@")[0]
                if action_name in ci_uses:
                    assert ref == ci_uses[action_name], f"Action {action_name} SHA in release.yml differs from ci.yml"
            if job_name == "publish" and "gh release create" in step.get("run", ""):
                found_gh_release = True
    assert found_gh_release, "publish job must invoke 'gh release create'"
    publish_runs = "\n".join(s.get("run", "") for s in jobs["publish"].get("steps", []))
    assert "gh release view" in publish_runs, "publish job must check 'gh release view' for idempotent re-runs"
    assert "gh release edit" in publish_runs, "publish job must update existing release on re-run"
    assert "--prerelease" in publish_runs, "publish job must mark prereleases with --prerelease"
    assert "--latest" not in publish_runs, "publish job should omit --latest so GitHub determines Latest automatically"

    # Verify job must check out full history, fetch origin main, and run verify_release.py
    # WITHOUT --skip-git-ancestor or --skip-uv-lock-check.
    verify_steps = jobs["verify"].get("steps", [])
    checkout_steps = [s for s in verify_steps if s.get("uses", "").startswith("actions/checkout@")]
    assert checkout_steps and checkout_steps[0].get("with", {}).get("fetch-depth") == 0
    verify_runs = "\n".join(s.get("run", "") for s in verify_steps)
    assert "git fetch" in verify_runs and "main" in verify_runs
    assert "scripts/verify_release.py" in verify_runs
    assert "--skip-git-ancestor" not in verify_runs
    assert "--skip-uv-lock-check" not in verify_runs


def test_verify_release_uv_lock_check_rejects_stale_lock(tmp_path: Path) -> None:
    import shutil

    uv_exe = shutil.which("uv")
    assert uv_exe is not None, "uv must be available on PATH in test environment"

    tools_dir = tmp_path / "_tools"
    tools_dir.mkdir(parents=True)
    pyproject = tools_dir / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "brain-wiki"\nversion = "1.0.0"\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.0.0] - 2026-12-26\n\n- Initial release.\n\n"
        "## [1.0.1] - 2026-12-27\n\n- Patch release.\n",
        encoding="utf-8",
    )

    # Generate a real uv.lock matching 1.0.0 (zero external deps, works offline).
    lock_ok = subprocess.run(
        [uv_exe, "lock", "--offline", "--directory", str(tools_dir)],
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    assert lock_ok.returncode == 0, f"{lock_ok.stdout}\n{lock_ok.stderr}"

    # Clean uv.lock for v1.0.0 -> passes
    clean_res = _run_verify(
        "--tag",
        "v1.0.0",
        "--repo-root",
        str(tmp_path),
        "--skip-git-ancestor",
    )
    assert clean_res.returncode == 0, f"{clean_res.stdout}\n{clean_res.stderr}"

    # Bump pyproject.toml to 1.0.1 WITHOUT updating uv.lock -> must fail non-zero
    pyproject.write_text(
        '[project]\nname = "brain-wiki"\nversion = "1.0.1"\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    stale_res = _run_verify(
        "--tag",
        "v1.0.1",
        "--repo-root",
        str(tmp_path),
        "--skip-git-ancestor",
    )
    assert stale_res.returncode != 0
    assert "uv lock" in (stale_res.stdout + stale_res.stderr).lower()


def _pep440_to_semver_tag(version: str) -> str:
    """Convert a PEP 440 version string to its corresponding vMAJOR.MINOR.PATCH tag."""
    m = re.fullmatch(r"([0-9]+\.[0-9]+\.[0-9]+)(?:(a|b|rc)([0-9]+))?", version.strip())
    assert m is not None, f"Unsupported package version format: {version!r}"
    base, pre_kind, pre_num = m.groups()
    if pre_kind is None:
        return f"v{base}"
    label = {"a": "alpha", "b": "beta", "rc": "rc"}[pre_kind]
    return f"v{base}-{label}.{pre_num}"


def test_pep440_to_semver_tag_conversion() -> None:
    assert _pep440_to_semver_tag("1.0.0") == "v1.0.0"
    assert _pep440_to_semver_tag("1.0.1") == "v1.0.1"
    assert _pep440_to_semver_tag("2.0.0") == "v2.0.0"
    assert _pep440_to_semver_tag("1.1.0rc1") == "v1.1.0-rc.1"
    assert _pep440_to_semver_tag("1.1.0a2") == "v1.1.0-alpha.2"
    assert _pep440_to_semver_tag("1.1.0b1") == "v1.1.0-beta.1"


def test_repo_release_metadata_is_consistent() -> None:
    import tomllib

    changelog = REPO_ROOT / "CHANGELOG.md"
    releasing = REPO_ROOT / "RELEASING.md"
    readme = REPO_ROOT / "README.md"
    pyproject = REPO_ROOT / "_tools" / "pyproject.toml"

    assert changelog.is_file(), "CHANGELOG.md must exist at repo root"
    assert releasing.is_file(), "RELEASING.md must exist at repo root"

    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    version = data["project"]["version"]
    tag = _pep440_to_semver_tag(version)
    expected_pre = "true" if "-" in tag else "false"

    proc = _run_verify(
        "--tag",
        tag,
        "--repo-root",
        str(REPO_ROOT),
        "--skip-git-ancestor",
        "--skip-uv-lock-check",
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert f"is_prerelease={expected_pre}" in proc.stdout

    readme_text = readme.read_text(encoding="utf-8")
    assert "img.shields.io/github/v/release/rio9098/ai-memory-wiki" in readme_text
    assert re.search(r"--branch v\d+\.\d+\.\d+", readme_text), "README.md must show a pinned release tag clone"
    assert "Watch" in readme_text and "Releases" in readme_text

