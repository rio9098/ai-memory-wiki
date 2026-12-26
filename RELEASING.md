# Releasing `ai-memory-wiki`

`ai-memory-wiki` uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html) with annotated Git tags (`vMAJOR.MINOR.PATCH`) and automated GitHub Releases so users always install and upgrade by version rather than pulling untagged commits from `main`.

## Version Bump Rules

| Bump | Example | When to Use |
| --- | --- | --- |
| **Patch** (`0.0.X`) | `v1.0.0` → `v1.0.1` | Bug fixes, security patches, hook/connector fixes, dependency lock refreshes, documentation fixes. Drop-in upgrade requiring no user config changes. |
| **Minor** (`0.X.0`) | `v1.0.1` → `v1.1.0` | Backwards-compatible features: new agent connectors in `_schema/agents.yaml`, new CLI flags/subcommands, new optional `.env` variables, new optional MCP parameters, new rescue adapters. |
| **Major** (`X.0.0`) | `v1.1.0` → `v2.0.0` | Breaking changes: vault directory or frontmatter schema changes requiring migration, removed/renamed MCP tools or CLI subcommands, removed/renamed `.env` keys, minimum Python version bump, or breaking hook/connector protocol changes. |
| **Prerelease** | `v1.1.0-rc.1` | Release candidates / previews (`-alpha.N`, `-beta.N`, `-rc.N`). Maps to PEP 440 in `_tools/pyproject.toml` (`1.1.0aN`, `1.1.0bN`, `1.1.0rcN`), published as a GitHub Pre-release, and skipped by default `update.{ps1,sh}` runs. |

## Preparing & Publishing a Release

Every version bump **must** keep four things in sync: `_tools/pyproject.toml`, `_tools/uv.lock`, `CHANGELOG.md`, and the Git tag `vX.Y.Z`. `.github/workflows/release.yml` validates all four before publishing.

1. **Confirm `main` is green:**
   - Ensure all PRs for the release are merged into `main` and `.github/workflows/ci.yml` passes on Ubuntu, macOS, and Windows.

2. **Create a release-prep branch:**
   ```bash
   git switch main
   git pull --ff-only origin main
   git switch -c chore/release-vX.Y.Z
   ```

3. **Bump version, lockfile, changelog, and pinned clone example:**
   - Update `version = "X.Y.Z"` in `_tools/pyproject.toml` (use PEP 440 like `1.1.0rc1` for prereleases).
   - Regenerate `_tools/uv.lock` so `uv sync --locked` and CI stay green:
     ```bash
     uv lock --directory _tools
     ```
   - Move items under `## [Unreleased]` in `CHANGELOG.md` into a new `## [X.Y.Z] - YYYY-MM-DD` section (leave `## [Unreleased]` empty at the top).
   - For stable releases, update `--branch vX.Y.Z` in `README.md` Quick Setup to the new version.

4. **Verify locally before opening the PR:**
   ```bash
   uv lock --check --directory _tools
   uv sync --locked --extra dev --directory _tools
   uv run --directory _tools pytest -v
   uv run --no-project --python 3.12 python scripts/verify_release.py --tag vX.Y.Z --skip-git-ancestor
   ```

5. **Open PR, pass 3-OS CI, and merge to `main`:**
   ```bash
   git add _tools/pyproject.toml _tools/uv.lock CHANGELOG.md README.md
   git commit -m "chore(release): prepare vX.Y.Z"
   git push -u origin chore/release-vX.Y.Z
   ```
   Merge the PR once CI is green.

6. **Cut and push the annotated Git tag:**
   ```bash
   git switch main
   git pull --ff-only origin main
   git tag -a vX.Y.Z -m "Release vX.Y.Z"
   git push origin vX.Y.Z
   ```

7. **Confirm the GitHub Release:**
   - Watch `.github/workflows/release.yml` complete `verify` → `test` (Ubuntu/macOS/Windows) → `publish`.
   - Confirm the new release appears on [GitHub Releases](https://github.com/rio9098/ai-memory-wiki/releases) with changelog notes and pinned install/upgrade commands.

## Rollback & Hotfix Policy

- **Never delete or re-tag an already-published release.** Moving a published tag breaks reproducible checkouts and confuses installed clones.
- **To fix a regression in a published version:** Merge the fix PR into `main` and publish the next patch version (`vX.Y.(Z+1)`).
- **Immediate user rollback:** Users can revert to any earlier release tag at any time:
  ```powershell
  # Windows
  powershell -ExecutionPolicy Bypass -File .\scripts\update.ps1 -Ref v1.0.0
  ```
  ```bash
  # macOS & Linux
  ./scripts/update.sh --ref v1.0.0
  ```
