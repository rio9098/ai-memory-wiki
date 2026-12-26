"""Validate release tag, package version, uv.lock, CHANGELOG.md, and git ancestry.

Stdlib-only (Python 3.12+) so CI and local maintainers can run it without
installing extra packages.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

_TAG_RE = re.compile(r"^v([0-9]+\.[0-9]+\.[0-9]+)(?:-(alpha|beta|rc)\.([0-9]+))?$")
_PEP440_PRE_MAP = {"alpha": "a", "beta": "b", "rc": "rc"}
_REPO_URL = "https://github.com/rio9098/ai-memory-wiki.git"


def parse_tag(tag: str) -> tuple[str, str, bool]:
    """Validate a release tag and return (changelog_ver, expected_pep440, is_prerelease)."""
    match = _TAG_RE.match(tag.strip())
    if not match:
        raise ValueError(
            f"Invalid release tag '{tag}'. Expected 'vMAJOR.MINOR.PATCH' "
            "or 'vMAJOR.MINOR.PATCH-(alpha|beta|rc).N'."
        )
    base, pre_kind, pre_num = match.groups()
    if pre_kind is None:
        return base, base, False
    changelog_ver = f"{base}-{pre_kind}.{pre_num}"
    pep440_ver = f"{base}{_PEP440_PRE_MAP[pre_kind]}{pre_num}"
    return changelog_ver, pep440_ver, True


def read_pyproject_version(pyproject_path: Path) -> str:
    """Read [project].version from _tools/pyproject.toml."""
    if not pyproject_path.is_file():
        raise ValueError(f"Missing pyproject.toml: {pyproject_path}")
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    version = data.get("project", {}).get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"Missing [project].version in {pyproject_path}")
    return version.strip()


def extract_changelog_section(changelog_text: str, version: str) -> str:
    """Extract the non-empty Markdown body under `## [<version>]`."""
    heading_re = re.compile(
        rf"^## \[{re.escape(version)}\](?:\s+-\s+.*)?$",
        re.MULTILINE,
    )
    match = heading_re.search(changelog_text)
    if not match:
        raise ValueError(
            f"CHANGELOG.md does not contain a '## [{version}]' heading."
        )
    start = match.end()
    next_heading = re.search(r"^## ", changelog_text[start:], re.MULTILINE)
    end = start + next_heading.start() if next_heading else len(changelog_text)
    body = changelog_text[start:end].strip()

    has_content = any(
        line.strip() and not line.lstrip().startswith("#")
        for line in body.splitlines()
    )
    if not body or not has_content:
        raise ValueError(
            f"CHANGELOG.md section '## [{version}]' is empty; add release notes before tagging."
        )
    return body


def check_git_ancestor(
    repo_root: Path,
    ref: str = "HEAD",
    target: str = "origin/main",
) -> None:
    """Verify the tagged commit is reachable from origin/main."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", ref, target],
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise ValueError(
            f"Commit '{ref}' is not an ancestor of '{target}'. "
            f"Merge your release PR into main before tagging.{(' ' + detail) if detail else ''}"
        )


def check_uv_lock(tools_dir: Path) -> None:
    """Verify _tools/uv.lock is up to date with _tools/pyproject.toml."""
    proc = subprocess.run(
        ["uv", "lock", "--check", "--directory", str(tools_dir)],
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise ValueError(
            f"`uv lock --check` failed in {tools_dir}. Run `uv lock` inside _tools/ before tagging."
            f"{(chr(10) + detail) if detail else ''}"
        )


def render_release_notes(tag: str, changelog_body: str) -> str:
    """Combine the CHANGELOG section with pinned install/upgrade instructions."""
    return (
        f"{changelog_body.strip()}\n\n"
        "---\n\n"
        "## Install / Upgrade\n\n"
        "### Fresh Install\n"
        "```bash\n"
        f"git clone --branch {tag} {_REPO_URL} ai-memory-wiki\n"
        "```\n\n"
        "### Upgrade an Existing Installation\n"
        "```powershell\n"
        "# Windows (PowerShell)\n"
        f"powershell -ExecutionPolicy Bypass -File .\\scripts\\update.ps1 -Ref {tag}\n"
        "```\n\n"
        "```bash\n"
        "# macOS & Linux\n"
        f"./scripts/update.sh --ref {tag}\n"
        "```\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate ai-memory-wiki release metadata and render GitHub Release notes."
    )
    parser.add_argument("--tag", required=True, help="Release tag (e.g. v1.0.0 or v1.1.0-rc.1)")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Path to the repository root.",
    )
    parser.add_argument(
        "--notes-out",
        type=Path,
        default=None,
        help="Optional path to write rendered GitHub Release notes.",
    )
    parser.add_argument(
        "--skip-git-ancestor",
        action="store_true",
        help="Skip verifying HEAD is an ancestor of origin/main.",
    )
    parser.add_argument(
        "--skip-uv-lock-check",
        action="store_true",
        help="Skip running `uv lock --check` inside _tools/.",
    )
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    tools_dir = repo_root / "_tools"

    try:
        changelog_ver, expected_pep440, is_prerelease = parse_tag(args.tag)
        actual_version = read_pyproject_version(tools_dir / "pyproject.toml")
        if actual_version != expected_pep440:
            raise ValueError(
                f"Version mismatch: tag '{args.tag}' expects _tools/pyproject.toml "
                f"version '{expected_pep440}', found '{actual_version}'."
            )

        changelog_path = repo_root / "CHANGELOG.md"
        if not changelog_path.is_file():
            raise ValueError(f"Missing CHANGELOG.md: {changelog_path}")
        changelog_body = extract_changelog_section(
            changelog_path.read_text(encoding="utf-8"),
            changelog_ver,
        )

        if not args.skip_git_ancestor:
            check_git_ancestor(repo_root)

        if not args.skip_uv_lock_check:
            check_uv_lock(tools_dir)

        if args.notes_out is not None:
            args.notes_out.parent.mkdir(parents=True, exist_ok=True)
            args.notes_out.write_text(
                render_release_notes(args.tag, changelog_body),
                encoding="utf-8",
                newline="\n",
            )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"verified_tag={args.tag}")
    print(f"package_version={actual_version}")
    print(f"is_prerelease={'true' if is_prerelease else 'false'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
